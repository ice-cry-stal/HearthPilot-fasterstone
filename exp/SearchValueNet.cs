using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Numerics;
using System.Runtime.CompilerServices;
using System.Text.Json;
using SabberStoneCore.Enums;
using SabberStoneCore.Model;

internal static partial class TurnValueExperiment
{
    private static readonly ConcurrentDictionary<string, int> PrintedCostCache = new(StringComparer.Ordinal);

    [MethodImpl(MethodImplOptions.AggressiveInlining)]
    private static int GetPrintedCost(string cardId, int fallback)
    {
        if (string.IsNullOrEmpty(cardId)) return fallback;
        if (PrintedCostCache.TryGetValue(cardId, out int cost)) return cost;
        var def = Cards.FromId(cardId);
        cost = def?.Cost ?? fallback;
        PrintedCostCache[cardId] = cost;
        return cost;
    }

    internal sealed class SearchValueNet
    {
        public int EmbDim { get; set; }
        public Dictionary<string, int> Vocab { get; set; }
        public float[] CardEmb { get; set; }
        public float[] DenseMean { get; set; }
        public float[] DenseStd { get; set; }
        public float[] HandAttrW { get; set; }
        public float[] HandAttrB { get; set; }
        public float[] BoardAttrW { get; set; }
        public float[] BoardAttrB { get; set; }
        public float[] LnGamma { get; set; }
        public float[] LnBeta { get; set; }
        public float LnEps { get; set; } = 1e-5f;
        public float[] W1 { get; set; }
        public float[] B1 { get; set; }
        public float[] W2 { get; set; }
        public float[] B2 { get; set; }
        public float[] W3 { get; set; }
        public float B3 { get; set; }

        [MethodImpl(MethodImplOptions.AggressiveInlining)]
        private int VocabId(string cardId) =>
            cardId != null && Vocab.TryGetValue(cardId, out int id) ? id : 0;

        [MethodImpl(MethodImplOptions.AggressiveInlining)]
        private static float DotSimd(ReadOnlySpan<float> a, ReadOnlySpan<float> b)
        {
            int len = a.Length;
            int i = 0;
            float sum = 0f;
            int step = Vector<float>.Count;
            if (Vector.IsHardwareAccelerated && len >= step)
            {
                var acc = Vector<float>.Zero;
                int limit = len - step;
                for (; i <= limit; i += step)
                    acc += new Vector<float>(a.Slice(i, step)) * new Vector<float>(b.Slice(i, step));
                sum = Vector.Dot(acc, Vector<float>.One);
            }
            for (; i < len; i++) sum += a[i] * b[i];
            return sum;
        }

        private float ForwardFromNormalizedInput(Span<float> inp)
        {
            int totalIn = inp.Length;
            float sum = 0f;
            for (int i = 0; i < totalIn; i++) sum += inp[i];
            float mean = sum / totalIn;
            float varSum = 0f;
            for (int i = 0; i < totalIn; i++)
            {
                float diff = inp[i] - mean;
                varSum += diff * diff;
            }
            float invStd = 1f / MathF.Sqrt(varSum / totalIn + LnEps);
            for (int i = 0; i < totalIn; i++)
                inp[i] = (inp[i] - mean) * invStd * LnGamma[i] + LnBeta[i];

            int h1Len = B1.Length;
            int h2Len = B2.Length;
            Span<float> h1 = h1Len <= 256 ? stackalloc float[h1Len] : new float[h1Len];
            ReadOnlySpan<float> w1Span = W1;
            for (int i = 0; i < h1Len; i++)
            {
                float v = B1[i] + DotSimd(w1Span.Slice(i * totalIn, totalIn), inp);
                h1[i] = v > 0f ? v : 0f;
            }

            Span<float> h2 = h2Len <= 256 ? stackalloc float[h2Len] : new float[h2Len];
            ReadOnlySpan<float> w2Span = W2;
            for (int i = 0; i < h2Len; i++)
            {
                float v = B2[i] + DotSimd(w2Span.Slice(i * h1Len, h1Len), h1);
                h2[i] = v > 0f ? v : 0f;
            }

            return B3 + DotSimd(W3, h2);
        }

