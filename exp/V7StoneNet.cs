using System.Buffers;
using System.Diagnostics;
using System.Text.Json;
using System.Text.Json.Serialization;
using SabberStoneCore.Enums;
using static TurnValueExperiment.MetaTransformerNet;

internal static partial class TurnValueExperiment
{
    internal sealed class V7StoneNet : IV7Evaluator
    {
        public int EmbDim { get; set; } = 64;
        public int DModel { get; set; } = 128;
        public int NHeads { get; set; } = 4;
        public int FfnDim { get; set; } = 256;
        public int Layers { get; set; } = 3;
        public int PolicyHidden { get; set; } = 128;
        public int ValueHidden { get; set; } = 64;
        public float LnEps { get; set; } = 1e-5f;
        public int HandAttrDim { get; set; } = 9;
        public int BoardAttrDim { get; set; } = 20;
        public int EffectAttrDim { get; set; } = 10;
        public int GlobalRulesDim { get; set; } = 20;
        public int ActionDim { get; set; } = 14;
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
        public float[] TokProjW { get; set; }
        public float[] TokProjB { get; set; }
        public float[] ClsProjW { get; set; }
        public float[] ClsProjB { get; set; }
        public float[] ZoneEmb { get; set; }
        public TransformerBlockWeights[] Blocks { get; set; }
        public float[] LnOutGamma { get; set; }
        public float[] LnOutBeta { get; set; }
        public float[] ValFc1W { get; set; }
        public float[] ValFc1B { get; set; }
        public float[] ValFc2W { get; set; }
        public float ValFc2B { get; set; }
        public float[] PolActW { get; set; }
        public float[] PolActB { get; set; }
        public float[] PolHead1W { get; set; }
        public float[] PolHead1B { get; set; }
        public float[] PolHead2W { get; set; }
        public float PolHead2B { get; set; }

        private int DenseSize => 64 + GlobalRulesDim;
        private int ClsInputSize => DenseSize + 2 * EmbDim;
        private int ActionInputSize => ActionDim + 2 * DModel;
        private const int HandZone = 1, OwnBoardZone = 2, EnemyBoardZone = 3, OwnEffectZone = 4, EnemyEffectZone = 5;

        internal sealed record ActionInput(
            string ActionType, string SourceCardId = "", string TargetCardId = "",
            int ChooseOne = -1, int Position = -1, bool TargetIsHero = false);

        public static V7StoneNet Load(string path)
        {
            using var stream = File.OpenRead(path);
            var net = JsonSerializer.Deserialize<V7StoneNet>(stream, V7Json)
                ?? throw new InvalidDataException($"{path}: empty V7 model.");
            net.Validate(path);
            return net;
        }

