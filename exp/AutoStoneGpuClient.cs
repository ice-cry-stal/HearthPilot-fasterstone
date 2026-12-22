using System.Buffers.Binary;
using System.Diagnostics;
using System.Net.Sockets;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.Json;
using SabberStoneCore.Enums;

internal static partial class TurnValueExperiment
{
    internal interface IAutoStoneEvaluator
    {
        bool HasClockHead => false;
        (float ValueLogit, float[] PolicyLogits) EvaluateStep(AutoState state, AutoEvent[] events, AutoAction[] actions);
        (float ValueLogit, float[] PolicyLogits)[] EvaluateSteps(AutoState[] states, AutoEvent[][] eventHistories, AutoAction[][] actionSets);
        float[] EvaluateValues(AutoState[] states, AutoEvent[][] eventHistories);
        (float[] AdvLogits, float[] ValueLogits) EvaluateDeltaValues(AutoState rootState, AutoEvent[] rootEvents,
            AutoState[] eotStates, AutoEvent[][] eotHistories) =>
            (new float[eotStates.Length], EvaluateValues(eotStates, eotHistories));
        (float[] Adv, float[] Values, float RootGf, float RootSv, float RootPWin, float[] EotGf, float[] EotSv, float[] EotPWin)
            EvaluateDeltaWithClock(AutoState rootState, AutoEvent[] rootEvents, AutoState[] eotStates, AutoEvent[][] eotHistories) =>
            throw new InvalidOperationException("This AutoStone evaluator has no clock head.");
        IReadOnlyList<int> ChooseMulligan(MulliganCard[] offered, bool hasCoin, IReadOnlyList<string> deckCardIds,
            CardClass ownClass, CardClass oppClass, int seed, int drawsPerMask);
    }

    internal sealed class AutoStoneGpuClient : IAutoStoneEvaluator, IDisposable
    {
        private const int MaxFrame = 64 * 1024 * 1024;
        private const int MaxWireEvents = 256, WireEventBytes = 37, WireEventTypeCount = 16;
        private readonly string host;
        private readonly int port;
        private readonly byte slot;
        private readonly ThreadLocal<TcpClient> clients = new(trackAllValues: true);
        private readonly object vocabLock = new();
        private Dictionary<string, int> vocab;
        private bool hasDeltaHead;
        private bool hasClockHead;
        private ThreadLocal<StepCache> stepCaches;
        private int disposed;
        private long modelCalls;
        private long modelTicks;

        public long ModelCalls => Interlocked.Read(ref modelCalls);
        public double ModelMs => Interlocked.Read(ref modelTicks) * 1000.0 / Stopwatch.Frequency;

        public void ResetModelTiming()
        {
            Interlocked.Exchange(ref modelCalls, 0);
            Interlocked.Exchange(ref modelTicks, 0);
        }

        public bool HasDeltaHead
        {
            get
            {
                _ = Vocabulary();
                return hasDeltaHead;
            }
        }

        public bool HasClockHead
        {
            get
            {
                _ = Vocabulary();
                return hasClockHead;
            }
        }

        public AutoStoneGpuClient(string spec)
        {
            if (spec == null || !spec.StartsWith("gpu:", StringComparison.OrdinalIgnoreCase)
                || !Uri.TryCreate("tcp://" + spec[4..], UriKind.Absolute, out var endpoint)
                || string.IsNullOrEmpty(endpoint.Host) || endpoint.Port <= 0
                || endpoint.UserInfo.Length != 0 || endpoint.Query.Length != 0 || endpoint.Fragment.Length != 0
                || !byte.TryParse(endpoint.AbsolutePath.AsSpan(1), out slot))
                throw new ArgumentException("Expected gpu:HOST:PORT/SLOT with SLOT in 0..255.", nameof(spec));
            host = endpoint.DnsSafeHost;
            port = endpoint.Port;
        }

