#:property PublishAot=false
#:property JsonSerializerIsReflectionEnabledByDefault=true
using System.Buffers.Binary;
using System.Collections.Concurrent;
using System.Net;
using System.Net.Sockets;
using System.Reflection;
using System.Runtime.ExceptionServices;
using System.Runtime.Loader;
using System.Text.Json;

var dll = Path.GetFullPath(args.Single());
AssemblyLoadContext.Default.Resolving += (context, name) =>
{
    var path = Path.Combine(Path.GetDirectoryName(dll)!, name.Name + ".dll");
    return File.Exists(path) ? context.LoadFromAssemblyPath(path) : null;
};
var assembly = AssemblyLoadContext.Default.LoadFromAssemblyPath(dll);
Type Nested(string name) => assembly.GetType("TurnValueExperiment+" + name, throwOnError: true)!;

Array TypedArray(Type type, object[] values)
{
    var array = Array.CreateInstance(type, values.Length);
    for (int i = 0; i < values.Length; i++) array.SetValue(values[i], i);
    return array;
}

object New(string name, params object[] fields) => Activator.CreateInstance(Nested(name), fields)!;
object State(float marker)
{
    var dense = new float[128];
    dense[0] = marker;
    var attrs = new float[44];
    attrs[1] = -2.25f;
    return New("AutoState", 9, dense,
        TypedArray(Nested("CountAtom"), [New("CountAtom", "TEST", 2)]),
        TypedArray(Nested("CountAtom"), [New("CountAtom", "TEST", 1)]),
        TypedArray(Nested("AutoToken"), [New("AutoToken", "TEST", 4, 3, attrs, new[] { "TEST" }, new[] { 5 })]));
}
Array History(int kind = 6, int side = 2, float[]? delta = null, int turn = 2) =>
    TypedArray(Nested("AutoEvent"), [New("AutoEvent", turn, 3, kind, true, "TEST", "", side, delta ?? new float[6])]);
Array Actions(int position) =>
    TypedArray(Nested("AutoAction"), [New("AutoAction", 5, 1, -1, "TEST", "", position, 0, false, true, false, false)]);

var clientType = Nested("AutoStoneGpuClient");
var evaluate = clientType.GetMethod("EvaluateSteps")!;
IDisposable Client(WireServer server) =>
    (IDisposable)Activator.CreateInstance(clientType, $"gpu:127.0.0.1:{server.Port}/0")!;

(float Value, float[] Policy)[] Eval(IDisposable client, params (float Marker, Array History, int Position)[] rows)
{
    try
    {
        return ((float, float[])[])evaluate.Invoke(client, [
            TypedArray(Nested("AutoState"), rows.Select(row => State(row.Marker)).ToArray()),
            TypedArray(Nested("AutoEvent").MakeArrayType(), rows.Select(row => row.History).ToArray()),
            TypedArray(Nested("AutoAction").MakeArrayType(), rows.Select(row => Actions(row.Position)).ToArray()),
        ])!;
    }
    catch (TargetInvocationException error) when (error.InnerException != null)
    {
        ExceptionDispatchInfo.Throw(error.InnerException);
        throw;
    }
}

static void Check(bool condition, string message)
{
    if (!condition) throw new Exception(message);
}

static void ExpectInvalid(Action action)
{
    try { action(); }
    catch (InvalidDataException) { return; }
    throw new Exception("Expected InvalidDataException.");
}

byte[]? legacyRow = null;
foreach (var (fixedWeights, mode, optIn) in new (object?, object?, string?)[]
{
    (true, "none", null), (null, "none", "1"), (false, "none", "1"), ("true", "none", "1"),
    (true, "full", "1"), (true, "prev_turns", "1"), (true, null, "1"), (true, 0, "1"),
})
{
    Environment.SetEnvironmentVariable("AUTOSTONE_BENCH_CLIENT_CACHE", optIn);
    using var server = new WireServer(fixedWeights, mode);
    using var client = Client(server);
    var row = (1f, History(), 2);
    Eval(client, row, row);
    Eval(client, row);
    var batches = server.Batches.ToArray();
    Check(batches.Select(batch => batch.Length).SequenceEqual(new[] { 2, 1 }), "Legacy batch changed.");
    Check(batches.SelectMany(batch => batch).All(wire => wire.Events == 1), "History dropped without opt-in.");
    legacyRow = batches[0][0].WithoutEvents;
}

