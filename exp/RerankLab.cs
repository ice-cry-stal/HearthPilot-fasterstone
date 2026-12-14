extern alias simulator;

using System.Collections.Concurrent;
using System.Diagnostics;
using System.Globalization;
using System.Text.Json;
using SabberStoneCore.Enums;
using SabberStoneCore.Model;
using SabberStoneCore.Model.Entities;
using SabberStoneCore.Tasks.PlayerTasks;

// Clean GoldenPilot finalist reranking lab:
// - Uses real GoldenPilot.Mulligan for both sides (fixes the legacy FastMove mulligan bug).
// - Leaves GoldenContext.PublicInputs null so GoldenPilot's native FairViewFactory computes
//   accurate opponent plays from HistoryFacts.Query.Plays() plus DiscoverSource / Offered.
// - Hooks TurnPlannerJob.FinalistSelector to:
//     (a) collect on-policy card-aware afterstate samples (with safe exploration over non-lethal-vetoed finalists),
//     (b) evaluate both Option 1 (Residual LightGBM) and Option 2 (Card-Embedding Residual MLP) natively in C#.
internal static partial class TurnValueExperiment
{
    internal readonly record struct CardAtom(string Id, double Cost, double CostDelta, double Playable,
        double ScriptData1Log = 0.0, double HasScriptData1 = 0.0, double HandStatBoost = 0.0,
        double HandKeywordScore = 0.0, double HasAttachedOrStored = 0.0, double HandStatsTotal = 0.0);
    internal readonly record struct BoardAtom(string Id, double Atk, double Hp, double Taunt, double Shield, double Frozen,
        double Deathrattle, double IsLoc, double Lifesteal = 0.0, double Poisonous = 0.0, double Reborn = 0.0,
        double Windfury = 0.0, double ElusiveStealth = 0.0, double DeathVal = 0.0, double EffectThreat = 0.0,
        double Damaged = 0.0, double MaxHp = 0.0, double CanAttack = 0.0, double Dormant = 0.0,
        double Silenced = 0.0, double Immune = 0.0);
    internal readonly record struct CountAtom(string Id, int Count);

    internal sealed record RerankSample(
        int Turn, int SafeCount, int ChosenRank, double ReplyScore, double BestReplyScore,
        double[] Dense, double[] OwnDeckFlat,
        CardAtom[] Hand, BoardAtom[] OwnBoard, BoardAtom[] EnemyBoard,
        CountAtom[] OwnDeck, CountAtom[] OppPlayed);

    internal sealed record RerankGame(
        int Seed, string Opponent, int Seat, string Policy, int Winner, int Turns,
        int Decisions, int Explored, int Reranked, int ChangedTop1, RerankSample[] Samples);

    private static readonly CardClass[] AllElevenClasses =
    [
        CardClass.WARRIOR, CardClass.SHAMAN, CardClass.DEATHKNIGHT, CardClass.MAGE, CardClass.PRIEST,
        CardClass.PALADIN, CardClass.HUNTER, CardClass.ROGUE, CardClass.WARLOCK, CardClass.DEMONHUNTER, CardClass.DRUID
    ];

    internal interface IRerankModel
    {
        double Score(RerankSample sample, double blendOverride);
        double DefaultBlend { get; }
    }

    internal sealed class ResidualLgbmReranker : IRerankModel
    {
        public double AnchorSlope { get; set; }
        public double AnchorBias { get; set; }
        public double Blend { get; set; } = 1.0;
        public bool UseReplyFeature { get; set; } = true;
        public int FeatureVersion { get; set; } = 1;
        public string[] OppPlayedVocab { get; set; }
        public string[] EnemyBoardVocab { get; set; }
        public string[] OwnExtraVocab { get; set; }
        public int ExpectedInputs { get; set; }
        public TreeNode[][] Trees { get; set; }
        public double Initial { get; set; }
        public double LearningRate { get; set; } = 1.0;
        public double DefaultBlend => Blend;

        private Dictionary<string, int> _oppPlayedIdx;
        private Dictionary<string, int> _enemyBoardIdx;
        private Dictionary<string, int> _ownExtraIdx;

        private static Dictionary<string, int> BuildIndex(string[] vocab)
        {
            var d = new Dictionary<string, int>(vocab?.Length ?? 0, StringComparer.Ordinal);
            if (vocab != null) for (int i = 0; i < vocab.Length; i++) d[vocab[i]] = i;
            return d;
        }

        private void EnsureVocabIndex()
        {
            _oppPlayedIdx ??= BuildIndex(OppPlayedVocab);
            _enemyBoardIdx ??= BuildIndex(EnemyBoardVocab);
            _ownExtraIdx ??= BuildIndex(OwnExtraVocab);
        }

        public double RawMargin(double[] x)
        {
            double score = Initial;
            foreach (var tree in Trees)
            {
                int idx = 0;
                while (tree[idx].Left >= 0)
                {
                    var split = tree[idx];
                    idx = x[split.Feature] <= split.Threshold ? split.Left : split.Right;
                }
                score += LearningRate * tree[idx].Value;
            }
            return score;
        }

        internal static double[] ExtractAtomSummary(RerankSample s)
        {
            var ownB = s.OwnBoard ?? [];
            var oppB = s.EnemyBoard ?? [];
            var hand = s.Hand ?? [];

            double ownSumAtk = 0, ownSumHp = 0, ownMaxAtk = 0, ownMaxHp = 0;
            double ownTaunt = 0, ownShield = 0, ownDr = 0, ownLoc = 0;
            foreach (var m in ownB)
            {
                ownSumAtk += m.Atk; ownSumHp += m.Hp;
                if (m.Atk > ownMaxAtk) ownMaxAtk = m.Atk;
                if (m.Hp > ownMaxHp) ownMaxHp = m.Hp;
                ownTaunt += m.Taunt; ownShield += m.Shield; ownDr += m.Deathrattle; ownLoc += m.IsLoc;
            }

            double oppSumAtk = 0, oppSumHp = 0, oppMaxAtk = 0, oppMaxHp = 0;
            double oppTaunt = 0, oppShield = 0, oppDr = 0, oppLoc = 0;
            foreach (var m in oppB)
            {
                oppSumAtk += m.Atk; oppSumHp += m.Hp;
                if (m.Atk > oppMaxAtk) oppMaxAtk = m.Atk;
                if (m.Hp > oppMaxHp) oppMaxHp = m.Hp;
                oppTaunt += m.Taunt; oppShield += m.Shield; oppDr += m.Deathrattle; oppLoc += m.IsLoc;
            }

            double handSumCost = 0, handPlayable = 0, handSumDisc = 0, handMaxDisc = 0;
            foreach (var c in hand)
            {
                handSumCost += c.Cost;
                handPlayable += c.Playable;
                handSumDisc += c.CostDelta;
                if (c.CostDelta > handMaxDisc) handMaxDisc = c.CostDelta;
            }
            double handAvgCost = hand.Length > 0 ? handSumCost / hand.Length : 0.0;

            return
            [
                Math.Clamp((s.ReplyScore - s.BestReplyScore) / 100.0, -10.0, 10.0),
                s.Turn / 20.0,
                s.SafeCount / 10.0,
                ownB.Length, ownSumAtk, ownSumHp, ownMaxAtk, ownMaxHp, ownTaunt, ownShield, ownDr, ownLoc,
                oppB.Length, oppSumAtk, oppSumHp, oppMaxAtk, oppMaxHp, oppTaunt, oppShield, oppDr, oppLoc,
                ownSumAtk - oppSumAtk, ownSumHp - oppSumHp, (double)(ownB.Length - oppB.Length),
                hand.Length, handPlayable, handSumCost, handAvgCost, handSumDisc, handMaxDisc
            ];
        }