        private TcpClient Connect()
        {
            var client = new TcpClient { NoDelay = true, SendTimeout = 120_000, ReceiveTimeout = 120_000 };
            try
            {
                using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(120));
                client.ConnectAsync(host, port, timeout.Token).AsTask().GetAwaiter().GetResult();
                return client;
            }
            catch
            {
                client.Dispose();
                throw;
            }
        }

        private byte[] Request(Action<BinaryWriter> encode)
        {
            ObjectDisposedException.ThrowIf(disposed != 0, this);
            long started = Stopwatch.GetTimestamp();
            try
            {
                using var frame = new MemoryStream();
                frame.Position = sizeof(uint);
                using (var writer = new BinaryWriter(frame, Encoding.UTF8, leaveOpen: true)) encode(writer);
                long length = frame.Length - sizeof(uint);
                if (length > MaxFrame) throw new InvalidDataException("AutoStone GPU request exceeds the frame limit.");
                var bytes = frame.GetBuffer();
                BinaryPrimitives.WriteUInt32BigEndian(bytes, (uint)length);
                Span<byte> header = stackalloc byte[sizeof(uint)];
                for (int attempt = 0; ; attempt++)
                {
                    try
                    {
                        var stream = (clients.Value ??= Connect()).GetStream();
                        stream.Write(bytes.AsSpan(0, (int)frame.Length));
                        stream.ReadExactly(header);
                        uint size = BinaryPrimitives.ReadUInt32BigEndian(header);
                        if (size is 0 or > MaxFrame)
                            throw new InvalidDataException("Invalid AutoStone GPU response frame length.");
                        var payload = new byte[size];
                        stream.ReadExactly(payload);
                        return payload;
                    }
                    catch (Exception error) when (error is IOException or SocketException or OperationCanceledException)
                    {
                        ResetConnection();
                        if (attempt == 1) throw;
                    }
                    catch (InvalidDataException)
                    {
                        ResetConnection();
                        throw;
                    }
                }
            }
            finally
            {
                Interlocked.Increment(ref modelCalls);
                Interlocked.Add(ref modelTicks, Stopwatch.GetTimestamp() - started);
            }
        }

        private void ResetConnection()
        {
            clients.Value?.Dispose();
            clients.Value = null;
        }

        private Dictionary<string, int> LoadVocab()
        {
            var payload = Request(w =>
            {
                w.Write((byte)0);
                w.Write(JsonSerializer.SerializeToUtf8Bytes(new { op = "vocab", slot }));
            });
            if (payload[0] != 0) throw new InvalidDataException("Invalid AutoStone GPU control response.");
            using var json = JsonDocument.Parse(payload.AsMemory(1));
            if (json.RootElement.TryGetProperty("error", out var error))
                throw new InvalidDataException($"AutoStone GPU vocabulary failed: {error.GetString()}");
            if (json.RootElement.TryGetProperty("dense_dim", out _) &&
                (!Matches("dense_dim", AutoDenseDim) || !Matches("tok_attr_dim", AutoTokAttrDim) ||
                 !Matches("max_comp", AutoMaxComp)))
                throw new InvalidDataException($"AutoStone GPU slot {slot} has an incompatible wire format. " +
                    $"V8.2 requires dense_dim={AutoDenseDim}, tok_attr_dim={AutoTokAttrDim}, max_comp={AutoMaxComp}.");
            hasDeltaHead = json.RootElement.TryGetProperty("has_delta_head", out var delta) && delta.ValueKind == JsonValueKind.True;
            hasClockHead = json.RootElement.TryGetProperty("has_clock_head", out var clock) && clock.ValueKind == JsonValueKind.True;
            var ids = json.RootElement.GetProperty("vocab").Deserialize<Dictionary<string, int>>()
                ?? throw new InvalidDataException("Missing AutoStone GPU vocabulary.");
            if (Environment.GetEnvironmentVariable("AUTOSTONE_BENCH_CLIENT_CACHE") == "1"
                && json.RootElement.TryGetProperty("static_weights", out var fixedWeights) && fixedWeights.ValueKind == JsonValueKind.True
                && json.RootElement.TryGetProperty("history_mode", out var history)
                && history.ValueKind == JsonValueKind.String && history.ValueEquals("none"))
                stepCaches = new ThreadLocal<StepCache>(() => new StepCache(), trackAllValues: true);
            return ids;

            bool Matches(string name, int expected) => json.RootElement.TryGetProperty(name, out var field) &&
                field.ValueKind == JsonValueKind.Number && field.TryGetInt32(out int actual) && actual == expected;
        }