        public float PredictLogit(FairPlayer own, FairPlayer enemy, int turn, IReadOnlyList<FairCard> hand)
        {
            int d = EmbDim;
            int totalIn = 53 + 6 * d;
            Span<float> inp = totalIn <= 512 ? stackalloc float[totalIn] : new float[totalIn];
            inp.Clear();

            // 1) Exact 53-dim dense vector (no heap allocation, no floatMana)
            long life = (long)own.Hero.Health + own.Hero.Armor;
            long other = (long)enemy.Hero.Health + enemy.Hero.Armor;

            long ownAtk = 0, ownHp = 0, ownTauntHp = 0, ownCostSum = 0, ownBoardReady = 0;
            int ownShields = 0, ownDr = 0;
            var ownBoard = own.Board;
            for (int i = 0; i < ownBoard.Count; i++)
            {
                var c = ownBoard[i];
                ownAtk += c.Attack;
                ownHp += c.Health;
                ownCostSum += c.Cost;
                if (c.Taunt) ownTauntHp += c.Health;
                if (c.DivineShield) ownShields++;
                if (DeckPlanEvaluator.Deathrattle(c)) ownDr++;
                if (!c.Frozen) ownBoardReady += c.Attack;
            }
            long ownReady = ownBoardReady + (own.Weapon == null ? 0L : own.Weapon.Attack);

            long enemyAtk = 0, enemyHp = 0, enemyTauntHp = 0, enemyCostSum = 0, enemyBoardReady = 0;
            int enemyShields = 0, enemyDr = 0;
            var enemyBoard = enemy.Board;
            for (int i = 0; i < enemyBoard.Count; i++)
            {
                var c = enemyBoard[i];
                enemyAtk += c.Attack;
                enemyHp += c.Health;
                enemyCostSum += c.Cost;
                if (c.Taunt) enemyTauntHp += c.Health;
                if (c.DivineShield) enemyShields++;
                if (DeckPlanEvaluator.Deathrattle(c)) enemyDr++;
                if (!c.Frozen) enemyBoardReady += c.Attack;
            }
            long enemyReady = enemyBoardReady + (enemy.Weapon == null ? 0L : enemy.Weapon.Attack);

            long handCostSum = 0;
            int unknownHandCount = 0;
            for (int i = 0; i < hand.Count; i++)
            {
                var c = hand[i];
                if (!c.Unknown) handCostSum += Math.Min(10, c.Cost);
                if (c.Unknown || string.IsNullOrEmpty(c.CardId)) unknownHandCount++;
            }

            Span<float> raw = stackalloc float[53];
            raw[0] = 1f;
            raw[1] = Math.Min(turn, 30) / 10.0f;
            raw[2] = (float)(life / 10.0);
            raw[3] = (float)(other / 10.0);
            raw[4] = (float)(Math.Max(0, 12 - life) / 10.0);
            raw[5] = (float)(Math.Max(0, 12 - other) / 10.0);
            raw[6] = ownBoard.Count;
            raw[7] = enemyBoard.Count;
            raw[8] = (float)(ownAtk / 5.0);
            raw[9] = (float)(enemyAtk / 5.0);
            raw[10] = (float)(ownHp / 5.0);
            raw[11] = (float)(enemyHp / 5.0);
            raw[12] = (float)(ownTauntHp / 5.0);
            raw[13] = (float)(enemyTauntHp / 5.0);
            raw[14] = ownShields;
            raw[15] = enemyShields;
            raw[16] = hand.Count;
            raw[17] = enemy.Hand.Count;
            raw[18] = (float)(handCostSum / 10.0);
            raw[19] = (float)(own.BaseMana / 5.0);
            raw[20] = (float)(enemy.BaseMana / 5.0);
            raw[21] = Math.Min(30, own.DeckCount) / 10.0f;
            raw[22] = Math.Min(30, enemy.DeckCount) / 10.0f;
            raw[23] = own.Weapon == null ? 0f : (float)((long)own.Weapon.Attack * own.Weapon.Durability / 5.0);
            raw[24] = enemy.Weapon == null ? 0f : (float)((long)enemy.Weapon.Attack * enemy.Weapon.Durability / 5.0);
            raw[25] = (float)(ownCostSum / 10.0);
            raw[26] = (float)(enemyCostSum / 10.0);
            raw[27] = ownDr;
            raw[28] = enemyDr;
            raw[29] = (float)(Math.Max(0, enemyReady - life + 1) / 5.0);
            raw[30] = (float)(Math.Max(0, ownReady - other + 1) / 5.0);
            raw[31] = (float)(ownReady / 5.0);
            raw[32] = (float)(enemyReady / 5.0);

            raw[33] = own.PlayerId == 1 ? 1f : 0f;
            raw[34] = own.Hero.Armor / 10.0f;
            raw[35] = enemy.Hero.Armor / 10.0f;
            raw[36] = own.Hero.Health / 10.0f;
            raw[37] = enemy.Hero.Health / 10.0f;
            raw[38] = own.Quests.Count == 0 ? -1.0f : DeckPlanEvaluator.Tag(own.Quests[0], GameTag.QUEST_PROGRESS) / 10.0f;
            raw[39] = own.Quests.Count > 0 ? 1f : 0f;
            raw[40] = enemy.Quests.Count > 0 ? 1f : 0f;
            raw[41] = unknownHandCount;
            var enemyCls = enemy.Class;
            for (int i = 0; i < 11; i++)
                raw[42 + i] = enemyCls == AllElevenClasses[i] ? 1f : 0f;

            for (int i = 0; i < 53; i++)
            {
                float c = Math.Clamp(raw[i], -50f, 50f);
                inp[i] = (c - DenseMean[i]) / DenseStd[i];
            }

            // 2) Hand pool: mean (D) + max (D) at offset 53
            PoolHand(hand, inp.Slice(53, 2 * d), d);
            // 3) OwnBoard pool: sum/sqrt(N) (D) + max (D) at offset 53 + 2*d
            PoolBoard(own, inp.Slice(53 + 2 * d, 2 * d), d);
            // 4) EnemyBoard pool: sum/sqrt(N) (D) + max (D) at offset 53 + 4*d
            PoolBoard(enemy, inp.Slice(53 + 4 * d, 2 * d), d);

            return ForwardFromNormalizedInput(inp);
        }