        public double Score(RerankSample s, double blendOverride)
        {
            double blend = double.IsNaN(blendOverride) ? Blend : blendOverride;
            int offset = UseReplyFeature ? 1 : 0;
            int baseLen = offset + s.Dense.Length + s.OwnDeckFlat.Length;
            double[] x;
            double rForScore = s.ReplyScore / 100.0;
            if (FeatureVersion >= 2)
            {
                rForScore = Math.Clamp(rForScore, -6.0, 6.0);
                EnsureVocabIndex();
                var summary = ExtractAtomSummary(s);
                int nOpp = OppPlayedVocab?.Length ?? 0;
                int nEbd = EnemyBoardVocab?.Length ?? 0;
                int nOwn = OwnExtraVocab?.Length ?? 0;
                x = new double[baseLen + summary.Length + nOpp + nEbd + nOwn];
                if (UseReplyFeature) x[0] = rForScore;
                Array.Copy(s.Dense, 0, x, offset, s.Dense.Length);
                Array.Copy(s.OwnDeckFlat, 0, x, offset + s.Dense.Length, s.OwnDeckFlat.Length);
                int pos = baseLen;
                Array.Copy(summary, 0, x, pos, summary.Length);
                pos += summary.Length;
                if (nOpp > 0 && s.OppPlayed != null)
                    foreach (var a in s.OppPlayed)
                        if (a.Id != null && _oppPlayedIdx.TryGetValue(a.Id, out int k)) x[pos + k] += a.Count;
                pos += nOpp;
                if (nEbd > 0 && s.EnemyBoard != null)
                    foreach (var m in s.EnemyBoard)
                        if (m.Id != null && _enemyBoardIdx.TryGetValue(m.Id, out int k)) x[pos + k] += 1.0;
                pos += nEbd;
                if (nOwn > 0)
                {
                    if (s.OwnBoard != null)
                        foreach (var m in s.OwnBoard)
                            if (m.Id != null && _ownExtraIdx.TryGetValue(m.Id, out int k)) x[pos + k] += Math.Max(1.0, m.Atk);
                    if (s.Hand != null)
                        foreach (var c in s.Hand)
                            if (c.Id != null && _ownExtraIdx.TryGetValue(c.Id, out int k)) x[pos + k] += 1.0;
                }
            }
            else
            {
                x = new double[baseLen];
                if (UseReplyFeature) x[0] = rForScore;
                Array.Copy(s.Dense, 0, x, offset, s.Dense.Length);
                Array.Copy(s.OwnDeckFlat, 0, x, offset + s.Dense.Length, s.OwnDeckFlat.Length);
            }
            double residual = RawMargin(x);
            return AnchorBias + AnchorSlope * rForScore + blend * residual;
        }
    }

    internal sealed class CardEmbedMlpReranker : IRerankModel
    {
        public double AnchorSlope { get; set; }
        public double AnchorBias { get; set; }
        public double Blend { get; set; } = 1.0;
        public int EmbDim { get; set; }
        public Dictionary<string, int> Vocab { get; set; }
        public double[][] CardEmb { get; set; }
        public double[] DenseMean { get; set; }
        public double[] DenseStd { get; set; }
        public double[][] HandAttrW { get; set; }   // [EmbDim][3]
        public double[] HandAttrB { get; set; }     // [EmbDim]
        public double[][] BoardAttrW { get; set; }  // [EmbDim][7]
        public double[] BoardAttrB { get; set; }    // [EmbDim]
        public double[] LnGamma { get; set; }
        public double[] LnBeta { get; set; }
        public double LnEps { get; set; } = 1e-5;
        public double[][] W1 { get; set; }
        public double[] B1 { get; set; }
        public double[][] W2 { get; set; }
        public double[] B2 { get; set; }
        public double[] W3 { get; set; }
        public double B3 { get; set; }
        public double DefaultBlend => Blend;

        private int VocabId(string cardId) =>
            cardId != null && Vocab.TryGetValue(cardId, out int id) ? id : 0;

        private static double GeluTanh(double x)
        {
            // Exact match to PyTorch F.gelu(x, approximate='tanh')
            const double c = 0.7978845608028654; // sqrt(2 / pi)
            return 0.5 * x * (1.0 + Math.Tanh(c * (x + 0.044715 * x * x * x)));
        }

        private void PoolHand(CardAtom[] cards, double[] dst, int offset)
        {
            int d = EmbDim;
            if (cards.Length == 0) return;
            var mean = new double[d];
            var max = new double[d];
            Array.Fill(max, double.NegativeInfinity);
            foreach (var c in cards)
            {
                var emb = CardEmb[VocabId(c.Id)];
                for (int i = 0; i < d; i++)
                {
                    var rw = HandAttrW[i];
                    double v = emb[i] + HandAttrB[i] + rw[0] * c.Cost + rw[1] * c.CostDelta + rw[2] * c.Playable;
                    mean[i] += v;
                    if (v > max[i]) max[i] = v;
                }
            }
            double inv = 1.0 / cards.Length;
            for (int i = 0; i < d; i++)
            {
                dst[offset + i] = mean[i] * inv;
                dst[offset + d + i] = max[i];
            }
        }

        private void PoolBoard(BoardAtom[] cards, double[] dst, int offset)
        {
            int d = EmbDim;
            if (cards.Length == 0) return;
            var sum = new double[d];
            var max = new double[d];
            Array.Fill(max, double.NegativeInfinity);
            foreach (var c in cards)
            {
                var emb = CardEmb[VocabId(c.Id)];
                for (int i = 0; i < d; i++)
                {
                    var rw = BoardAttrW[i];
                    double v = emb[i] + BoardAttrB[i]
                        + rw[0] * c.Atk + rw[1] * c.Hp + rw[2] * c.Taunt
                        + rw[3] * c.Shield + rw[4] * c.Frozen + rw[5] * c.Deathrattle + rw[6] * c.IsLoc;
                    sum[i] += v;
                    if (v > max[i]) max[i] = v;
                }
            }
            double scale = 1.0 / Math.Sqrt(cards.Length);
            for (int i = 0; i < d; i++)
            {
                dst[offset + i] = sum[i] * scale;
                dst[offset + d + i] = max[i];
            }
        }