        private Dictionary<string, int> Vocabulary()
        {
            ObjectDisposedException.ThrowIf(disposed != 0, this);
            var cached = Volatile.Read(ref vocab);
            if (cached != null) return cached;
            lock (vocabLock)
            {
                if (vocab == null) Volatile.Write(ref vocab, LoadVocab());
                return vocab;
            }
        }

        private static int VocabId(Dictionary<string, int> ids, string cardId) =>
            string.IsNullOrEmpty(cardId) ? 0 : ids.GetValueOrDefault(cardId);

        private static void WriteFloats(BinaryWriter writer, float[] values, int count, bool bulk = false)
        {
            if (values.Length != count) throw new InvalidDataException($"Expected {count} floats.");
            if (bulk && BitConverter.IsLittleEndian) writer.Write(MemoryMarshal.AsBytes(values.AsSpan()));
            else foreach (float value in values) writer.Write(value);
        }

        private static void WriteStateFields(BinaryWriter w, AutoState state, Dictionary<string, int> ids, bool bulk = false)
        {
            void WriteCounts(CountAtom[] items)
            {
                w.Write(items.Length);
                foreach (var item in items) w.Write(VocabId(ids, item.Id));
                foreach (var item in items) w.Write((float)item.Count);
            }

            WriteFloats(w, state.Dense128, AutoDenseDim, bulk);
            WriteCounts(state.OwnDeck);
            WriteCounts(state.OppPlayed);
            w.Write(state.Tokens.Length);
            foreach (var token in state.Tokens) w.Write(VocabId(ids, token.CardId));
            foreach (var token in state.Tokens) w.Write((byte)token.Zone);
            foreach (var token in state.Tokens) w.Write((byte)token.Slot);
            foreach (var token in state.Tokens) WriteFloats(w, token.Attrs, AutoTokAttrDim, bulk);
            foreach (var token in state.Tokens)
                for (int i = 0; i < AutoMaxComp; i++)
                    w.Write(token.CompIds is { } components && i < components.Length ? VocabId(ids, components[i]) : 0);
            foreach (var token in state.Tokens)
                for (int i = 0; i < AutoMaxComp; i++)
                    w.Write((byte)(token.CompRoles is { } roles && i < roles.Length ? roles[i] : 0));
        }

        private static void WriteState(BinaryWriter w, AutoState state, AutoEvent[] events, Dictionary<string, int> ids)
        {
            WriteStateFields(w, state, ids);
            var recent = events.AsSpan(Math.Max(0, events.Length - MaxWireEvents));
            w.Write(recent.Length);
            foreach (var ev in recent) w.Write(VocabId(ids, ev.SourceCardId));
            foreach (var ev in recent) w.Write(VocabId(ids, ev.TargetCardId));
            foreach (var ev in recent)
            {
                w.Write((byte)ev.EventType);
                w.Write((byte)(ev.IsOwn ? 1 : 0));
                w.Write((byte)ev.TargetSide);
                w.Write((byte)Math.Clamp(ev.TurnStep, 0, 15));
                w.Write((byte)Math.Clamp(ev.Turn, 0, 63));
            }
            foreach (var ev in recent) WriteFloats(w, ev.Delta6, 6);
        }