        private void PoolHand(IReadOnlyList<FairCard> hand, Span<float> dst, int d)
        {
            Span<float> sumV = d <= 64 ? stackalloc float[d] : new float[d];
            Span<float> maxV = d <= 64 ? stackalloc float[d] : new float[d];
            sumV.Clear();
            maxV.Fill(float.NegativeInfinity);
            int cnt = 0;

            ReadOnlySpan<float> embAll = CardEmb;
            ReadOnlySpan<float> hw = HandAttrW;
            ReadOnlySpan<float> hb = HandAttrB;

            for (int k = 0; k < hand.Count; k++)
            {
                var c = hand[k];
                if (c.Unknown || string.IsNullOrEmpty(c.CardId)) continue;
                cnt++;
                int printed = GetPrintedCost(c.CardId, c.Cost);
                float a0 = Math.Min(15, c.Cost) / 10.0f;
                float a1 = Math.Clamp(printed - c.Cost, -5, 10) / 5.0f;
                int eOff = VocabId(c.CardId) * d;
                for (int i = 0; i < d; i++)
                {
                    int wi = i * 2;
                    float val = embAll[eOff + i] + hb[i] + hw[wi] * a0 + hw[wi + 1] * a1;
                    sumV[i] += val;
                    if (val > maxV[i]) maxV[i] = val;
                }
            }
            if (cnt == 0) return;
            float inv = 1.0f / cnt;
            for (int i = 0; i < d; i++)
            {
                dst[i] = sumV[i] * inv;
                dst[d + i] = maxV[i];
            }
        }

