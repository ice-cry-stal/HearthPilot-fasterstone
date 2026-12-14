using System.Diagnostics;
using System.Numerics;
using System.Text.Json;
using SabberStoneCore.Enums;
using SabberStoneCore.Model.Entities;
using SabberStoneCore.Tasks.PlayerTasks;

internal static partial class TurnValueExperiment
{
    internal sealed class ActionDeltaNet
    {
        private const int DenseDim = 76, HandDim = 8, BoardDim = 14, EffectDim = 7, ActionDim = 10;

        public int EmbDim { get; set; }
        public int HiddenDim { get; set; }
        public int HeadDim { get; set; }
        public float LnEps { get; set; } = 1e-5f;
        public Dictionary<string, int> Vocab { get; set; }
        public float[] CardEmb { get; set; }
        public float[] DenseMean { get; set; }
        public float[] DenseStd { get; set; }
        public float[] HandAttrW { get; set; }
        public float[] HandAttrB { get; set; }
        public float[] BoardAttrW { get; set; }
        public float[] BoardAttrB { get; set; }
        public float[] EffectAttrW { get; set; }
        public float[] EffectAttrB { get; set; }
        public float[] StateLnGamma { get; set; }
        public float[] StateLnBeta { get; set; }
        public float[] StateFcW { get; set; }
        public float[] StateFcB { get; set; }
        public float[] ActFcW { get; set; }
        public float[] ActFcB { get; set; }
        public float[] Head1W { get; set; }
        public float[] Head1B { get; set; }
        public float[] Head2W { get; set; }
        public float[] Head2B { get; set; }

        private int StateInputSize => DenseDim + 10 * EmbDim;
        private int ActionInputSize => ActionDim + 2 * EmbDim;

        internal void Validate(string path)
        {
            void Check(float[] values, int length, string name)
            {
                if (values?.Length != length)
                    throw new InvalidDataException($"{path}: expected {length} elements in {name}.");
            }

            if (EmbDim <= 0 || HiddenDim <= 0 || HeadDim <= 0 || !(LnEps > 0f)
                || Vocab == null || !Vocab.TryGetValue("<UNK>", out int unk) || unk != 0
                || Vocab.Values.Any(id => id < 0 || id >= Vocab.Count))
                throw new InvalidDataException($"{path}: invalid action-delta model dimensions or vocabulary.");

            Check(CardEmb, Vocab.Count * EmbDim, nameof(CardEmb));
            Check(DenseMean, DenseDim, nameof(DenseMean));
            Check(DenseStd, DenseDim, nameof(DenseStd));
            if (DenseStd.Any(std => !(std > 0f)))
                throw new InvalidDataException($"{path}: DenseStd must be positive.");
            Check(HandAttrW, EmbDim * HandDim, nameof(HandAttrW));
            Check(HandAttrB, EmbDim, nameof(HandAttrB));
            Check(BoardAttrW, EmbDim * BoardDim, nameof(BoardAttrW));
            Check(BoardAttrB, EmbDim, nameof(BoardAttrB));
            Check(EffectAttrW, EmbDim * EffectDim, nameof(EffectAttrW));
            Check(EffectAttrB, EmbDim, nameof(EffectAttrB));
            Check(StateLnGamma, StateInputSize, nameof(StateLnGamma));
            Check(StateLnBeta, StateInputSize, nameof(StateLnBeta));
            Check(StateFcW, HiddenDim * StateInputSize, nameof(StateFcW));
            Check(StateFcB, HiddenDim, nameof(StateFcB));
            Check(ActFcW, HiddenDim * ActionInputSize, nameof(ActFcW));
            Check(ActFcB, HiddenDim, nameof(ActFcB));
            Check(Head1W, HeadDim * 2 * HiddenDim, nameof(Head1W));
            Check(Head1B, HeadDim, nameof(Head1B));
            Check(Head2W, HeadDim, nameof(Head2W));
            Check(Head2B, 1, nameof(Head2B));
        }