        private static int ValidateOmittedHistory(AutoEvent[] events, Dictionary<string, int> ids)
        {
            if (events == null) throw new InvalidDataException("Missing AutoStone event history.");
            var recent = events.AsSpan(Math.Max(0, events.Length - MaxWireEvents));
            foreach (var ev in recent)
            {
                if (ev == null || (uint)ev.EventType >= WireEventTypeCount || (uint)ev.TargetSide >= 7
                    || ev.Delta6 is not { Length: 6 }
                    || (uint)VocabId(ids, ev.SourceCardId) > (uint)ids.Count
                    || (uint)VocabId(ids, ev.TargetCardId) > (uint)ids.Count)
                    throw new InvalidDataException("Invalid AutoStone event history.");
                foreach (float delta in ev.Delta6)
                    if (!float.IsFinite(delta)) throw new InvalidDataException("Nonfinite AutoStone event delta.");
            }
            return recent.Length;
        }

        private static BinaryReader ReadResponse(byte[] payload, int headerSize, long expectedCount)
        {
            if (payload[0] == 1)
                throw new InvalidDataException($"AutoStone GPU inference failed: {Encoding.UTF8.GetString(payload.AsSpan(1))}");
            if (payload[0] != 0 || payload.Length != headerSize + (long)expectedCount * sizeof(float))
                throw new InvalidDataException("Invalid AutoStone GPU inference response.");
            return new BinaryReader(new MemoryStream(payload, 1, payload.Length - 1, writable: false));
        }

        private static float[] ReadLogits(BinaryReader reader, int expectedCount)
        {
            if (reader.ReadInt32() != expectedCount)
                throw new InvalidDataException("AutoStone GPU returned the wrong number of logits.");
            return ReadRawLogits(reader, expectedCount);
        }

        private static float[] ReadRawLogits(BinaryReader reader, int expectedCount)
        {
            var logits = new float[expectedCount];
            for (int i = 0; i < logits.Length; i++) logits[i] = ReadLogit(reader);
            return logits;
        }

        private static float ReadLogit(BinaryReader reader)
        {
            float value = reader.ReadSingle();
            if (!float.IsFinite(value)) throw new InvalidDataException("AutoStone GPU returned a nonfinite logit.");
            return value;
        }

        public (float ValueLogit, float[] PolicyLogits) EvaluateStep(AutoState state, AutoEvent[] events, AutoAction[] actions)
        {
            var ids = Vocabulary();
            var payload = Request(w =>
            {
                w.Write((byte)1);
                w.Write(slot);
                w.Write((ushort)0);
                WriteState(w, state, events, ids);
                WriteActions(w, actions, ids);
            });
            using var reader = ReadResponse(payload, 9, actions.Length);
            return (ReadLogit(reader), ReadLogits(reader, actions.Length));
        }

        private static void WriteActions(BinaryWriter w, AutoAction[] actions, Dictionary<string, int> ids)
        {
            w.Write(actions.Length);
            foreach (var action in actions)
            {
                w.Write((short)action.ActionType);
                w.Write((short)action.SourceTokenIdx);
                w.Write((short)action.TargetTokenIdx);
                w.Write((short)action.Position);
                w.Write((short)action.ChooseOne);
            }
            foreach (var action in actions)
            {
                w.Write(VocabId(ids, action.SourceCardId));
                w.Write(VocabId(ids, action.TargetCardId));
            }
            foreach (var action in actions)
            {
                w.Write(action.HasTarget ? 1f : 0f);
                w.Write(action.TargetIsOwnHero ? 1f : 0f);
                w.Write(action.TargetIsEnemyHero ? 1f : 0f);
                w.Write(action.IsMinionPlayWithBoard ? 1f : 0f);
            }
        }