        private void PoolBoard(FairPlayer p, Span<float> dst, int d)
        {
            Span<float> sumV = d <= 64 ? stackalloc float[d] : new float[d];
            Span<float> maxV = d <= 64 ? stackalloc float[d] : new float[d];
            sumV.Clear();
            maxV.Fill(float.NegativeInfinity);
            int cnt = 0;

            ReadOnlySpan<float> embAll = CardEmb;
            ReadOnlySpan<float> bw = BoardAttrW;
            ReadOnlySpan<float> bb = BoardAttrB;

            var board = p.Board;
            for (int k = 0; k < board.Count; k++)
            {
                var c = board[k];
                if (c.Unknown || string.IsNullOrEmpty(c.CardId)) continue;
                cnt++;
                float a0 = Math.Min(30, c.Attack) / 10.0f;
                float a1 = Math.Min(30, c.Health) / 10.0f;
                float a2 = c.Taunt ? 1.0f : 0.0f;
                float a3 = c.DivineShield ? 1.0f : 0.0f;
                float a4 = c.Frozen ? 1.0f : 0.0f;
                float a5 = DeckPlanEvaluator.Deathrattle(c) ? 1.0f : 0.0f;
                int eOff = VocabId(c.CardId) * d;
                for (int i = 0; i < d; i++)
                {
                    int wi = i * 7;
                    float val = embAll[eOff + i] + bb[i]
                        + bw[wi] * a0 + bw[wi + 1] * a1 + bw[wi + 2] * a2
                        + bw[wi + 3] * a3 + bw[wi + 4] * a4 + bw[wi + 5] * a5;
                    sumV[i] += val;
                    if (val > maxV[i]) maxV[i] = val;
                }
            }

            var locs = p.Locations;
            for (int k = 0; k < locs.Count; k++)
            {
                var loc = locs[k];
                if (loc.Unknown || string.IsNullOrEmpty(loc.CardId)) continue;
                cnt++;
                float a1 = loc.Durability / 5.0f;
                int eOff = VocabId(loc.CardId) * d;
                for (int i = 0; i < d; i++)
                {
                    int wi = i * 7;
                    float val = embAll[eOff + i] + bb[i] + bw[wi + 1] * a1 + bw[wi + 6];
                    sumV[i] += val;
                    if (val > maxV[i]) maxV[i] = val;
                }
            }

            if (cnt == 0) return;
            float invSqrt = 1.0f / MathF.Sqrt(cnt);
            for (int i = 0; i < d; i++)
            {
                dst[i] = sumV[i] * invSqrt;
                dst[d + i] = maxV[i];
            }
        }