        private void Validate(string path)
        {
            int e = EmbDim, d = DModel, f = FfnDim, p = PolicyHidden, v = ValueHidden;
            if (e <= 0 || d <= 0 || f <= 0 || p <= 0 || v <= 0 || NHeads <= 0 || d % NHeads != 0
                || HandAttrDim <= 0 || BoardAttrDim <= 0 || EffectAttrDim < 2 || GlobalRulesDim < 0
                || ActionDim < 14 || !float.IsFinite(LnEps) || LnEps <= 0f)
                throw new InvalidDataException($"{path}: invalid V7 dimensions or LayerNorm epsilon.");

            if (Vocab == null || !Vocab.TryGetValue("<UNK>", out int unknown) || unknown != 0
                || Vocab.Values.Any(i => i < 0 || i >= Vocab.Count) || Vocab.Values.Distinct().Count() != Vocab.Count)
                throw new InvalidDataException($"{path}: Vocab must have consecutive IDs with <UNK> at 0.");

            void Check(float[] tensor, int length, string name)
            {
                if (tensor?.Length != length || tensor.Any(x => !float.IsFinite(x)))
                    throw new InvalidDataException($"{path}: {name} must contain {length} finite floats.");
            }

            Check(CardEmb, checked(Vocab.Count * e), nameof(CardEmb));
            Check(DenseMean, DenseSize, nameof(DenseMean));
            Check(DenseStd, DenseSize, nameof(DenseStd));
            if (DenseStd.Any(x => x <= 0f))
                throw new InvalidDataException($"{path}: DenseStd must be positive.");
            Check(HandAttrW, checked(e * HandAttrDim), nameof(HandAttrW));
            Check(HandAttrB, e, nameof(HandAttrB));
            Check(BoardAttrW, checked(e * BoardAttrDim), nameof(BoardAttrW));
            Check(BoardAttrB, e, nameof(BoardAttrB));
            Check(EffectAttrW, checked(e * EffectAttrDim), nameof(EffectAttrW));
            Check(EffectAttrB, e, nameof(EffectAttrB));
            Check(TokProjW, checked(d * e), nameof(TokProjW));
            Check(TokProjB, d, nameof(TokProjB));
            Check(ClsProjW, checked(d * ClsInputSize), nameof(ClsProjW));
            Check(ClsProjB, d, nameof(ClsProjB));
            Check(ZoneEmb, checked(6 * d), nameof(ZoneEmb));
            Check(LnOutGamma, d, nameof(LnOutGamma));
            Check(LnOutBeta, d, nameof(LnOutBeta));
            Check(ValFc1W, checked(v * d), nameof(ValFc1W));
            Check(ValFc1B, v, nameof(ValFc1B));
            Check(ValFc2W, v, nameof(ValFc2W));
            Check(PolActW, checked(p * ActionInputSize), nameof(PolActW));
            Check(PolActB, p, nameof(PolActB));
            Check(PolHead1W, checked(p * (d + p)), nameof(PolHead1W));
            Check(PolHead1B, p, nameof(PolHead1B));
            Check(PolHead2W, p, nameof(PolHead2W));
            if (!float.IsFinite(ValFc2B) || !float.IsFinite(PolHead2B))
                throw new InvalidDataException($"{path}: non-finite output bias.");
            if (Blocks == null)
                throw new InvalidDataException($"{path}: Blocks is required.");
            Layers = Blocks.Length;
            for (int i = 0; i < Blocks.Length; i++)
            {
                var block = Blocks[i] ?? throw new InvalidDataException($"{path}: null Blocks[{i}].");
                string prefix = $"Blocks[{i}].";
                Check(block.Ln1Gamma, d, prefix + nameof(block.Ln1Gamma));
                Check(block.Ln1Beta, d, prefix + nameof(block.Ln1Beta));
                Check(block.QkvW, checked(3 * d * d), prefix + nameof(block.QkvW));
                Check(block.QkvB, checked(3 * d), prefix + nameof(block.QkvB));
                Check(block.OutW, checked(d * d), prefix + nameof(block.OutW));
                Check(block.OutB, d, prefix + nameof(block.OutB));
                Check(block.Ln2Gamma, d, prefix + nameof(block.Ln2Gamma));
                Check(block.Ln2Beta, d, prefix + nameof(block.Ln2Beta));
                Check(block.Ffn1W, checked(f * d), prefix + nameof(block.Ffn1W));
                Check(block.Ffn1B, f, prefix + nameof(block.Ffn1B));
                Check(block.Ffn2W, checked(d * f), prefix + nameof(block.Ffn2W));
                Check(block.Ffn2B, d, prefix + nameof(block.Ffn2B));
            }
        }

        private ReadOnlySpan<float> Embedding(string id) =>
            CardEmb.AsSpan((id != null && Vocab.TryGetValue(id, out int i) ? i : 0) * EmbDim, EmbDim);

        private void Mean(CountAtom[] counts, Span<float> output)
        {
            output.Clear();
            if (counts == null) return;
            long total = 0;
            foreach (var item in counts)
            {
                if (item.Count <= 0) continue;
                var embedding = Embedding(item.Id);
                for (int i = 0; i < output.Length; i++) output[i] += item.Count * embedding[i];
                total += item.Count;
            }
            if (total > 0)
                for (int i = 0; i < output.Length; i++) output[i] /= total;
        }