        private ReadOnlySpan<float> Embedding(string cardId)
        {
            int id = !string.IsNullOrEmpty(cardId) && Vocab.TryGetValue(cardId, out int found) ? found : 0;
            return CardEmb.AsSpan(id * EmbDim, EmbDim);
        }

        private static float DotSimd(ReadOnlySpan<float> a, ReadOnlySpan<float> b)
        {
            int i = 0;
            float sum = 0f;
            int width = Vector<float>.Count;
            if (Vector.IsHardwareAccelerated && a.Length >= width)
            {
                var acc = Vector<float>.Zero;
                for (; i <= a.Length - width; i += width)
                    acc += new Vector<float>(a.Slice(i, width)) * new Vector<float>(b.Slice(i, width));
                sum = Vector.Sum(acc);
            }
            for (; i < a.Length; i++) sum += a[i] * b[i];
            return sum;
        }

        private void LayerNorm(Span<float> input)
        {
            float mean = 0f;
            foreach (float v in input) mean += v;
            mean /= input.Length;
            float variance = 0f;
            foreach (float v in input)
            {
                float diff = v - mean;
                variance += diff * diff;
            }

            float invStd = 1f / MathF.Sqrt(variance / input.Length + LnEps);
            for (int i = 0; i < input.Length; i++)
                input[i] = (input[i] - mean) * invStd * StateLnGamma[i] + StateLnBeta[i];
        }

        private static void LinearRelu(ReadOnlySpan<float> input, ReadOnlySpan<float> weights,
            ReadOnlySpan<float> bias, Span<float> output)
        {
            for (int i = 0; i < output.Length; i++)
            {
                float v = bias[i] + DotSimd(weights.Slice(i * input.Length, input.Length), input);
                output[i] = MathF.Max(0f, v);
            }
        }

        private static void FinishPool(Span<float> sum, float divisor)
        {
            for (int i = 0; i < sum.Length; i++) sum[i] /= divisor;
        }

        private void AccumulateToken(string id, ReadOnlySpan<float> attrs, ReadOnlySpan<float> weights,
            ReadOnlySpan<float> bias, Span<float> sum, Span<float> max)
        {
            var emb = Embedding(id);
            for (int i = 0; i < sum.Length; i++)
            {
                float projection = bias[i] + DotSimd(weights.Slice(i * attrs.Length, attrs.Length), attrs);
                float value = emb[i] + projection;
                sum[i] += value;
                if (!max.IsEmpty) max[i] = MathF.Max(max[i], value);
            }
        }

        private void AccumulateHand(CardAtom card, Span<float> attrs, Span<float> sum, Span<float> max)
        {
            attrs[0] = (float)card.Cost;
            attrs[1] = (float)card.CostDelta;
            attrs[2] = (float)card.ScriptData1Log;
            attrs[3] = (float)card.HasScriptData1;
            attrs[4] = (float)card.HandStatBoost;
            attrs[5] = (float)card.HandKeywordScore;
            attrs[6] = (float)card.HasAttachedOrStored;
            attrs[7] = (float)card.HandStatsTotal;
            AccumulateToken(card.Id, attrs, HandAttrW, HandAttrB, sum, max);
        }

        private void PoolHand(FairPlayer player, Span<float> dst)
        {
            Span<float> attrs = stackalloc float[HandDim];
            var sum = dst[..EmbDim];
            var max = dst[EmbDim..];
            max.Fill(float.NegativeInfinity);
            int count = 0;
            foreach (var card in player.Hand)
            {
                if (card.Unknown || string.IsNullOrEmpty(card.CardId)) continue;
                AccumulateHand(BuildHandAtom(card, player.Mana), attrs, sum, max);
                count++;
            }
            if (count == 0) max.Clear();
            else FinishPool(sum, count);
        }