        private void PoolBag(CountAtom[] items, double[] dst, int offset)
        {
            int d = EmbDim;
            int total = 0;
            foreach (var item in items) total += item.Count;
            if (total == 0) return;
            var sum = new double[d];
            foreach (var item in items)
            {
                if (item.Count <= 0) continue;
                var emb = CardEmb[VocabId(item.Id)];
                for (int i = 0; i < d; i++) sum[i] += item.Count * emb[i];
            }
            double inv = 1.0 / total;
            double scale = 1.0 / Math.Sqrt(total);
            for (int i = 0; i < d; i++)
            {
                dst[offset + i] = sum[i] * inv;
                dst[offset + d + i] = sum[i] * scale;
            }
        }

        public double PredictResidual(RerankSample s)
        {
            int d = EmbDim;
            int denseLen = s.Dense.Length + 1; // replyScore/100 prepended
            int totalIn = denseLen + 10 * d;   // hand(2d) + ownBoard(2d) + enemyBoard(2d) + ownDeck(2d) + oppPlayed(2d)
            var inp = new double[totalIn];
            double rScaled = s.ReplyScore / 100.0;
            inp[0] = (rScaled - DenseMean[0]) / DenseStd[0];
            for (int i = 0; i < s.Dense.Length; i++)
                inp[i + 1] = (s.Dense[i] - DenseMean[i + 1]) / DenseStd[i + 1];

            int off = denseLen;
            PoolHand(s.Hand, inp, off); off += 2 * d;
            PoolBoard(s.OwnBoard, inp, off); off += 2 * d;
            PoolBoard(s.EnemyBoard, inp, off); off += 2 * d;
            PoolBag(s.OwnDeck, inp, off); off += 2 * d;
            PoolBag(s.OppPlayed, inp, off);

            // LayerNorm
            double mu = 0;
            for (int i = 0; i < totalIn; i++) mu += inp[i];
            mu /= totalIn;
            double varSum = 0;
            for (int i = 0; i < totalIn; i++) { double diff = inp[i] - mu; varSum += diff * diff; }
            double invStd = 1.0 / Math.Sqrt(varSum / totalIn + LnEps);
            for (int i = 0; i < totalIn; i++)
                inp[i] = (inp[i] - mu) * invStd * LnGamma[i] + LnBeta[i];

            // Layer 1
            int h1Len = B1.Length;
            var h1 = new double[h1Len];
            for (int i = 0; i < h1Len; i++)
            {
                double acc = B1[i];
                var row = W1[i];
                for (int j = 0; j < totalIn; j++) acc += row[j] * inp[j];
                h1[i] = GeluTanh(acc);
            }

            // Layer 2
            int h2Len = B2.Length;
            var h2 = new double[h2Len];
            for (int i = 0; i < h2Len; i++)
            {
                double acc = B2[i];
                var row = W2[i];
                for (int j = 0; j < h1Len; j++) acc += row[j] * h1[j];
                h2[i] = GeluTanh(acc);
            }

            // Output linear
            double outVal = B3;
            for (int j = 0; j < h2Len; j++) outVal += W3[j] * h2[j];
            return outVal;
        }

        public double Score(RerankSample s, double blendOverride)
        {
            double blend = double.IsNaN(blendOverride) ? Blend : blendOverride;
            double rClamped = Math.Clamp(s.ReplyScore / 100.0, -6.0, 6.0);
            return AnchorBias + AnchorSlope * rClamped + blend * PredictResidual(s);
        }
    }

    internal sealed class CardAttnMlpReranker : IRerankModel
    {
        public double AnchorSlope { get; set; }
        public double AnchorBias { get; set; }
        public double Blend { get; set; } = 1.0;
        public int EmbDim { get; set; }
        public Dictionary<string, int> Vocab { get; set; }
        public double[][] CardEmb { get; set; }
        public double[] DenseMean { get; set; }
        public double[] DenseStd { get; set; }
        public double[][] HandAttrW { get; set; }   // [EmbDim][3]
        public double[] HandAttrB { get; set; }     // [EmbDim]
        public double[][] BoardAttrW { get; set; }  // [EmbDim][7]
        public double[] BoardAttrB { get; set; }    // [EmbDim]
        public double[] HandAttnW { get; set; }     // [EmbDim]
        public double HandAttnB { get; set; }
        public double[] OwnBoardAttnW { get; set; } // [EmbDim]
        public double OwnBoardAttnB { get; set; }
        public double[] EnemyBoardAttnW { get; set; } // [EmbDim]
        public double EnemyBoardAttnB { get; set; }
        public double[] LnGamma { get; set; }
        public double[] LnBeta { get; set; }
        public double LnEps { get; set; } = 1e-5;
        public double[][] W1 { get; set; }
        public double[] B1 { get; set; }
        public double[][] W2 { get; set; }
        public double[] B2 { get; set; }
        public double[] W3 { get; set; }
        public double B3 { get; set; }
        public double DefaultBlend => Blend;

        private int VocabId(string cardId) =>
            cardId != null && Vocab.TryGetValue(cardId, out int id) ? id : 0;

        private static double GeluTanh(double x)
        {
            const double c = 0.7978845608028654;
            return 0.5 * x * (1.0 + Math.Tanh(c * (x + 0.044715 * x * x * x)));
        }

        private void PoolAttnHand(CardAtom[] cards, double[] dst, int offset)
        {
            int d = EmbDim;
            if (cards == null || cards.Length == 0) return;
            var vecs = new double[cards.Length][];
            var logits = new double[cards.Length];
            var maxV = new double[d];
            Array.Fill(maxV, double.NegativeInfinity);
            double maxLogit = double.NegativeInfinity;
            for (int k = 0; k < cards.Length; k++)
            {
                var c = cards[k];
                var emb = CardEmb[VocabId(c.Id)];
                var v = new double[d];
                double sc = HandAttnB;
                for (int i = 0; i < d; i++)
                {
                    var rw = HandAttrW[i];
                    double val = emb[i] + HandAttrB[i] + rw[0] * c.Cost + rw[1] * c.CostDelta + rw[2] * c.Playable;
                    v[i] = val;
                    if (val > maxV[i]) maxV[i] = val;
                    sc += HandAttnW[i] * Math.Tanh(val);
                }
                vecs[k] = v;
                logits[k] = sc;
                if (sc > maxLogit) maxLogit = sc;
            }
            double wSum = 0;
            for (int k = 0; k < cards.Length; k++) { logits[k] = Math.Exp(logits[k] - maxLogit); wSum += logits[k]; }
            var attn = new double[d];
            for (int k = 0; k < cards.Length; k++)
            {
                double w = logits[k] / wSum;
                var v = vecs[k];
                for (int i = 0; i < d; i++) attn[i] += w * v[i];
            }
            for (int i = 0; i < d; i++) { dst[offset + i] = attn[i]; dst[offset + d + i] = maxV[i]; }
        }