        public float PredictLogit(RerankSample s)
        {
            int d = EmbDim;
            int totalIn = 53 + 6 * d;
            Span<float> inp = totalIn <= 512 ? stackalloc float[totalIn] : new float[totalIn];
            inp.Clear();

            var sd = s.Dense;
            var hand = s.Hand ?? [];
            float unknownHand = Math.Max(0.0f, (float)sd[16] - hand.Length);

            Span<float> raw = stackalloc float[53];
            for (int i = 0; i < 38; i++) raw[i] = (float)sd[i];
            for (int i = 0; i < 3; i++) raw[38 + i] = (float)sd[39 + i];
            raw[41] = unknownHand;
            for (int i = 0; i < 11; i++) raw[42 + i] = (float)sd[44 + i];

            for (int i = 0; i < 53; i++)
            {
                float c = Math.Clamp(raw[i], -50f, 50f);
                inp[i] = (c - DenseMean[i]) / DenseStd[i];
            }

            // Hand pool
            if (hand.Length > 0)
            {
                Span<float> sumV = d <= 64 ? stackalloc float[d] : new float[d];
                Span<float> maxV = d <= 64 ? stackalloc float[d] : new float[d];
                sumV.Clear();
                maxV.Fill(float.NegativeInfinity);
                for (int k = 0; k < hand.Length; k++)
                {
                    var c = hand[k];
                    int eOff = VocabId(c.Id) * d;
                    float a0 = (float)c.Cost, a1 = (float)c.CostDelta;
                    for (int i = 0; i < d; i++)
                    {
                        int wi = i * 2;
                        float val = CardEmb[eOff + i] + HandAttrB[i] + HandAttrW[wi] * a0 + HandAttrW[wi + 1] * a1;
                        sumV[i] += val;
                        if (val > maxV[i]) maxV[i] = val;
                    }
                }
                float inv = 1.0f / hand.Length;
                for (int i = 0; i < d; i++) { inp[53 + i] = sumV[i] * inv; inp[53 + d + i] = maxV[i]; }
            }

            PoolBoardAtoms(s.OwnBoard, inp.Slice(53 + 2 * d, 2 * d), d);
            PoolBoardAtoms(s.EnemyBoard, inp.Slice(53 + 4 * d, 2 * d), d);

            return ForwardFromNormalizedInput(inp);
        }

        private void PoolBoardAtoms(BoardAtom[] items, Span<float> dst, int d)
        {
            if (items == null || items.Length == 0) return;
            Span<float> sumV = d <= 64 ? stackalloc float[d] : new float[d];
            Span<float> maxV = d <= 64 ? stackalloc float[d] : new float[d];
            sumV.Clear();
            maxV.Fill(float.NegativeInfinity);
            for (int k = 0; k < items.Length; k++)
            {
                var m = items[k];
                int eOff = VocabId(m.Id) * d;
                float a0 = (float)m.Atk, a1 = (float)m.Hp, a2 = (float)m.Taunt, a3 = (float)m.Shield,
                      a4 = (float)m.Frozen, a5 = (float)m.Deathrattle, a6 = (float)m.IsLoc;
                for (int i = 0; i < d; i++)
                {
                    int wi = i * 7;
                    float val = CardEmb[eOff + i] + BoardAttrB[i]
                        + BoardAttrW[wi] * a0 + BoardAttrW[wi + 1] * a1 + BoardAttrW[wi + 2] * a2
                        + BoardAttrW[wi + 3] * a3 + BoardAttrW[wi + 4] * a4 + BoardAttrW[wi + 5] * a5
                        + BoardAttrW[wi + 6] * a6;
                    sumV[i] += val;
                    if (val > maxV[i]) maxV[i] = val;
                }
            }
            float invSqrt = 1.0f / MathF.Sqrt(items.Length);
            for (int i = 0; i < d; i++) { dst[i] = sumV[i] * invSqrt; dst[d + i] = maxV[i]; }
        }
    }

    internal sealed class SearchValueEnsemble
    {
        private readonly SearchValueNet[] _nets;

        private SearchValueEnsemble(SearchValueNet[] nets) => _nets = nets;

        public static SearchValueEnsemble Load(string spec)
        {
            var paths = spec.Split('|', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries);
            if (paths.Length == 0) throw new ArgumentException("Empty search model spec.");
            var nets = paths.Select(p => JsonSerializer.Deserialize<SearchValueNet>(File.ReadAllText(p))).ToArray();
            return new SearchValueEnsemble(nets);
        }

        [MethodImpl(MethodImplOptions.AggressiveInlining)]
        public double PredictLogit(FairPlayer own, FairPlayer enemy, int turn, IReadOnlyList<FairCard> hand)
        {
            double sum = 0;
            for (int i = 0; i < _nets.Length; i++)
                sum += _nets[i].PredictLogit(own, enemy, turn, hand);
            return sum / _nets.Length;
        }