Environment.SetEnvironmentVariable("AUTOSTONE_BENCH_CLIENT_CACHE", "1");
using (var server = new WireServer(true, "none"))
using (var client = Client(server))
{
    var a = (1f, History(), 2);
    var b = (2f, History(), 2);
    var c = (1f, History(), 3);
    var result = Eval(client, a, b, (1f, History(turn: 10), 2), c);
    Check(result.Select(row => row.Value).SequenceEqual(new[] { 1f, 2f, 1f, 1f }), "Result order changed.");
    Check(result.Select(row => row.Policy[0]).SequenceEqual(new[] { 2f, 2f, 2f, 3f }), "Action bytes omitted from key.");
    var sent = server.Batches.Single();
    Check(sent.Length == 3 && sent.All(row => row.Events == 0), "Expected three zero-event rows.");
    Check(sent[0].WithoutEvents.SequenceEqual(legacyRow!), "Non-event wire bytes changed.");
    result[0].Policy[0] = -99;
    Check(result[2].Policy[0] == 2 && Eval(client, a)[0].Policy[0] == 2, "Policy array aliases cached results.");
    var mixed = Eval(client, c, (3f, History(), 4), a, (3f, History(), 4));
    Check(mixed.Select(row => row.Policy[0]).SequenceEqual(new[] { 3f, 4f, 2f, 4f })
        && server.Batches.Last().Length == 1, "Mixed hit/miss scatter failed.");
    int requests = server.Batches.Count;
    ExpectInvalid(() => Eval(client, (1f, History(kind: 16), 2)));
    ExpectInvalid(() => Eval(client, (1f, History(side: 7), 2)));
    ExpectInvalid(() => Eval(client, (1f, History(delta: new float[5]), 2)));
    ExpectInvalid(() => Eval(client, (1f, History(delta: [float.NaN, 0, 0, 0, 0, 0]), 2)));
    ExpectInvalid(() => Eval(client, (1f, null!, 2)));
    Check(server.Batches.Count == requests, "An all-hit call used the server.");

    server.RejectNext = true;
    var first = (4f, History(), 4);
    var second = (5f, History(), 4);
    ExpectInvalid(() => Eval(client, first, second));
    Eval(client, first, second);
    Check(server.Batches.Last().Length == 2, "An invalid server response seeded the cache.");

    var many = Enumerable.Range(1000, 513).Select(i => ((float)i, History(), 2)).ToArray();
    Eval(client, many);
    requests = server.Batches.Count;
    Eval(client, many[^1]);
    Check(server.Batches.Count == requests, "Most recent row was lost.");
    Eval(client, many[0]);
    Check(server.Batches.Count == requests + 1, "Oldest row exceeded the row limit.");

    Eval(client, (0f, History(), 2), (float.NegativeZero, History(), 2));
    Check(server.Batches.Last().Length == 2, "Exact byte equality collapsed +0 and -0.");
}
Console.WriteLine("Client wire self-test passed.");

sealed class WireServer : IDisposable
{
    internal sealed record Row(int Events, byte[] WithoutEvents);
    private readonly TcpListener listener = new(IPAddress.Loopback, 0);
    private readonly Task run;
    public int Port => ((IPEndPoint)listener.LocalEndpoint).Port;
    public ConcurrentQueue<Row[]> Batches { get; } = new();
    public volatile bool RejectNext;

    public WireServer(object? fixedWeights, object? mode)
    {
        var vocab = new Dictionary<string, object>
        {
            ["vocab"] = new Dictionary<string, int> { ["TEST"] = 1 },
            ["dense_dim"] = 128, ["tok_attr_dim"] = 44, ["max_comp"] = 6,
        };
        if (fixedWeights != null) vocab["static_weights"] = fixedWeights;
        if (mode != null) vocab["history_mode"] = mode;
        listener.Start();
        run = Task.Run(() => Serve(vocab));
    }

    private void Serve(Dictionary<string, object> vocab)
    {
        using var client = listener.AcceptTcpClient();
        client.NoDelay = true;
        using var stream = client.GetStream();
        var header = new byte[4];
        while (stream.Read(header, 0, 1) != 0)
        {
            stream.ReadExactly(header.AsSpan(1));
            var payload = new byte[BinaryPrimitives.ReadInt32BigEndian(header)];
            stream.ReadExactly(payload);
            using var response = new MemoryStream();
            using var writer = new BinaryWriter(response);
            writer.Write((byte)0);
            if (payload[0] == 0)
                writer.Write(JsonSerializer.SerializeToUtf8Bytes(vocab));
            else
            {
                using var request = new MemoryStream(payload);
                using var reader = new BinaryReader(request);
                if (reader.ReadByte() != 3 || reader.ReadByte() != 0)
                    throw new Exception("Unexpected opcode or slot.");
                var rows = new Row[reader.ReadUInt16()];
                writer.Write(rows.Length);
                for (int i = 0; i < rows.Length; i++)
                {
                    int start = (int)request.Position;
                    float value = reader.ReadSingle();
                    request.Position += 127 * 4;
                    int own = reader.ReadInt32();
                    request.Position += own * 8;
                    int opp = reader.ReadInt32();
                    request.Position += opp * 8;
                    int tokens = reader.ReadInt32();
                    request.Position += tokens * (6 + 4 * 44 + 5 * 6);
                    int eventsStart = (int)request.Position;
                    int events = reader.ReadInt32();
                    request.Position += events * 37;
                    int actionsStart = (int)request.Position;
                    int actions = reader.ReadInt32();
                    if (actions != 1) throw new Exception("Unexpected action count.");
                    request.Position += 6;
                    short position = reader.ReadInt16();
                    request.Position = actionsStart + 4 + 34;
                    rows[i] = new Row(events, [.. payload[start..eventsStart], .. payload[actionsStart..(int)request.Position]]);
                    writer.Write(RejectNext && i == rows.Length - 1 ? float.NaN : value);
                    writer.Write(actions);
                    writer.Write((float)position);
                }
                if (request.Position != request.Length) throw new Exception("Trailing request bytes.");
                RejectNext = false;
                Batches.Enqueue(rows);
            }
            BinaryPrimitives.WriteInt32BigEndian(header, (int)response.Length);
            stream.Write(header);
            stream.Write(response.GetBuffer().AsSpan(0, (int)response.Length));
        }
    }

    public void Dispose()
    {
        try { run.WaitAsync(TimeSpan.FromSeconds(5)).GetAwaiter().GetResult(); }
        finally { listener.Stop(); }
    }
}