        private void PoolAttnBoard(BoardAtom[] cards, double[] attnW, double attnB, double[] dst, int offset)
        {
            int d = EmbDim;
            if (cards == null || cards.Length == 0) return;
            var vecs = new double[cards.Length][];
            var logits = new double[cards.Length];
            var maxV = new double[d];
            Array.Fill(maxV, double.NegativeInfinity);
            double maxLogit = double.NegativeInfinity;
            for (int k = 0; k < cards.Length; k++)
            {
                var c = cards[k];
                var emb = CardEmb[VocabId(c.Id)];
                var v = new double[d];
                double sc = attnB;
                for (int i = 0; i < d; i++)
                {
                    var rw = BoardAttrW[i];
                    double val = emb[i] + BoardAttrB[i]
                        + rw[0] * c.Atk + rw[1] * c.Hp + rw[2] * c.Taunt
                        + rw[3] * c.Shield + rw[4] * c.Frozen + rw[5] * c.Deathrattle + rw[6] * c.IsLoc;
                    v[i] = val;
                    if (val > maxV[i]) maxV[i] = val;
                    sc += attnW[i] * Math.Tanh(val);
                }
                vecs[k] = v;
                logits[k] = sc;
                if (sc > maxLogit) maxLogit = sc;
            }
            double wSum = 0;
            for (int k = 0; k < cards.Length; k++) { logits[k] = Math.Exp(logits[k] - maxLogit); wSum += logits[k]; }
            var attn = new double[d];
            for (int k = 0; k < cards.Length; k++)
            {
                double w = logits[k] / wSum;
                var v = vecs[k];
                for (int i = 0; i < d; i++) attn[i] += w * v[i];
            }
            for (int i = 0; i < d; i++) { dst[offset + i] = attn[i]; dst[offset + d + i] = maxV[i]; }
        }

        private void PoolBag(CountAtom[] items, double[] dst, int offset)
        {
            int d = EmbDim;
            if (items == null || items.Length == 0) return;
            int total = 0;
            foreach (var item in items) total += item.Count;
            if (total == 0) return;
            var sum = new double[d];
            foreach (var item in items)
            {
                if (item.Count <= 0) continue;
                var emb = CardEmb[VocabId(item.Id)];
                for (int i = 0; i < d; i++) sum[i] += item.Count * emb[i];
            }
            double inv = 1.0 / total;
            double scale = 1.0 / Math.Sqrt(total);
            for (int i = 0; i < d; i++) { dst[offset + i] = sum[i] * inv; dst[offset + d + i] = sum[i] * scale; }
        }

        public double PredictResidual(RerankSample s)
        {
            int d = EmbDim;
            var summary = ResidualLgbmReranker.ExtractAtomSummary(s);
            int denseLen = 1 + s.Dense.Length + summary.Length;
            int totalIn = denseLen + 10 * d;
            var inp = new double[totalIn];
            double rClamped = Math.Clamp(s.ReplyScore / 100.0, -6.0, 6.0);
            inp[0] = (rClamped - DenseMean[0]) / DenseStd[0];
            for (int i = 0; i < s.Dense.Length; i++)
                inp[1 + i] = (Math.Clamp(s.Dense[i], -50.0, 50.0) - DenseMean[1 + i]) / DenseStd[1 + i];
            for (int i = 0; i < summary.Length; i++)
                inp[1 + s.Dense.Length + i] = (summary[i] - DenseMean[1 + s.Dense.Length + i]) / DenseStd[1 + s.Dense.Length + i];

            int off = denseLen;
            PoolAttnHand(s.Hand, inp, off); off += 2 * d;
            PoolAttnBoard(s.OwnBoard, OwnBoardAttnW, OwnBoardAttnB, inp, off); off += 2 * d;
            PoolAttnBoard(s.EnemyBoard, EnemyBoardAttnW, EnemyBoardAttnB, inp, off); off += 2 * d;
            PoolBag(s.OwnDeck, inp, off); off += 2 * d;
            PoolBag(s.OppPlayed, inp, off);

            double mu = 0;
            for (int i = 0; i < totalIn; i++) mu += inp[i];
            mu /= totalIn;
            double varSum = 0;
            for (int i = 0; i < totalIn; i++) { double diff = inp[i] - mu; varSum += diff * diff; }
            double invStd = 1.0 / Math.Sqrt(varSum / totalIn + LnEps);
            for (int i = 0; i < totalIn; i++)
                inp[i] = (inp[i] - mu) * invStd * LnGamma[i] + LnBeta[i];

            int h1Len = B1.Length;
            var h1 = new double[h1Len];
            for (int i = 0; i < h1Len; i++)
            {
                double acc = B1[i];
                var row = W1[i];
                for (int j = 0; j < totalIn; j++) acc += row[j] * inp[j];
                h1[i] = GeluTanh(acc);
            }

            // Residual skip block: h2 = h1 + GeluTanh(W2 * h1 + B2)
            int h2Len = B2.Length;
            var h2 = new double[h2Len];
            for (int i = 0; i < h2Len; i++)
            {
                double acc = B2[i];
                var row = W2[i];
                for (int j = 0; j < h1Len; j++) acc += row[j] * h1[j];
                h2[i] = h1[i] + GeluTanh(acc);
            }

            double outVal = B3;
            for (int j = 0; j < h2Len; j++) outVal += W3[j] * h2[j];
            return outVal;
        }

        public double Score(RerankSample s, double blendOverride)
        {
            double blend = double.IsNaN(blendOverride) ? Blend : blendOverride;
            double rClamped = Math.Clamp(s.ReplyScore / 100.0, -6.0, 6.0);
            return AnchorBias + AnchorSlope * rClamped + blend * PredictResidual(s);
        }
    }

    internal sealed class ComboReranker : IRerankModel
    {
        private readonly (double Weight, IRerankModel Model)[] _parts;
        public double DefaultBlend => 1.0;
        public ComboReranker((double Weight, IRerankModel Model)[] parts) => _parts = parts;
        public double Score(RerankSample s, double blendOverride)
        {
            double acc = 0;
            foreach (var (w, m) in _parts) acc += w * m.Score(s, blendOverride);
            return acc;
        }
    }