        private void AddToken(string id, ReadOnlySpan<float> attrs, float[] weights, float[] bias,
            int zone, Span<float> embedding, Span<float> destination)
        {
            Linear(attrs, weights, bias, embedding, attrs.Length, EmbDim);
            var card = Embedding(id);
            for (int i = 0; i < embedding.Length; i++) embedding[i] += card[i];
            Linear(embedding, TokProjW, TokProjB, destination, EmbDim, DModel);
            AddZone(destination, zone);
        }

        private void AddZone(Span<float> token, int zone)
        {
            var vector = ZoneEmb.AsSpan(zone * DModel, DModel);
            for (int i = 0; i < token.Length; i++) token[i] += vector[i];
        }

        private static int TokenCount(MetaSample sample) => 1 + (sample.Hand?.Length ?? 0)
            + (sample.OwnBoard?.Length ?? 0) + (sample.EnemyBoard?.Length ?? 0)
            + (sample.OwnEffects?.Length ?? 0) + (sample.EnemyEffects?.Length ?? 0);

        private void Encode(MetaSample sample, Span<float> tokens)
        {
            if (sample.Dense64?.Length != 64)
                throw new InvalidDataException("V7 requires 64 base dense features.");

            Span<float> clsInput = ClsInputSize <= 512 ? stackalloc float[ClsInputSize] : new float[ClsInputSize];
            for (int i = 0; i < 64; i++) clsInput[i] = (float)sample.Dense64[i];
            var rules = clsInput.Slice(64, GlobalRulesDim);
            rules.Clear();
            if (sample.GlobalRules12 is { } rawRules)
            {
                for (int i = 0; i < Math.Min(rawRules.Length, rules.Length); i++) rules[i] = (float)rawRules[i];
            }
            else if (!rules.IsEmpty)
            {
                Span<float> defaults = stackalloc float[20];
                MetaSearchNet.FillGlobalRules20(sample, defaults);
                defaults[..Math.Min(rules.Length, defaults.Length)].CopyTo(rules);
            }
            for (int i = 0; i < DenseSize; i++) clsInput[i] = (clsInput[i] - DenseMean[i]) / DenseStd[i];
            Mean(sample.OwnDeck, clsInput.Slice(DenseSize, EmbDim));
            Mean(sample.OppPlayed, clsInput[(DenseSize + EmbDim)..]);
            Linear(clsInput, ClsProjW, ClsProjB, tokens[..DModel], ClsInputSize, DModel);
            AddZone(tokens[..DModel], 0);

            int attrDim = Math.Max(Math.Max(20, HandAttrDim), Math.Max(BoardAttrDim, EffectAttrDim));
            Span<float> attrs = attrDim <= 128 ? stackalloc float[attrDim] : new float[attrDim];
            Span<float> embedding = EmbDim <= 256 ? stackalloc float[EmbDim] : new float[EmbDim];
            int index = 1;
            if (sample.Hand is { Length: > 0 })
            {
                attrs.Clear();
                foreach (var card in sample.Hand)
                {
                    attrs[0] = (float)card.Cost;
                    attrs[1] = (float)card.CostDelta;
                    attrs[2] = (float)card.Playable;
                    attrs[3] = (float)card.ScriptData1Log;
                    attrs[4] = (float)card.HasScriptData1;
                    attrs[5] = (float)card.HandStatBoost;
                    attrs[6] = (float)card.HandKeywordScore;
                    attrs[7] = (float)card.HasAttachedOrStored;
                    attrs[8] = (float)card.HandStatsTotal;
                    AddToken(card.Id, attrs[..HandAttrDim], HandAttrW, HandAttrB, HandZone,
                        embedding, tokens.Slice(index++ * DModel, DModel));
                }
            }
            attrs.Clear();
            for (int zone = OwnBoardZone; zone <= EnemyBoardZone; zone++)
                foreach (var card in (zone == OwnBoardZone ? sample.OwnBoard : sample.EnemyBoard) ?? [])
                {
                    FillBoardAtomAttributes(card, attrs[..20]);
                    AddToken(card.Id, attrs[..BoardAttrDim], BoardAttrW, BoardAttrB, zone,
                        embedding, tokens.Slice(index++ * DModel, DModel));
                }
            int kinds = EffectAttrDim - 2;
            for (int zone = OwnEffectZone; zone <= EnemyEffectZone; zone++)
                foreach (var effect in (zone == OwnEffectZone ? sample.OwnEffects : sample.EnemyEffects) ?? [])
                {
                    attrs[..kinds].Clear();
                    if ((uint)effect.Kind < (uint)kinds) attrs[effect.Kind] = 1f;
                    attrs[kinds] = (float)Math.Clamp(effect.Val1, -10.0, 10.0);
                    attrs[kinds + 1] = (float)Math.Clamp(effect.Val2, -10.0, 10.0);
                    AddToken(effect.Id, attrs[..EffectAttrDim], EffectAttrW, EffectAttrB, zone,
                        embedding, tokens.Slice(index++ * DModel, DModel));
                }

            RunTransformerBlocks(tokens, index, DModel, NHeads, FfnDim, LnEps, Blocks, gelu: true);
            for (int t = 0; t < index; t++)
            {
                var token = tokens.Slice(t * DModel, DModel);
                LayerNorm(token, token, LnOutGamma, LnOutBeta, LnEps);
            }
        }