        public (float ValueLogit, float[] PolicyLogits)[] EvaluateSteps(AutoState[] states, AutoEvent[][] eventHistories, AutoAction[][] actionSets)
        {
            if (states.Length != eventHistories.Length || states.Length != actionSets.Length || states.Length > ushort.MaxValue)
                throw new ArgumentException("Expected matching state, event and action batches of up to 65535 entries.");
            if (states.Length == 0) return [];
            var ids = Vocabulary();
            if (stepCaches != null)
                return EvaluateCachedSteps(states, eventHistories, actionSets, ids, stepCaches.Value);
            var payload = Request(w =>
            {
                w.Write((byte)3);
                w.Write(slot);
                w.Write((ushort)states.Length);
                for (int i = 0; i < states.Length; i++)
                {
                    WriteState(w, states[i], eventHistories[i], ids);
                    WriteActions(w, actionSets[i], ids);
                }
            });
            using var reader = ReadResponse(payload, 5, actionSets.Sum(actions => 2L + actions.Length));
            if (reader.ReadInt32() != states.Length)
                throw new InvalidDataException("AutoStone GPU returned the wrong number of steps.");
            var results = new (float, float[])[states.Length];
            for (int i = 0; i < results.Length; i++)
                results[i] = (ReadLogit(reader), ReadLogits(reader, actionSets[i].Length));
            return results;
        }

        private (float ValueLogit, float[] PolicyLogits)[] EvaluateCachedSteps(
            AutoState[] states, AutoEvent[][] eventHistories, AutoAction[][] actionSets,
            Dictionary<string, int> ids, StepCache cache)
        {
            var results = new (float, float[])[states.Length];
            var repeats = new int[states.Length];
            var pending = new Dictionary<StepRowKey, int>();
            var misses = new List<(StepRowKey Key, int Index, int ActionCount)>();
            int cacheHits = 0, batchHits = 0;
            long originalLength = 4, expectedFloats = 0;
            using var scratch = new MemoryStream();
            using var writer = new BinaryWriter(scratch);
            for (int i = 0; i < states.Length; i++)
            {
                int eventCount = ValidateOmittedHistory(eventHistories[i], ids);
                scratch.SetLength(0);
                WriteStateFields(writer, states[i], ids, bulk: true);
                writer.Write(0);
                WriteActions(writer, actionSets[i], ids);
                originalLength += scratch.Length + eventCount * WireEventBytes;
                if (originalLength > MaxFrame)
                    throw new InvalidDataException("AutoStone GPU request exceeds the frame limit.");

                // Probe with the scratch bytes. Only a unique miss needs an owned row.
                var key = new StepRowKey(scratch.GetBuffer().AsMemory(0, (int)scratch.Length));
                if (cache.TryGet(key, out results[i]))
                    cacheHits++;
                else if (pending.TryGetValue(key, out int first))
                {
                    repeats[i] = first + 1;
                    batchHits++;
                }
                else
                {
                    key = key.Copy();
                    pending.Add(key, i);
                    misses.Add((key, i, actionSets[i].Length));
                    expectedFloats += 2L + actionSets[i].Length;
                }
            }

            if (misses.Count != 0)
            {
                var payload = Request(w =>
                {
                    w.Write((byte)3);
                    w.Write(slot);
                    w.Write((ushort)misses.Count);
                    foreach (var miss in misses) w.Write(miss.Key.Bytes.Span);
                });
                using var reader = ReadResponse(payload, 5, expectedFloats);
                if (reader.ReadInt32() != misses.Count)
                    throw new InvalidDataException("AutoStone GPU returned the wrong number of steps.");
                foreach (var miss in misses)
                    results[miss.Index] = (ReadLogit(reader), ReadLogits(reader, miss.ActionCount));
                // Publish only after the entire response passes validation.
                foreach (var miss in misses) cache.Remember(miss.Key, results[miss.Index]);
            }

            cache.Batches++;
            cache.Rows += states.Length;
            cache.CacheHits += cacheHits;
            cache.BatchHits += batchHits;
            cache.ServerRows += misses.Count;
            for (int i = 0; i < results.Length; i++)
            {
                if (repeats[i] != 0) results[i] = results[repeats[i] - 1];
                results[i].Item2 = (float[])results[i].Item2.Clone();
            }
            return results;
        }

