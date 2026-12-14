using System.Buffers.Binary;
using System.Net.Sockets;
using System.Text.Json;
using SabberStoneCore.Enums;

internal static partial class TurnValueExperiment
{
    internal interface IV7Evaluator
    {
        (float ValueLogit, float[] PolicyLogits) EvaluateStep(MetaSample sample, V7StoneNet.ActionInput[] actions);
        IReadOnlyList<int> ChooseMulligan(MulliganCard[] offered, bool hasCoin, IReadOnlyList<string> deckCardIds,
            CardClass ownClass, CardClass oppClass, int seed, int drawsPerMask = 16);
    }

    private static IV7Evaluator LoadV7Evaluator(string spec)
        => spec.StartsWith("gpu:", StringComparison.OrdinalIgnoreCase) ? new GpuV7Client(spec) : V7StoneNet.Load(spec);

    internal sealed class GpuV7Client : IV7Evaluator, IDisposable
    {
        private const int MaxFrame = 64 * 1024 * 1024;
        private readonly string host;
        private readonly int port, slot;
        private readonly ThreadLocal<TcpClient> clients = new(trackAllValues: true);

        public GpuV7Client(string spec)
        {
            if (!spec.StartsWith("gpu:", StringComparison.OrdinalIgnoreCase)
                || !Uri.TryCreate("tcp://" + spec[4..], UriKind.Absolute, out var endpoint)
                || string.IsNullOrEmpty(endpoint.Host) || endpoint.Port <= 0
                || endpoint.UserInfo.Length != 0 || endpoint.Query.Length != 0 || endpoint.Fragment.Length != 0
                || !int.TryParse(endpoint.AbsolutePath.AsSpan(1), out slot) || slot < 0)
                throw new ArgumentException("Expected a GPU model spec of the form gpu:HOST:PORT/SLOT.", nameof(spec));
            host = endpoint.DnsSafeHost;
            port = endpoint.Port;
        }

        private TcpClient Connect()
        {
            var client = new TcpClient { NoDelay = true, SendTimeout = 120_000, ReceiveTimeout = 120_000 };
            try
            {
                client.Connect(host, port);
                return client;
            }
            catch
            {
                client.Dispose();
                throw;
            }
        }

        private JsonDocument Request<T>(T request)
        {
            using var frame = new MemoryStream();
            frame.Position = sizeof(int);
            JsonSerializer.Serialize(frame, request);
            int size = checked((int)frame.Length - sizeof(int));
            if (size > MaxFrame) throw new InvalidDataException("StonePPO GPU request exceeds the frame limit.");
            BinaryPrimitives.WriteInt32BigEndian(frame.GetBuffer(), size);
            var client = clients.Value ??= Connect();
            try
            {
                var stream = client.GetStream();
                stream.Write(frame.GetBuffer().AsSpan(0, (int)frame.Length));
                Span<byte> header = stackalloc byte[sizeof(int)];
                stream.ReadExactly(header);
                int length = BinaryPrimitives.ReadInt32BigEndian(header);
                if (length <= 0 || length > MaxFrame)
                    throw new InvalidDataException("Invalid StonePPO GPU response frame length.");
                var payload = new byte[length];
                stream.ReadExactly(payload);
                return JsonDocument.Parse(payload);
            }
            catch
            {
                client.Dispose();
                clients.Value = null;
                throw;
            }
        }

        private static JsonElement CheckResponse(JsonDocument response)
        {
            var root = response.RootElement;
            if (root.TryGetProperty("error", out var error))
                throw new InvalidDataException($"StonePPO GPU inference failed: {error.GetString()}");
            return root;
        }

        public (float ValueLogit, float[] PolicyLogits) EvaluateStep(MetaSample sample, V7StoneNet.ActionInput[] actions)
        {
            using var response = Request(new { op = "eval", slot, sample, actions });
            var root = CheckResponse(response);
            var logits = root.GetProperty("logits").Deserialize<float[]>();
            if (logits.Length != actions.Length)
                throw new InvalidDataException("StonePPO GPU inference returned the wrong number of policy logits.");
            return (root.GetProperty("v").GetSingle(), logits);
        }

        private float[] EvaluateValues(MetaSample[] samples)
        {
            using var response = Request(new { op = "eval_values", slot, samples });
            return CheckResponse(response).GetProperty("values").Deserialize<float[]>();
        }

        public IReadOnlyList<int> ChooseMulligan(MulliganCard[] offered, bool hasCoin, IReadOnlyList<string> deckCardIds,
            CardClass ownClass, CardClass oppClass, int seed, int drawsPerMask = 16)
            => MetaSearchEnsemble.ChooseMulliganWith(null, offered, hasCoin, deckCardIds, ownClass, oppClass, seed,
                drawsPerMask, mullBonus: null, predictBatch: EvaluateValues);

        public void Dispose()
        {
            foreach (var client in clients.Values) client?.Dispose();
            clients.Dispose();
        }
    }
}