    private static IRerankModel LoadRerankModel(string spec)
    {
        if (spec.StartsWith("combo:", StringComparison.Ordinal))
        {
            var items = spec[6..].Split('|', StringSplitOptions.RemoveEmptyEntries);
            var parts = items.Select(item =>
            {
                int star = item.IndexOf('*');
                if (star <= 0) throw new ArgumentException($"Invalid combo part '{item}', expected 'weight*modelSpec'");
                double w = double.Parse(item[..star], CultureInfo.InvariantCulture);
                return (w, LoadRerankModel(item[(star + 1)..]));
            }).ToArray();
            return new ComboReranker(parts);
        }
        if (spec.StartsWith("lgbm:", StringComparison.Ordinal))
            return JsonSerializer.Deserialize<ResidualLgbmReranker>(File.ReadAllText(spec[5..]));
        if (spec.StartsWith("mlp:", StringComparison.Ordinal))
            return JsonSerializer.Deserialize<CardEmbedMlpReranker>(File.ReadAllText(spec[4..]));
        if (spec.StartsWith("attn:", StringComparison.Ordinal))
            return JsonSerializer.Deserialize<CardAttnMlpReranker>(File.ReadAllText(spec[5..]));
        throw new ArgumentException($"Unknown rerank model spec: {spec}");
    }

    private static string[] RerankDenseFeatureNames(string[] poolDeckIds) =>
        LearnedValue.FeatureNames
            .Concat(["first", "ownArmor", "enemyArmor", "ownHp", "enemyHp", "floatMana",
                "questProgress", "ownQuestActive", "enemyQuestActive", "oppSecrets", "otherHand"])
            .Concat(AllElevenClasses.Select(c => "oppClass:" + c))
            .Concat(poolDeckIds.Select(id => "post:" + id))
            .ToArray();

    private static string[] RerankOwnDeckFeatureNames(ImportedDeck primary)
    {
        var cards = LabCards(primary);
        return cards.Select(id => "hand:" + id)
            .Concat(cards.Select(id => "deck:" + id))
            .Concat(cards.Select(id => "board:" + id))
            .ToArray();
    }

    private static RerankSample ExtractRerankSample(FairBotState state, double replyScore, double bestReplyScore,
        int safeCount, int rank, IEnumerable<string> played, ImportedDeck primary, string[] poolDeckIds, BrainOptions brain)
    {
        var f = state.Facts;
        var own = f.Own;
        var enemy = f.Opponent;
        var ownCards = LabCards(primary);
        var lv = LearnedValue.Features(own, enemy, f.Turn, own.Hand);

        var handCounts = new double[ownCards.Length];
        int otherHand = 0;
        var handAtoms = new List<CardAtom>(own.Hand.Count);
        foreach (var c in own.Hand)
        {
            if (c.Unknown || string.IsNullOrEmpty(c.CardId)) continue;
            int idx = Array.BinarySearch(ownCards, c.CardId, StringComparer.Ordinal);
            if (idx >= 0) handCounts[idx]++; else otherHand++;
            handAtoms.Add(BuildHandAtom(c, own.Mana));
        }

        var deckCounts = new double[ownCards.Length];
        var deckAtoms = new List<CountAtom>(f.OwnDeckKnowledge.Count);
        foreach (var kv in f.OwnDeckKnowledge.OrderBy(p => p.Key, StringComparer.Ordinal))
        {
            if (kv.Value <= 0) continue;
            deckAtoms.Add(new CountAtom(kv.Key, kv.Value));
            int idx = Array.BinarySearch(ownCards, kv.Key, StringComparer.Ordinal);
            if (idx >= 0) deckCounts[idx] += kv.Value;
        }

        var boardCounts = new double[ownCards.Length];
        foreach (var c in own.Board.Concat(own.Locations).Concat(own.Auras).Concat(own.Quests))
        {
            if (c.Unknown || string.IsNullOrEmpty(c.CardId)) continue;
            int idx = Array.BinarySearch(ownCards, c.CardId, StringComparer.Ordinal);
            if (idx >= 0) boardCounts[idx]++;
        }

        var ownBoardAtoms = BuildBoardAtoms(own);
        var enemyBoardAtoms = BuildBoardAtoms(enemy);

        var playedList = (played ?? Enumerable.Empty<string>()).ToArray();
        var oppPlayedAtoms = playedList.GroupBy(id => id, StringComparer.Ordinal)
            .OrderBy(g => g.Key, StringComparer.Ordinal)
            .Select(g => new CountAtom(g.Key, g.Count())).ToArray();

        // Bayesian posterior over the installed pool decks
        var postMap = DeckInference.Posterior(enemy.Class, playedList, brain?.ExcludedDecks)
            .ToDictionary(p => p.Key, p => p.Value, StringComparer.Ordinal);
        var postVec = new double[poolDeckIds.Length];
        for (int i = 0; i < poolDeckIds.Length; i++)
            postMap.TryGetValue(poolDeckIds[i], out postVec[i]);

        var ownQuest = own.Quests.FirstOrDefault();
        double questProg = ownQuest == null ? -1.0 : DeckPlanEvaluator.Tag(ownQuest, GameTag.QUEST_PROGRESS) / 10.0;

        var dense = new List<double>(lv.Length + 11 + AllElevenClasses.Length + poolDeckIds.Length);
        dense.AddRange(lv);
        dense.AddRange([
            own.PlayerId == 1 ? 1.0 : 0.0,
            own.Hero.Armor / 10.0,
            enemy.Hero.Armor / 10.0,
            own.Hero.Health / 10.0,
            enemy.Hero.Health / 10.0,
            own.Mana / 10.0,
            questProg,
            own.Quests.Count > 0 ? 1.0 : 0.0,
            enemy.Quests.Count > 0 ? 1.0 : 0.0,
            f.OpponentSecretCount,
            otherHand
        ]);
        foreach (var cls in AllElevenClasses) dense.Add(enemy.Class == cls ? 1.0 : 0.0);
        dense.AddRange(postVec);

        var flat = new double[ownCards.Length * 3];
        Array.Copy(handCounts, 0, flat, 0, ownCards.Length);
        Array.Copy(deckCounts, 0, flat, ownCards.Length, ownCards.Length);
        Array.Copy(boardCounts, 0, flat, ownCards.Length * 2, ownCards.Length);

        return new RerankSample(
            f.Turn, safeCount, rank, replyScore, bestReplyScore,
            dense.ToArray(), flat,
            handAtoms.ToArray(), ownBoardAtoms, enemyBoardAtoms,
            deckAtoms.ToArray(), oppPlayedAtoms);
    }

    private static int BoundedScriptData1(FairCard c) =>
        Math.Clamp(c.ScriptData1, 0, 100);

    private static (double Log, double HasValue) HandScriptDataFeatures(FairCard c)
    {
        int s1 = BoundedScriptData1(c);
        return (Math.Log(1.0 + s1) / 4.0, s1 > 0 ? 1.0 : 0.0);
    }

    private static CardAtom BuildHandAtom(FairCard c, int mana) => BuildHandAtom(c, mana, CanonicalPrinted(c));

    private static CardAtom BuildHandAtom(FairCard c, int mana, AutoPrintedCard def)
    {
        int printed = def?.Cost ?? c.Cost;
        var (s1Log, hasS1) = HandScriptDataFeatures(c);
        var (statBoost, kwScore, hasAttached, statsTotal) = HandDynamicFeatures(c, def);
        return new CardAtom(c.CardId, Math.Min(15, c.Cost) / 10.0,
            Math.Clamp((long)printed - c.Cost, -5, 10) / 5.0, c.Cost <= mana ? 1.0 : 0.0,
            s1Log, hasS1, statBoost, kwScore, hasAttached, statsTotal);
    }