        private void PoolHand(CardAtom[] hand, Span<float> dst)
        {
            if (hand == null || hand.Length == 0) return;
            Span<float> attrs = stackalloc float[HandDim];
            var sum = dst[..EmbDim];
            var max = dst[EmbDim..];
            max.Fill(float.NegativeInfinity);
            foreach (var card in hand) AccumulateHand(card, attrs, sum, max);
            FinishPool(sum, hand.Length);
        }

        private void PoolBoard(BoardAtom[] board, Span<float> dst)
        {
            if (board == null || board.Length == 0) return;
            Span<float> attrs = stackalloc float[BoardDim];
            var sum = dst[..EmbDim];
            var max = dst[EmbDim..];
            max.Fill(float.NegativeInfinity);
            foreach (var atom in board)
            {
                FillBoardAtomAttributes(atom, attrs);
                AccumulateToken(atom.Id, attrs, BoardAttrW, BoardAttrB, sum, max);
            }
            FinishPool(sum, MathF.Sqrt(board.Length));
        }

        private void PoolEffectsMean(EffectAtom[] effects, Span<float> dst)
        {
            if (effects == null || effects.Length == 0) return;
            Span<float> attrs = stackalloc float[EffectDim];
            foreach (var effect in effects)
            {
                for (int i = 0; i < 5; i++) attrs[i] = effect.Kind == i ? 1f : 0f;
                attrs[5] = (float)Math.Clamp(effect.Val1, -10.0, 10.0);
                attrs[6] = (float)Math.Clamp(effect.Val2, -10.0, 10.0);
                AccumulateToken(effect.Id, attrs, EffectAttrW, EffectAttrB, dst, Span<float>.Empty);
            }
            FinishPool(dst, effects.Length);
        }

        private void AddEmbedding(string id, int count, Span<float> dst)
        {
            var emb = Embedding(id);
            for (int i = 0; i < dst.Length; i++) dst[i] += count * emb[i];
        }

        private void PoolDeckDict(IReadOnlyDictionary<string, int> deck, Span<float> dst)
        {
            if (deck == null) return;
            int total = 0;
            foreach (var entry in deck)
            {
                if (entry.Value <= 0) continue;
                AddEmbedding(entry.Key, entry.Value, dst);
                total += entry.Value;
            }
            if (total > 0) FinishPool(dst, total);
        }

        private void PoolCountAtomsMean(CountAtom[] atoms, Span<float> dst)
        {
            if (atoms == null) return;
            int total = 0;
            foreach (var atom in atoms)
            {
                if (atom.Count <= 0) continue;
                AddEmbedding(atom.Id, atom.Count, dst);
                total += atom.Count;
            }
            if (total > 0) FinishPool(dst, total);
        }

        private void PoolIdList(IReadOnlyList<string> ids, Span<float> dst)
        {
            if (ids == null || ids.Count == 0) return;
            for (int i = 0; i < ids.Count; i++) AddEmbedding(ids[i], 1, dst);
            FinishPool(dst, ids.Count);
        }

        private void FinishState(Span<float> input, Span<float> dst)
        {
            for (int i = 0; i < DenseDim; i++) input[i] = (input[i] - DenseMean[i]) / DenseStd[i];
            LayerNorm(input);
            LinearRelu(input, StateFcW, StateFcB, dst);
        }