        private static int Find<T>(T[] group, string id, Func<T, string> cardId, int offset)
        {
            if (group != null)
                for (int i = 0; i < group.Length; i++)
                    if (string.Equals(cardId(group[i]), id, StringComparison.Ordinal)) return offset + i;
            return -1;
        }

        private void Context(MetaSample sample, string id, bool source, ReadOnlySpan<float> tokens,
            Span<float> output)
        {
            if (string.IsNullOrEmpty(id))
            {
                output.Clear();
                return;
            }

            const int hand = 1;
            int own = hand + (sample.Hand?.Length ?? 0);
            int enemy = own + (sample.OwnBoard?.Length ?? 0);
            int ownEffect = enemy + (sample.EnemyBoard?.Length ?? 0);
            int enemyEffect = ownEffect + (sample.OwnEffects?.Length ?? 0);
            int index;
            if (source)
            {
                index = Find(sample.Hand, id, static c => c.Id, hand);
                if (index < 0) index = Find(sample.OwnBoard, id, static c => c.Id, own);
                if (index < 0) index = Find(sample.OwnEffects, id, static c => c.Id, ownEffect);
            }
            else
            {
                index = Find(sample.EnemyBoard, id, static c => c.Id, enemy);
                if (index < 0) index = Find(sample.OwnBoard, id, static c => c.Id, own);
                if (index < 0) index = Find(sample.Hand, id, static c => c.Id, hand);
                if (index < 0) index = Find(sample.EnemyEffects, id, static c => c.Id, enemyEffect);
            }
            if (index >= 0) tokens.Slice(index * DModel, DModel).CopyTo(output);
            else Linear(Embedding(id), TokProjW, TokProjB, output, EmbDim, DModel);
        }

        private static int TypeIndex(string type) => type switch
        {
            "PLAY_CARD" => 0,
            "ATTACK" or "MINION_ATTACK" => 1,
            "HERO_ATTACK" => 2,
            "HERO_POWER" => 3,
            "CHOOSE" => 4,
            "END_TURN" => 5,
            "ACTIVATE_OLD_GOD" => 6,
            "TRADE" or "TRADE_CARD" => 7,
            "LOCATION" or "USE_LOCATION" or "ACTIVATE_LOCATION" => 8,
            _ => 9
        };