    private static (double StatBoost, double KeywordScore, double HasAttached, double StatsTotal)
        HandDynamicFeatures(FairCard c, Card def) => HandDynamicFeatures(c, PrintedFor(def));

    private static (double StatBoost, double KeywordScore, double HasAttached, double StatsTotal)
        HandDynamicFeatures(FairCard c, AutoPrintedCard def)
    {
        int pAtk = def?.Attack ?? 0;
        int pHp = def?.Health ?? 0;
        int pDur = def?.Durability ?? 0;
        bool hasStats = c.Type == CardType.MINION || c.Type == CardType.WEAPON;
        double statBoost = hasStats
            ? Math.Clamp((((long)c.Attack - pAtk) + ((long)c.Health - pHp) + ((long)c.Durability - pDur)) / 10.0, -1.0, 3.0)
            : 0.0;
        double kwScore = Math.Clamp(
            (c.Taunt ? 0.25 : 0.0) +
            (c.DivineShield ? 0.30 : 0.0) +
            (DeckPlanEvaluator.Tag(c, GameTag.RUSH) != 0 ? 0.30 : 0.0) +
            (DeckPlanEvaluator.Tag(c, GameTag.CHARGE) != 0 ? 0.45 : 0.0) +
            (DeckPlanEvaluator.Tag(c, GameTag.LIFESTEAL) != 0 ? 0.30 : 0.0) +
            (DeckPlanEvaluator.Tag(c, GameTag.REBORN) != 0 ? 0.30 : 0.0) +
            (c.AttackLimit >= 2 ? 0.35 : 0.0) +
            (DeckPlanEvaluator.Tag(c, GameTag.POISONOUS) != 0 ? 0.25 : 0.0) +
            ((c.Stealth || DeckPlanEvaluator.Tag(c, GameTag.CANT_BE_TARGETED_BY_SPELLS) != 0) ? 0.20 : 0.0),
            0.0, 2.0);
        double hasAttached = (c.HasAttachedEffects || c.HasStoredSpell ||
            c.ScriptData2 > 0) ? 1.0 : 0.0;
        double statsTotal = hasStats
            ? Math.Clamp(((long)c.Attack + Math.Max(c.Health, c.Durability)) / 15.0, 0.0, 3.0)
            : 0.0;
        return (statBoost, kwScore, hasAttached, statsTotal);
    }

    private static (double Lifesteal, double Poisonous, double Reborn, double Windfury,
        double ElusiveStealth, double DeathVal, double EffectThreat) MinionExtraFeatures(FairCard c)
    {
        double lifesteal = DeckPlanEvaluator.Tag(c, GameTag.LIFESTEAL) != 0 ? 1.0 : 0.0;
        double poisonous = DeckPlanEvaluator.Tag(c, GameTag.POISONOUS) != 0 ? 1.0 : 0.0;
        double reborn = DeckPlanEvaluator.Tag(c, GameTag.REBORN) != 0
            && DeckPlanEvaluator.Tag(c, GameTag.HAS_BEEN_REBORN) == 0 ? 1.0 : 0.0;
        double windfury = c.AttackLimit >= 2 ? 1.0 : 0.0;
        double elusiveStealth = c.Stealth || DeckPlanEvaluator.Tag(c, GameTag.CANT_BE_TARGETED_BY_SPELLS) != 0 ? 1.0 : 0.0;
        double deathVal = Math.Clamp((c.DeathValue.Attack + c.DeathValue.Health + c.RebornValue.Attack
            + c.RebornValue.Health) / 20.0 + c.DeathValue.Cards * 0.25, 0.0, 3.0);
        int s1 = BoundedScriptData1(c);
        int sp = Math.Clamp(c.SpellPower, 0, 4);
        int trig = c.Triggers?.Length ?? 0;
        double effectThreat = Math.Clamp(trig * 0.4 + sp * 0.35 + (CanonicalPrinted(c)?.OnBoardEffect == true ? 0.5 : 0.0)
            + Math.Log(1.0 + s1) * 0.2, 0.0, 2.0);
        return (lifesteal, poisonous, reborn, windfury, elusiveStealth, deathVal, effectThreat);
    }

    private static double LocationEffectThreat(FairCard loc) =>
        Math.Clamp(0.4 + Math.Log(1.0 + BoundedScriptData1(loc)) * 0.25, 0.0, 2.0);

    private static (double Damaged, double MaxHp, double CanAttack, double Dormant, double Silenced, double Immune)
        MinionCombatFeatures(FairCard c)
    {
        // FairCard exposes current health and accumulated damage, which sum to effective max health.
        long maxHp = (long)c.Health + c.Damage;
        int dormant = c.Dormant;
        bool silenced = DeckPlanEvaluator.Tag(c, GameTag.SILENCED) != 0;
        return (maxHp > c.Health && c.Health > 0 ? 1.0 : 0.0,
            Math.Min(30, Math.Max(maxHp, c.Health)) / 10.0,
            !c.Exhausted && !c.Frozen && c.Attack > 0 && dormant == 0 ? 1.0 : 0.0,
            Math.Min(5, dormant) / 5.0, silenced ? 1.0 : 0.0, c.Immune ? 1.0 : 0.0);
    }

    private static BoardAtom[] BuildBoardAtoms(FairPlayer p)
    {
        var list = new List<BoardAtom>(p.Board.Count + p.Locations.Count);
        foreach (var c in p.Board)
        {
            if (c.Unknown || string.IsNullOrEmpty(c.CardId)) continue;
            list.Add(BuildBoardAtom(c, false));
        }
        foreach (var loc in p.Locations)
        {
            if (loc.Unknown || string.IsNullOrEmpty(loc.CardId)) continue;
            list.Add(BuildBoardAtom(loc, true));
        }
        return list.ToArray();
    }

    private static BoardAtom BuildBoardAtom(FairCard card, bool location)
    {
        if (location)
            return new BoardAtom(card.CardId, 0.0, card.Durability / 5.0, 0.0, 0.0, 0.0, 0.0, 1.0,
                EffectThreat: LocationEffectThreat(card), MaxHp: card.Durability / 5.0);
        var (lifesteal, poisonous, reborn, windfury, elusiveStealth, deathVal, effectThreat) = MinionExtraFeatures(card);
        var (damaged, maxHp, canAttack, dormant, silenced, immune) = MinionCombatFeatures(card);
        return new BoardAtom(card.CardId, Math.Min(30, card.Attack) / 10.0, Math.Min(30, card.Health) / 10.0,
            card.Taunt ? 1.0 : 0.0, card.DivineShield ? 1.0 : 0.0, card.Frozen ? 1.0 : 0.0,
            DeckPlanEvaluator.Deathrattle(card) ? 1.0 : 0.0, 0.0,
            lifesteal, poisonous, reborn, windfury, elusiveStealth, deathVal, effectThreat,
            damaged, maxHp, canAttack, dormant, silenced, immune);
    }