        public void EncodeState(FairBotState state, IReadOnlyList<string> oppPlayed, Span<float> dst)
        {
            var facts = state.Facts;
            var own = facts.Own;
            var enemy = facts.Opponent;
            int d = EmbDim;
            int width = StateInputSize;
            Span<float> input = width <= 512 ? stackalloc float[width] : new float[width];
            input.Clear();
            MetaSearchNet.FillDense64(own, enemy, facts.Turn, own.Hand, input[..64]);
            for (int i = 0; i < 64; i++) input[i] = Math.Clamp(input[i], -50f, 50f);
            var rules = MetaSearchNet.BuildGlobalRules12(own, enemy);
            for (int i = 0; i < 12; i++) input[64 + i] = (float)Math.Clamp(rules[i], -50.0, 50.0);

            PoolHand(own, input.Slice(DenseDim, 2 * d));
            PoolBoard(BuildBoardAtoms(own), input.Slice(DenseDim + 2 * d, 2 * d));
            PoolBoard(BuildBoardAtoms(enemy), input.Slice(DenseDim + 4 * d, 2 * d));
            PoolDeckDict(facts.OwnDeckKnowledge, input.Slice(DenseDim + 6 * d, d));
            PoolIdList(oppPlayed, input.Slice(DenseDim + 7 * d, d));
            PoolEffectsMean(MetaSearchNet.BuildEffectAtoms(own), input.Slice(DenseDim + 8 * d, d));
            PoolEffectsMean(MetaSearchNet.BuildEffectAtoms(enemy), input.Slice(DenseDim + 9 * d, d));
            FinishState(input, dst);
        }

        public void EncodeState(MetaSample s, Span<float> dst)
        {
            int d = EmbDim;
            int width = StateInputSize;
            Span<float> input = width <= 512 ? stackalloc float[width] : new float[width];
            input.Clear();
            for (int i = 0; i < 64; i++) input[i] = (float)Math.Clamp(s.Dense64[i], -50.0, 50.0);
            MetaSearchNet.FillGlobalRules12(s, input.Slice(64, 12));

            PoolHand(s.Hand, input.Slice(DenseDim, 2 * d));
            PoolBoard(s.OwnBoard, input.Slice(DenseDim + 2 * d, 2 * d));
            PoolBoard(s.EnemyBoard, input.Slice(DenseDim + 4 * d, 2 * d));
            PoolCountAtomsMean(s.OwnDeck, input.Slice(DenseDim + 6 * d, d));
            PoolCountAtomsMean(s.OppPlayed, input.Slice(DenseDim + 7 * d, d));
            PoolEffectsMean(s.OwnEffects, input.Slice(DenseDim + 8 * d, d));
            PoolEffectsMean(s.EnemyEffects, input.Slice(DenseDim + 9 * d, d));
            FinishState(input, dst);
        }

        private static int ActionTypeIndex(string type) => type switch
        {
            "PLAY_CARD" => 0,
            "ATTACK" => 1,
            "HERO_POWER" => 2,
            "CHOOSE" => 3,
            "END_TURN" => 4,
            "ACTIVATE_OLD_GOD" => 5,
            "TRADE" => 6,
            _ => 7,
        };

        internal readonly record struct ActionInput(int TypeIndex, string SourceId, string TargetId, int ChooseOne);

        private double ScoreAction(ActionInput action, Span<float> input, Span<float> combined, Span<float> head)
        {
            input[..ActionDim].Clear();
            input[action.TypeIndex] = 1f;
            input[8] = action.ChooseOne >= 0 ? 1f : 0f;
            input[9] = Math.Clamp(action.ChooseOne, -1, 4) / 4f;
            Embedding(action.SourceId).CopyTo(input.Slice(ActionDim, EmbDim));
            Embedding(action.TargetId).CopyTo(input[(ActionDim + EmbDim)..]);

            LinearRelu(input, ActFcW, ActFcB, combined[HiddenDim..]);
            LinearRelu(combined, Head1W, Head1B, head);
            return Head2B[0] + DotSimd(Head2W, head);
        }

        private static string FindCardId(FairPlayer player, int entityId)
        {
            if (player.Hero?.EntityId == entityId) return player.Hero.CardId;
            if (player.HeroPower?.EntityId == entityId) return player.HeroPower.CardId;
            if (player.Weapon?.EntityId == entityId) return player.Weapon.CardId;
            return FindIn(player.Hand, entityId) ?? FindIn(player.Board, entityId)
                ?? FindIn(player.Locations, entityId) ?? FindIn(player.Quests, entityId)
                ?? FindIn(player.Secrets, entityId);

            static string FindIn(IReadOnlyList<FairCard> cards, int id)
            {
                for (int i = 0; i < cards.Count; i++)
                    if (cards[i].EntityId == id) return cards[i].CardId;
                return null;
            }
        }