        private float Value(ReadOnlySpan<float> cls)
        {
            Span<float> hidden = ValueHidden <= 512 ? stackalloc float[ValueHidden] : new float[ValueHidden];
            Linear(cls, ValFc1W, ValFc1B, hidden, DModel, ValueHidden);
            for (int i = 0; i < hidden.Length; i++) hidden[i] = MathF.Max(0f, hidden[i]);
            return ValFc2B + DotSimd(ValFc2W, hidden);
        }

        private void Policy(MetaSample sample, IReadOnlyList<ActionInput> actions, ReadOnlySpan<float> tokens,
            Span<float> logits)
        {
            int inputSize = ActionInputSize, headSize = DModel + PolicyHidden;
            Span<float> input = inputSize <= 512 ? stackalloc float[inputSize] : new float[inputSize];
            Span<float> combined = headSize <= 512 ? stackalloc float[headSize] : new float[headSize];
            Span<float> hidden = PolicyHidden <= 512 ? stackalloc float[PolicyHidden] : new float[PolicyHidden];
            tokens[..DModel].CopyTo(combined);
            var actionHidden = combined[DModel..];
            for (int j = 0; j < actions.Count; j++)
            {
                var action = actions[j];
                int type = TypeIndex(action.ActionType);
                input[..ActionDim].Clear();
                input[type] = 1f;
                input[10] = string.IsNullOrEmpty(action.TargetCardId) && !action.TargetIsHero ? 0f : 1f;
                input[11] = action.ChooseOne >= 0 ? (action.ChooseOne + 1f) / 4f : 0f;
                input[12] = type == 0 && sample.OwnBoard is { Length: > 0 } && action.Position >= 0
                    ? action.Position / 7f : 0f;
                input[13] = action.TargetIsHero ? 1f : 0f;
                Context(sample, action.SourceCardId, true, tokens, input.Slice(ActionDim, DModel));
                Context(sample, action.TargetCardId, false, tokens, input[(ActionDim + DModel)..]);
                Linear(input, PolActW, PolActB, actionHidden, inputSize, PolicyHidden);
                for (int i = 0; i < actionHidden.Length; i++) actionHidden[i] = MathF.Max(0f, actionHidden[i]);
                Linear(combined, PolHead1W, PolHead1B, hidden, headSize, PolicyHidden);
                for (int i = 0; i < hidden.Length; i++) hidden[i] = MathF.Max(0f, hidden[i]);
                logits[j] = PolHead2B + DotSimd(PolHead2W, hidden);
            }
        }

        public (float ValueLogit, float[] PolicyLogits) EvaluateStep(MetaSample sample, IReadOnlyList<ActionInput> actions)
        {
            int size = checked(TokenCount(sample) * DModel);
            var buffer = ArrayPool<float>.Shared.Rent(size);
            try
            {
                var tokens = buffer.AsSpan(0, size);
                Encode(sample, tokens);
                var logits = new float[actions.Count];
                if (logits.Length > 0) Policy(sample, actions, tokens, logits);
                float value = Value(tokens[..DModel]);
                if (!float.IsFinite(value) || Array.Exists(logits, static logit => !float.IsFinite(logit)))
                    throw new InvalidDataException("V7 inference produced a non-finite logit.");
                return (value, logits);
            }
            finally
            {
                ArrayPool<float>.Shared.Return(buffer);
            }
        }

        (float ValueLogit, float[] PolicyLogits) IV7Evaluator.EvaluateStep(MetaSample sample, ActionInput[] actions)
            => EvaluateStep(sample, actions);

        public IReadOnlyList<int> ChooseMulligan(MulliganCard[] offered, bool hasCoin, IReadOnlyList<string> deckCardIds,
            CardClass ownClass, CardClass oppClass, int seed, int drawsPerMask = 16)
            => MetaSearchEnsemble.ChooseMulliganWith(sample => EvaluateStep(sample, []).ValueLogit,
                offered, hasCoin, deckCardIds, ownClass, oppClass, seed, drawsPerMask, mullBonus: null);
    }

    private static readonly JsonSerializerOptions V7Json = new() { PropertyNameCaseInsensitive = true };