    private static void FillBoardAtomAttributes(in BoardAtom m, Span<float> attrs)
    {
        attrs[0] = (float)m.Atk;
        attrs[1] = (float)m.Hp;
        attrs[2] = (float)m.Taunt;
        attrs[3] = (float)m.Shield;
        attrs[4] = (float)m.Frozen;
        attrs[5] = (float)m.Deathrattle;
        attrs[6] = (float)m.IsLoc;
        if (attrs.Length >= 14)
        {
            attrs[7] = (float)m.Lifesteal;
            attrs[8] = (float)m.Poisonous;
            attrs[9] = (float)m.Reborn;
            attrs[10] = (float)m.Windfury;
            attrs[11] = (float)m.ElusiveStealth;
            attrs[12] = (float)m.DeathVal;
            attrs[13] = (float)m.EffectThreat;
        }
        if (attrs.Length == 20)
        {
            attrs[14] = (float)m.Damaged;
            attrs[15] = (float)m.MaxHp;
            attrs[16] = (float)m.CanAttack;
            attrs[17] = (float)m.Dormant;
            attrs[18] = (float)m.Silenced;
            attrs[19] = (float)m.Immune;
        }
    }

    private static PlayerTask GoldenMulliganTask(Game game, int actor, ImportedDeck deck, GoldenPilot pilot, List<PlayerTask> legal)
    {
        var ctrl = Seat(game, actor);
        var offered = ctrl.Choice.Choices.Select(id =>
            new MulliganCard(id, game.IdEntityDic[id].Card.Id, game.IdEntityDic[id].Card.Cost)).ToArray();
        var keeps = pilot.Mulligan(new MulliganView(offered, game.FirstPlayer != ctrl,
            deck.Main.Select(c => c.Id), ctrl.Opponent.BaseClass));
        var sorted = keeps.Order().ToArray();
        return legal.OfType<ChooseTask>().Single(t => t.Choices.SequenceEqual(sorted));
    }

    private static GoldenPilot BuildCleanGolden(ImportedDeck deck, BrainOptions brain, Budget budgetOverride = null)
    {
        var entry = LabNpcEntry(deck);
        var baseBudget = budgetOverride ?? NpcCatalog.All[0].Budget;
        var profile = NpcCatalog.All[0].WithBudget(baseBudget.WithBrain(brain));
        return new GoldenPilot(profile, AutoDeckPlan.Derive(entry));
    }

    private static RerankGame RerankPlayMatch(
        ImportedDeck primary, ImportedDeck opponent, int seat, int seed, ExperimentMeta meta,
        string policyName, IRerankModel reranker, double blendOverride, double epsilon, bool logSamples,
        string[] poolDeckIds, BrainOptions brain,
        Func<FairPlayer, FairPlayer, int, IReadOnlyDictionary<string, int>, IReadOnlyList<FairCard>, IReadOnlyList<string>, double, bool, double> searchHook = null)
    {
        var game = CreateGame(primary, opponent, seat, seed, meta);
        var goldenOurs = BuildCleanGolden(primary, brain);
        var goldenOpp = BuildCleanGolden(opponent, brain);
        int ourIndex = 0, oppIndex = 0;
        var rng = new Random(Salt(seed, seat, 131));
        var samples = new List<RerankSample>();
        int decisions = 0, explored = 0, reranked = 0, changedTop1 = 0;

        for (int step = 0; game.State != State.COMPLETE; step++)
        {
            var legal = Legal(game, step);
            int actor = legal[0].Controller.PlayerId;
            bool ours = actor == seat;
            PlayerTask task;
            if (game.Step == Step.BEGIN_MULLIGAN)
            {
                task = ours
                    ? GoldenMulliganTask(game, actor, primary, goldenOurs, legal)
                    : GoldenMulliganTask(game, actor, opponent, goldenOpp, legal);
            }
            else if (legal.Count == 1)
            {
                task = legal[0];
            }
            else if (ours)
            {
                int turn = game.Turn, index = ourIndex;
                TurnPlannerJob.FinalistSelector = (root, candidates, played) =>
                {
                    var ranked = TurnLine.Rank(candidates).ToList();
                    if (ranked.Count == 0) return null;
                    var goldenBest = ranked[0];
                    // Never override lethal wins or survival-vetoed lines.
                    if (goldenBest.Value >= 999000 || goldenBest.Survival.HasValue) return goldenBest;
                    var safe = ranked.Where(n => !n.Survival.HasValue && Math.Abs(n.Value) < 999000 && n.State != null).ToList();
                    if (safe.Count == 0) return goldenBest;

                    decisions++;
                    double bestReply = safe[0].Value;
                    int chosenIdx = 0;
                    RerankSample[] built = null;

                    if (reranker != null && safe.Count > 1)
                    {
                        reranked++;
                        built = new RerankSample[safe.Count];
                        double bestScore = double.NegativeInfinity;
                        for (int i = 0; i < safe.Count; i++)
                        {
                            built[i] = ExtractRerankSample(safe[i].State, safe[i].Value, bestReply, safe.Count, i, played, primary, poolDeckIds, brain);
                            double sc = reranker.Score(built[i], blendOverride);
                            if (sc > bestScore) { bestScore = sc; chosenIdx = i; }
                        }
                        if (chosenIdx != 0) changedTop1++;
                    }

                    if (epsilon > 0 && safe.Count > 1 && rng.NextDouble() < epsilon)
                    {
                        int other = rng.Next(safe.Count - 1);
                        chosenIdx = other >= chosenIdx ? other + 1 : other;
                        explored++;
                    }

                    if (logSamples)
                    {
                        var sample = built != null
                            ? built[chosenIdx]
                            : ExtractRerankSample(safe[chosenIdx].State, safe[chosenIdx].Value, bestReply, safe.Count, chosenIdx, played, primary, poolDeckIds, brain);
                        samples.Add(sample);
                    }
                    return safe[chosenIdx];
                };
                try
                {
                    // publicInputs = null -> GoldenPilot uses its native FairViewFactory inputs (HistoryFacts.Query.Plays + Discover).
                    DeckPlanEvaluator.NeuralSearchOverride = searchHook;
                    task = BotDriver.Decide(game, actor, LabDeckStyles.StyleFor(LabArchetype(primary)),
                        view => goldenOurs.DecidePilot(view, new GoldenContext(turn, index, unchecked(991 * turn + index * 37 + seed), goldenOurs.Profile)),
                        ref ourIndex, goldenOurs.Options, legal).Task;
                }
                finally { DeckPlanEvaluator.NeuralSearchOverride = null; TurnPlannerJob.FinalistSelector = null; }
            }
            else
            {
                int turn = game.Turn, index = oppIndex;
                task = BotDriver.Decide(game, actor, LabDeckStyles.StyleFor(LabArchetype(opponent)),
                    view => goldenOpp.DecidePilot(view, new GoldenContext(turn, index, unchecked(997 * turn + index * 31 + seed), goldenOpp.Profile)),
                    ref oppIndex, goldenOpp.Options, legal).Task;
            }
            Apply(game, task);
        }

        return new RerankGame(seed, opponent.Label, seat, policyName, Winner(game), game.Turn,
            decisions, explored, reranked, changedTop1, logSamples ? samples.ToArray() : []);
    }