        internal static ActionInput[] ResolveActions(FairBotState state, IReadOnlyList<BotAction> actions)
        {
            var facts = state.Facts;
            var game = state.FingerprintGame;
            var resolved = new ActionInput[actions.Count];
            Dictionary<BotAction, ChooseTask> choices = null;

            string ResolveCardId(int id) => id == 0 ? "" :
                FindCardId(facts.Own, id) ?? FindCardId(facts.Opponent, id)
                ?? (game.IdEntityDic.TryGetValue(id, out var entity) && entity is not Unknown ? entity.Card.Id : "");

            for (int i = 0; i < actions.Count; i++)
            {
                var action = actions[i];
                string source = ResolveCardId(action.Source);
                string target = ResolveCardId(action.Target);
                if (action.Type == PlayerTaskType.CHOOSE)
                {
                    // A BotAction does not expose the choice entity IDs. Use its matching task in the fair game.
                    if (choices == null)
                    {
                        choices = new Dictionary<BotAction, ChooseTask>();
                        foreach (var task in game.CurrentPlayer.Options().OfType<ChooseTask>())
                            choices.TryAdd(BotAction.From(task), task);
                    }
                    if (choices.TryGetValue(action, out var choice))
                    {
                        if (choice.Controller.Choice is { } pending) source = ResolveCardId(pending.SourceId);
                        if (choice.Choices.Count == 1) target = ResolveCardId(choice.Choices[0]);
                    }
                }

                resolved[i] = new ActionInput(ActionTypeIndex(action.Type.ToString()), source, target, action.ChooseOne);
            }
            return resolved;
        }

        public double[] ScoreActions(FairBotState state, IReadOnlyList<BotAction> actions,
            IReadOnlyList<string> oppPlayed) => ScoreActions(state, ResolveActions(state, actions), oppPlayed);

        internal double[] ScoreActions(FairBotState state, ActionInput[] actions, IReadOnlyList<string> oppPlayed)
        {
            if (actions.Length == 0) return Array.Empty<double>();
            int combinedSize = 2 * HiddenDim;
            int actionSize = ActionInputSize;
            Span<float> combined = combinedSize <= 512 ? stackalloc float[combinedSize] : new float[combinedSize];
            Span<float> input = actionSize <= 256 ? stackalloc float[actionSize] : new float[actionSize];
            Span<float> head = HeadDim <= 256 ? stackalloc float[HeadDim] : new float[HeadDim];
            EncodeState(state, oppPlayed, combined[..HiddenDim]);

            var scores = new double[actions.Length];
            for (int i = 0; i < scores.Length; i++) scores[i] = ScoreAction(actions[i], input, combined, head);
            return scores;
        }

        public double[] ScorePolicyEntries(MetaSample s)
        {
            if (s.MctsPolicy == null || s.MctsPolicy.Length == 0) return Array.Empty<double>();
            int combinedSize = 2 * HiddenDim;
            int actionSize = ActionInputSize;
            Span<float> combined = combinedSize <= 512 ? stackalloc float[combinedSize] : new float[combinedSize];
            Span<float> input = actionSize <= 256 ? stackalloc float[actionSize] : new float[actionSize];
            Span<float> head = HeadDim <= 256 ? stackalloc float[HeadDim] : new float[HeadDim];
            EncodeState(s, combined[..HiddenDim]);

            var scores = new double[s.MctsPolicy.Length];
            for (int i = 0; i < scores.Length; i++)
            {
                var p = s.MctsPolicy[i];
                var action = new ActionInput(ActionTypeIndex(p.ActionType), p.SourceCardId, p.TargetCardId, p.ChooseOne);
                scores[i] = ScoreAction(action, input, combined, head);
            }
            return scores;
        }
    }

    internal sealed class ActionDeltaEnsemble
    {
        private readonly ActionDeltaNet[] nets;