    private sealed record V7VerifySample(
        MetaSample MetaSample, V7StoneNet.ActionInput[] Actions, MetaSample Sample = null, double[] Dense84 = null,
        double[] GlobalRules20 = null);

    private sealed class V7VerifyRefs
    {
        public double[] ValueLogits { get; set; }
        public double[][] PolicyLogits { get; set; }
        public double[] Value { get; set; }
        public double[][] Policy { get; set; }
        [JsonPropertyName("value_logits")] public double[] SnakeValue { get; set; }
        [JsonPropertyName("policy_logits")] public double[][] SnakePolicy { get; set; }
    }

    public static int V7Verify(string[] args)
    {
        if (args.Length != 3)
        {
            Console.Error.WriteLine("Usage: Experiment v7-verify <model.json> <verify-samples.jsonl> <verify-refs.json>");
            return 2;
        }

        const double tolerance = 1e-4;
        var model = V7StoneNet.Load(args[0]);
        var samples = File.ReadLines(args[1]).Where(line => !string.IsNullOrWhiteSpace(line))
            .Select(line =>
            {
                var row = JsonSerializer.Deserialize<V7VerifySample>(line, V7Json)
                    ?? throw new InvalidDataException("Null V7 verification sample.");
                var sample = row.MetaSample ?? row.Sample ?? JsonSerializer.Deserialize<MetaSample>(line, V7Json);
                if (row.Dense84 is { Length: >= 64 } dense)
                {
                    sample = sample with { Dense64 = dense[..64] };
                    sample.GlobalRules12 = dense[64..];
                }
                if (row.GlobalRules20 != null) sample.GlobalRules12 = row.GlobalRules20;
                return (Sample: sample, Actions: row.Actions
                    ?? throw new InvalidDataException("Verification sample is missing Actions."));
            }).ToArray();

        var refs = JsonSerializer.Deserialize<V7VerifyRefs>(File.ReadAllText(args[2]), V7Json);
        var value = refs?.ValueLogits ?? refs?.SnakeValue ?? refs?.Value;
        var policy = refs?.PolicyLogits ?? refs?.SnakePolicy ?? refs?.Policy;
        if (samples.Length == 0 || value?.Length != samples.Length || policy?.Length != samples.Length)
            throw new InvalidDataException("V7 verification needs one value and one policy row per sample.");

        double valueError = 0, policyError = 0;
        int actionCount = 0;
        for (int i = 0; i < samples.Length; i++)
        {
            var (sample, actions) = samples[i];
            if (policy[i]?.Length != actions.Length)
                throw new InvalidDataException($"Policy reference length differs from Actions on row {i + 1}.");
            var (actualValue, actualPolicy) = model.EvaluateStep(sample, actions);
            valueError = Math.Max(valueError, Error(actualValue, value[i]));
            for (int j = 0; j < actions.Length; j++)
                policyError = Math.Max(policyError, Error(actualPolicy[j], policy[i][j]));
            actionCount += actions.Length;
        }
        if (actionCount == 0)
            throw new InvalidDataException("V7 verification needs at least one policy reference logit.");

        int repeats = Math.Max(1, (256 + samples.Length - 1) / samples.Length);
        var timer = Stopwatch.StartNew();
        for (int i = 0; i < repeats; i++)
            foreach (var (sample, actions) in samples) model.EvaluateStep(sample, actions);
        timer.Stop();

        bool passed = valueError < tolerance && policyError < tolerance;
        Console.WriteLine(JsonSerializer.Serialize(new
        {
            samples = samples.Length, actions = actionCount, maxValueError = valueError, maxPolicyError = policyError,
            msPerDecision = timer.Elapsed.TotalMilliseconds / (repeats * (double)samples.Length), passed
        }));
        return passed ? 0 : 1;

        static double Error(float actual, double expected)
        {
            double error = Math.Abs(actual - expected);
            return double.IsFinite(error) ? error : double.MaxValue;
        }
    }
}