    // rerank-play <first-seed> <seeds> <policy: golden | lgbm:PATH | mlp:PATH> <eps> <out.jsonl> [blend=X] [log=0|1] [floor=X] [primary=I]
    public static int RerankPlay(string[] args)
    {
        if (args.Length < 5 || !int.TryParse(args[0], out int first) || !int.TryParse(args[1], out int count)
            || !double.TryParse(args[3], CultureInfo.InvariantCulture, out double epsilon))
        {
            Console.Error.WriteLine("Usage: Experiment rerank-play <first-seed> <seeds> <policy: golden|lgbm:PATH|mlp:PATH> <eps> <out.jsonl> [blend=X] [log=0|1] [floor=X] [primary=I]");
            return 2;
        }
        var meta = ExperimentMeta.Load("black-empire");
        var options = args.Skip(5).Select(a => a.Split('=', 2)).ToDictionary(p => p[0], p => p[1]);
        string decksFile = options.GetValueOrDefault("decks", "standard-decks.json");
        var decks = LabReadDecks("all", meta, decksFile);
        InstallPool(decks);
        var poolDeckIds = decks.Select(d => "lab:" + d.Label).OrderBy(id => id, StringComparer.Ordinal).ToArray();

        double floor = options.TryGetValue("floor", out var floorText)
            ? double.Parse(floorText, CultureInfo.InvariantCulture) : 0.02;
        var brain = new BrainOptions(replyPrior: ReplyPrior.Inferred, inferenceFloor: floor,
            excludedDecks: LocalDecks.PlayerCoreStarterDecks.Select(d => d.Id));

        int primaryIdx = options.TryGetValue("primary", out var pText) ? int.Parse(pText) : 0;
        var primaryDeck = decks[primaryIdx];
        var opponentPool = decks.Where(d => d != primaryDeck).ToArray();

        string policySpec = args[2];
        IRerankModel reranker = policySpec == "golden" ? null : LoadRerankModel(policySpec);
        string policyName = policySpec == "golden" ? "golden" : policySpec.Split(':', 2)[0] + ":" + Path.GetFileNameWithoutExtension(policySpec.Split(':', 2)[1]);
        double blendOverride = options.TryGetValue("blend", out var bText)
            ? double.Parse(bText, CultureInfo.InvariantCulture) : double.NaN;
        bool logSamples = options.GetValueOrDefault("log", "0") == "1";

        Func<FairPlayer, FairPlayer, int, IReadOnlyDictionary<string, int>, IReadOnlyList<FairCard>, IReadOnlyList<string>, double, bool, double> searchHook = null;
        if (options.TryGetValue("search", out var searchSpec) && !string.IsNullOrWhiteSpace(searchSpec))
        {
            double hMix = options.TryGetValue("hmix", out var hmTxt) ? double.Parse(hmTxt, CultureInfo.InvariantCulture) : 1.0;
            double nnScale = options.TryGetValue("nscale", out var nsTxt) ? double.Parse(nsTxt, CultureInfo.InvariantCulture) : 35.0;
            bool applyOnReply = options.GetValueOrDefault("sreply", "1") != "0";
            searchHook = SearchValueEnsemble.Load(searchSpec).CreateHook(hMix, nnScale, applyOnReply);
        }

        if (options.TryGetValue("schema", out var schemaPath))
        {
            var schema = new
            {
                Primary = primaryDeck.Label,
                PoolDeckIds = poolDeckIds,
                DenseNames = RerankDenseFeatureNames(poolDeckIds),
                OwnDeckNames = RerankOwnDeckFeatureNames(primaryDeck)
            };
            File.WriteAllText(schemaPath, JsonSerializer.Serialize(schema, new JsonSerializerOptions { WriteIndented = true }));
        }

        var timer = Stopwatch.StartNew();
        using var output = new StreamWriter(args[4], append: false) { AutoFlush = false };
        for (int seed = first; seed < first + count; seed++)
        {
            var opponent = opponentPool[seed % opponentPool.Length];
            foreach (int seat in new[] { 1, 2 })
            {
                RerankGame result;
                try
                {
                    result = RerankPlayMatch(primaryDeck, opponent, seat, seed, meta,
                        policyName, reranker, blendOverride, epsilon, logSamples, poolDeckIds, brain, searchHook);
                }
                catch (Exception error) when (error is not OutOfMemoryException)
                {
                    Console.Error.WriteLine($"seed {seed} seat {seat}: {error.GetType().Name}: {error.Message}");
                    result = new RerankGame(seed, opponent.Label, seat, policyName, -1, 0, 0, 0, 0, 0, []);
                }
                output.WriteLine(JsonSerializer.Serialize(result));
            }
            output.Flush();
        }
        Console.WriteLine(JsonSerializer.Serialize(new
        {
            Games = count * 2,
            timer.Elapsed.TotalSeconds,
            InferenceQueries = DeckInference.Queries,
            InferenceReads = DeckInference.Reads,
            DeckInference.LastRead
        }));
        return 0;
    }

    // rerank-verify <lgbm:PATH|mlp:PATH> <samples.jsonl> <ref-preds.json>
    public static int RerankVerify(string[] args)
    {
        if (args.Length < 3)
        {
            Console.Error.WriteLine("Usage: Experiment rerank-verify <lgbm:PATH|mlp:PATH> <samples.jsonl> <ref-preds.json>");
            return 2;
        }
        var model = LoadRerankModel(args[0]);
        var refs = JsonSerializer.Deserialize<double[]>(File.ReadAllText(args[2]));
        var samples = File.ReadLines(args[1]).Select(l => JsonSerializer.Deserialize<RerankSample>(l)).ToArray();
        if (samples.Length != refs.Length)
            throw new InvalidDataException($"Length mismatch: samples={samples.Length}, refs={refs.Length}");
        double maxErr = 0;
        for (int i = 0; i < samples.Length; i++)
        {
            double pred = model.Score(samples[i], 1.0);
            double err = Math.Abs(pred - refs[i]);
            if (err > maxErr) maxErr = err;
        }
        Console.WriteLine(JsonSerializer.Serialize(new { Count = samples.Length, MaxAbsError = maxErr }));
        return maxErr < 1e-4 ? 0 : 1;
    }
}