        private ActionDeltaEnsemble(ActionDeltaNet[] nets) => this.nets = nets;

        public static ActionDeltaEnsemble Load(string spec)
        {
            var paths = spec.Split('|', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries);
            if (paths.Length == 0) throw new ArgumentException("Empty action-delta model spec.", nameof(spec));
            return new ActionDeltaEnsemble(paths.Select(path =>
            {
                var net = JsonSerializer.Deserialize<ActionDeltaNet>(File.ReadAllText(path))
                    ?? throw new InvalidDataException($"{path}: empty action-delta model.");
                net.Validate(path);
                return net;
            }).ToArray());
        }

        private double[] Average(Func<ActionDeltaNet, double[]> score)
        {
            var result = score(nets[0]);
            if (nets.Length == 1) return result;
            for (int i = 1; i < nets.Length; i++)
            {
                var next = score(nets[i]);
                for (int j = 0; j < result.Length; j++) result[j] += next[j];
            }
            for (int j = 0; j < result.Length; j++) result[j] /= nets.Length;
            return result;
        }

        public double[] ScoreActions(FairBotState state, IReadOnlyList<BotAction> actions, IReadOnlyList<string> oppPlayed)
        {
            if (actions.Count == 0) return Array.Empty<double>();
            var resolved = ActionDeltaNet.ResolveActions(state, actions);
            return Average(net => net.ScoreActions(state, resolved, oppPlayed));
        }

        public double[] ScorePolicyEntries(MetaSample s) => Average(net => net.ScorePolicyEntries(s));
    }

    public static int DeltaVerify(string[] args)
    {
        if (args.Length != 3)
        {
            Console.Error.WriteLine("Usage: Experiment delta-verify <modelSpec> <verify-samples.jsonl> <verify-s0-refs.json>");
            return 2;
        }

        var ensemble = ActionDeltaEnsemble.Load(args[0]);
        var samples = File.ReadLines(args[1]).Where(line => !string.IsNullOrWhiteSpace(line))
            .Select(line => JsonSerializer.Deserialize<MetaSample>(line)).ToArray();
        var refs = JsonSerializer.Deserialize<double[][]>(File.ReadAllText(args[2]));
        if (samples.Length == 0 || refs == null || samples.Length != refs.Length)
            throw new InvalidDataException("Verification samples and references must have the same nonzero root count.");

        double maxErr = 0;
        int count = 0;
        for (int i = 0; i < samples.Length; i++)
        {
            var pred = ensemble.ScorePolicyEntries(samples[i]
                ?? throw new InvalidDataException($"Missing sample at root {i}."));
            var expected = refs[i];
            if (expected == null || pred.Length < 2 || pred.Length != expected.Length)
                throw new InvalidDataException($"Invalid verification action count at root {i}.");
            count += pred.Length;
            for (int j = 0; j < pred.Length; j++)
            {
                double err = Math.Abs(pred[j] - expected[j]);
                maxErr = Math.Max(maxErr, double.IsFinite(err) ? err : double.PositiveInfinity);
            }
        }

        const int benchRoots = 10000;
        double sink = 0;
        for (int i = 0; i < 200; i++) sink += ensemble.ScorePolicyEntries(samples[i % samples.Length])[0];
        var watch = Stopwatch.StartNew();
        for (int i = 0; i < benchRoots; i++)
            sink += ensemble.ScorePolicyEntries(samples[i % samples.Length])[0];
        watch.Stop();
        GC.KeepAlive(sink);
        double usPerRoot = watch.Elapsed.TotalMilliseconds * 1000.0 / benchRoots;
        Console.WriteLine(JsonSerializer.Serialize(new
        {
            Count = samples.Length,
            Actions = count,
            MaxAbsError = double.IsFinite(maxErr) ? (double?)maxErr : null,
            UsPerRoot = Math.Round(usPerRoot, 3)
        }));
        return maxErr < 1e-4 ? 0 : 1;
    }
}