        private readonly struct StepRowKey : IEquatable<StepRowKey>
        {
            private readonly int hash;
            public readonly ReadOnlyMemory<byte> Bytes;

            public StepRowKey(ReadOnlyMemory<byte> bytes)
            {
                Bytes = bytes;
                var code = new HashCode();
                code.AddBytes(bytes.Span);
                hash = code.ToHashCode();
            }

            private StepRowKey(ReadOnlyMemory<byte> bytes, int hash) => (Bytes, this.hash) = (bytes, hash);
            public StepRowKey Copy() => new(Bytes.ToArray(), hash);
            public bool Equals(StepRowKey other) => hash == other.hash && Bytes.Span.SequenceEqual(other.Bytes.Span);
            public override bool Equals(object obj) => obj is StepRowKey other && Equals(other);
            public override int GetHashCode() => hash;
        }

        private sealed class StepCache
        {
            private const int MaxRows = 512, MaxPayloadBytes = 4 * 1024 * 1024;
            private sealed record Entry(StepRowKey Key, (float, float[]) Result, int PayloadBytes);
            private readonly Dictionary<StepRowKey, LinkedListNode<Entry>> entries = new();
            private readonly LinkedList<Entry> recent = new();
            private int payloadBytes;
            public long Batches, Rows, CacheHits, BatchHits, ServerRows;

            public bool TryGet(StepRowKey key, out (float, float[]) result)
            {
                if (entries.TryGetValue(key, out var node))
                {
                    recent.Remove(node);
                    recent.AddFirst(node);
                    result = node.Value.Result;
                    return true;
                }
                result = default;
                return false;
            }

            public void Remember(StepRowKey key, (float, float[]) result)
            {
                int size = key.Bytes.Length + sizeof(float) * (1 + result.Item2.Length);
                if (size > MaxPayloadBytes) return;
                while (entries.Count >= MaxRows || payloadBytes + size > MaxPayloadBytes)
                {
                    var oldest = recent.Last.Value;
                    recent.RemoveLast();
                    entries.Remove(oldest.Key);
                    payloadBytes -= oldest.PayloadBytes;
                }
                entries.Add(key, recent.AddFirst(new Entry(key, result, size)));
                payloadBytes += size;
            }
        }

        public (float[] AdvLogits, float[] ValueLogits) EvaluateDeltaValues(AutoState rootState, AutoEvent[] rootEvents,
            AutoState[] eotStates, AutoEvent[][] eotHistories)
        {
            using var reader = RequestDelta(4, rootState, rootEvents, eotStates, eotHistories);
            return (ReadRawLogits(reader, eotStates.Length), ReadRawLogits(reader, eotStates.Length));
        }

        public (float[] Adv, float[] Values, float RootGf, float RootSv, float RootPWin, float[] EotGf, float[] EotSv, float[] EotPWin)
            EvaluateDeltaWithClock(AutoState rootState, AutoEvent[] rootEvents, AutoState[] eotStates, AutoEvent[][] eotHistories)
        {
            using var reader = RequestDelta(5, rootState, rootEvents, eotStates, eotHistories);
            int count = eotStates.Length;
            var adv = ReadRawLogits(reader, count);
            var values = ReadRawLogits(reader, count);
            float rootGf = ReadLogit(reader);
            var eotGf = ReadRawLogits(reader, count);
            float rootSv = ReadLogit(reader);
            var eotSv = ReadRawLogits(reader, count);
            float rootPWin = ReadLogit(reader);
            var eotPWin = ReadRawLogits(reader, count);
            return (adv, values, rootGf, rootSv, rootPWin, eotGf, eotSv, eotPWin);
        }