        public double PredictLogit(RerankSample sample)
        {
            double sum = 0;
            for (int i = 0; i < _nets.Length; i++)
                sum += _nets[i].PredictLogit(sample);
            return sum / _nets.Length;
        }

        public Func<FairPlayer, FairPlayer, int, IReadOnlyDictionary<string, int>, IReadOnlyList<FairCard>, IReadOnlyList<string>, double, bool, double> CreateHook(
            double hMix, double nnScale, bool applyOnReply)
        {
            return (own, enemy, turn, deck, hand, oppPlayed, handcraftedValue, reversed) =>
            {
                if (reversed && !applyOnReply) return handcraftedValue;
                double v = PredictLogit(own, enemy, turn, hand);
                return hMix * handcraftedValue + nnScale * v;
            };
        }
    }

    // search-verify <modelSpec> <verify-samples.jsonl> <verify-refs.json>
    public static int SearchVerify(string[] args)
    {
        if (args.Length < 3)
        {
            Console.Error.WriteLine("Usage: Experiment search-verify <modelSpec> <verify-samples.jsonl> <verify-refs.json>");
            return 2;
        }
        var ens = SearchValueEnsemble.Load(args[0]);
        var refs = JsonSerializer.Deserialize<double[]>(File.ReadAllText(args[2]));
        var samples = File.ReadLines(args[1]).Select(l => JsonSerializer.Deserialize<RerankSample>(l)).ToArray();
        if (samples.Length != refs.Length)
            throw new InvalidDataException($"Length mismatch: samples={samples.Length}, refs={refs.Length}");

        double maxErr = 0;
        for (int i = 0; i < samples.Length; i++)
        {
            double pred = ens.PredictLogit(samples[i]);
            double err = Math.Abs(pred - refs[i]);
            if (err > maxErr) maxErr = err;
        }

        // Benchmark 10,000 calls using real FairFacts snapshots constructed from a quick game
        var meta = ExperimentMeta.Load("black-empire");
        var decks = LabReadDecks("all", meta, "standard-decks-top50.json");
        InstallPool(decks);
        var brain = new BrainOptions(replyPrior: ReplyPrior.Inferred, inferenceFloor: 0.15,
            excludedDecks: LocalDecks.PlayerCoreStarterDecks.Select(d => d.Id));
        var pilot = BuildCleanGolden(decks[0], brain);
        var game = CreateGame(decks[0], decks[1], 1, 2500000, meta);
        while (game.State != State.COMPLETE && game.Step == Step.BEGIN_MULLIGAN)
        {
            var legal = Legal(game, 0);
            Apply(game, GoldenMulliganTask(game, legal[0].Controller.PlayerId, decks[0], pilot, legal));
        }
        var fair = pilot.Options.FairViewFactory(game, 1, 2500000, LabDeckStyles.StyleFor(LabArchetype(decks[0])));
        var f = fair.Facts;
        double sink = 0;
        // Warmup
        for (int i = 0; i < 200; i++) sink += ens.PredictLogit(f.Own, f.Opponent, f.Turn, f.Own.Hand);

        var sw = Stopwatch.StartNew();
        const int benchN = 10000;
        for (int i = 0; i < benchN; i++)
            sink += ens.PredictLogit(f.Own, f.Opponent, f.Turn, f.Own.Hand);
        sw.Stop();
        double usPerCall = sw.Elapsed.TotalMilliseconds * 1000.0 / benchN;

        Console.WriteLine(JsonSerializer.Serialize(new
        {
            Count = samples.Length,
            MaxAbsError = maxErr,
            UsPerCall = Math.Round(usPerCall, 3),
            BenchSink = Math.Round(sink, 4)
        }));
        return maxErr < 1e-4 ? 0 : 1;
    }
}