        private BinaryReader RequestDelta(byte opcode, AutoState rootState, AutoEvent[] rootEvents,
            AutoState[] eotStates, AutoEvent[][] eotHistories)
        {
            int count = eotStates.Length;
            if (count != eotHistories.Length || count is < 1 or > ushort.MaxValue)
                throw new ArgumentException("Expected matching delta state and event batches of 1 to 65535 entries.");
            var ids = Vocabulary();
            bool clock = opcode == 5;
            if (clock && !hasClockHead)
                throw new InvalidOperationException($"AutoStone slot {slot} checkpoint has no clock head.");
            if (!clock && !hasDeltaHead)
                throw new InvalidDataException($"AutoStone slot {slot} checkpoint has no delta advantage head.");
            var payload = Request(w =>
            {
                w.Write(opcode);
                w.Write(slot);
                w.Write((ushort)count);
                WriteState(w, rootState, rootEvents, ids);
                for (int i = 0; i < count; i++) WriteState(w, eotStates[i], eotHistories[i], ids);
            });
            if (payload[0] == 1)
                throw new InvalidDataException($"AutoStone GPU inference failed: {Encoding.UTF8.GetString(payload.AsSpan(1))}");
            int floats = 2 * count + (clock ? 3 * (count + 1) : 0);
            if (payload[0] != opcode || payload.Length != 1 + floats * sizeof(float))
                throw new InvalidDataException($"Invalid AutoStone {(clock ? "clock" : "delta")} inference response.");
            return new BinaryReader(new MemoryStream(payload, 1, payload.Length - 1, writable: false));
        }

        public float[] EvaluateValues(AutoState[] states, AutoEvent[][] eventHistories)
        {
            if (states.Length != eventHistories.Length || states.Length > ushort.MaxValue)
                throw new ArgumentException("Expected matching state and event batches of up to 65535 entries.");
            if (states.Length == 0) return [];
            var ids = Vocabulary();
            var payload = Request(w =>
            {
                w.Write((byte)2);
                w.Write(slot);
                w.Write((ushort)states.Length);
                for (int i = 0; i < states.Length; i++) WriteState(w, states[i], eventHistories[i], ids);
            });
            using var reader = ReadResponse(payload, 5, states.Length);
            return ReadLogits(reader, states.Length);
        }

        public IReadOnlyList<int> ChooseMulligan(MulliganCard[] offered, bool hasCoin, IReadOnlyList<string> deckCardIds,
            CardClass ownClass, CardClass oppClass, int seed, int drawsPerMask = 16)
        {
            if (drawsPerMask < 1) throw new ArgumentOutOfRangeException(nameof(drawsPerMask));
            return MetaSearchEnsemble.ChooseMulliganWith(null, offered, hasCoin, deckCardIds, ownClass, oppClass, seed,
                drawsPerMask, mullBonus: null, predictBatch: samples =>
                    EvaluateValues(Array.ConvertAll(samples, sample => AutoTurn0State(sample, ownClass, oppClass)),
                        Array.ConvertAll(samples, _ => Array.Empty<AutoEvent>())));
        }

        public void Dispose()
        {
            if (Interlocked.Exchange(ref disposed, 1) != 0) return;
            foreach (var client in clients.Values) client?.Dispose();
            clients.Dispose();
            if (stepCaches != null)
            {
                var stats = stepCaches.Values;
                stepCaches.Dispose();
                if (stats.Count != 0)
                    Console.Error.WriteLine($"AutoStone bench client cache slot={slot} batches={stats.Sum(s => s.Batches)} " +
                        $"rows={stats.Sum(s => s.Rows)} cache_hits={stats.Sum(s => s.CacheHits)} " +
                        $"batch_hits={stats.Sum(s => s.BatchHits)} server_rows={stats.Sum(s => s.ServerRows)}");
            }
        }
    }
}
