using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Numerics;
using System.Runtime.CompilerServices;
using System.Text.Json;

internal static partial class TurnValueExperiment
{
    internal sealed class TransformerBlockWeights
    {
        public float[] Ln1Gamma { get; set; }
        public float[] Ln1Beta { get; set; }
        public float[] QkvW { get; set; }   // [3 * DModel * DModel]
        public float[] QkvB { get; set; }   // [3 * DModel]
        public float[] OutW { get; set; }   // [DModel * DModel]
        public float[] OutB { get; set; }   // [DModel]
        public float[] Ln2Gamma { get; set; }
        public float[] Ln2Beta { get; set; }
        public float[] Ffn1W { get; set; }  // [FfnDim * DModel]
        public float[] Ffn1B { get; set; }  // [FfnDim]
        public float[] Ffn2W { get; set; }  // [DModel * FfnDim]
        public float[] Ffn2B { get; set; }  // [DModel]
    }

    internal sealed class MetaTransformerNet
    {
        public double AnchorSlope { get; set; }
        public double AnchorBias { get; set; }
        public double Blend { get; set; } = 0.6;
        public int EmbDim { get; set; } = 32;
        public int DModel { get; set; } = 64;
        public int NHeads { get; set; } = 4;
        public int FfnDim { get; set; } = 128;
        public float LnEps { get; set; } = 1e-5f;
        public Dictionary<string, int> Vocab { get; set; }
        public float[] CardEmb { get; set; }     // [V * EmbDim]
        public float[] DenseMean { get; set; }   // [67, 71, 79, 83, or 91]
        public float[] DenseStd { get; set; }    // [DenseMean.Length]
        public float[] ClsProjW { get; set; }    // [DModel * (DenseMean.Length + 2*EmbDim)]
        public float[] ClsProjB { get; set; }    // [DModel]
        public float[] HandAttrW { get; set; }   // [EmbDim * (3, 5, or 9)]
        public float[] HandAttrB { get; set; }   // [EmbDim]
        public float[] BoardAttrW { get; set; }  // [EmbDim * (7 or 14)]
        public float[] BoardAttrB { get; set; }  // [EmbDim]
        public float[] EffectAttrW { get; set; } // [EmbDim * 7], optional
        public float[] EffectAttrB { get; set; } // [EmbDim], optional
        public float[] TokProjW { get; set; }    // [DModel * EmbDim]
        public float[] TokProjB { get; set; }    // [DModel]
        public float[] ZoneEmb { get; set; }     // [(4 or 6) * DModel]
        public TransformerBlockWeights[] Blocks { get; set; }
        public float[] LnOutGamma { get; set; }  // [DModel]
        public float[] LnOutBeta { get; set; }   // [DModel]
        public float[] HeadW { get; set; }       // [DModel]
        public float HeadB { get; set; }

        [MethodImpl(MethodImplOptions.AggressiveInlining)]
        private int VocabId(string cardId) =>
            cardId != null && Vocab.TryGetValue(cardId, out int id) ? id : 0;

        private void ProjectCardAttributes(string cardId, ReadOnlySpan<float> attrs,
            ReadOnlySpan<float> weights, ReadOnlySpan<float> bias, Span<float> dst)
        {
            int eOff = VocabId(cardId) * dst.Length;
            for (int i = 0; i < dst.Length; i++)
            {
                int wOff = i * attrs.Length;
                float val = CardEmb[eOff + i] + bias[i];
                for (int a = 0; a < attrs.Length; a++) val += weights[wOff + a] * attrs[a];
                dst[i] = val;
            }
        }

        [MethodImpl(MethodImplOptions.AggressiveInlining)]
        internal static float DotSimd(ReadOnlySpan<float> a, ReadOnlySpan<float> b)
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

        [MethodImpl(MethodImplOptions.AggressiveInlining)]
        internal static void LayerNorm(ReadOnlySpan<float> src, Span<float> dst, ReadOnlySpan<float> gamma, ReadOnlySpan<float> beta, float eps)
        {
            int n = src.Length;
            float sum = 0f;
            for (int i = 0; i < n; i++) sum += src[i];
            float mean = sum / n;
            float varSum = 0f;
            for (int i = 0; i < n; i++)
            {
                float d = src[i] - mean;
                varSum += d * d;
            }
            float invStd = 1f / MathF.Sqrt(varSum / n + eps);
            for (int i = 0; i < n; i++)
                dst[i] = (src[i] - mean) * invStd * gamma[i] + beta[i];
        }

        [MethodImpl(MethodImplOptions.AggressiveInlining)]
        internal static void Linear(ReadOnlySpan<float> x, ReadOnlySpan<float> w, ReadOnlySpan<float> b, Span<float> y, int inDim, int outDim)
        {
            for (int r = 0; r < outDim; r++)
                y[r] = b[r] + DotSimd(w.Slice(r * inDim, inDim), x);
        }

        private void PoolCountAtomsMean(CountAtom[] items, Span<float> dst, int d)
        {
            dst.Clear();
            if (items == null || items.Length == 0) return;
            int total = 0;
            ReadOnlySpan<float> embAll = CardEmb;
            for (int k = 0; k < items.Length; k++)
            {
                int cnt = items[k].Count;
                if (cnt <= 0) continue;
                total += cnt;
                int eOff = VocabId(items[k].Id) * d;
                float w = cnt;
                for (int i = 0; i < d; i++) dst[i] += w * embAll[eOff + i];
            }
            if (total == 0) return;
            float inv = 1.0f / total;
            for (int i = 0; i < d; i++) dst[i] *= inv;
        }

        public float PredictResidual(MetaSample s)
        {
            int eDim = EmbDim;
            int dm = DModel;

            var hand = s.Hand ?? [];
            var ownB = s.OwnBoard ?? [];
            var oppB = s.EnemyBoard ?? [];
            bool useEffects = EffectAttrW != null && EffectAttrW.Length > 0;
            var ownEf = useEffects ? (s.OwnEffects ?? Array.Empty<EffectAtom>()) : Array.Empty<EffectAtom>();
            var oppEf = useEffects ? (s.EnemyEffects ?? Array.Empty<EffectAtom>()) : Array.Empty<EffectAtom>();
            int nTok = 1 + hand.Length + ownB.Length + oppB.Length + ownEf.Length + oppEf.Length;

            int xSize = nTok * dm;
            float[] xArr = xSize <= 4096 ? null : new float[xSize];
            Span<float> x = xArr != null ? xArr : stackalloc float[xSize];
            x.Clear();

            // 1) [CLS] token: norm_dense, ownDeck_mean and oppPlayed_mean
            int denseDim = DenseMean.Length;
            int clsInLen = denseDim + 2 * eDim;
            Span<float> clsIn = clsInLen <= 256 ? stackalloc float[clsInLen] : new float[clsInLen];
            for (int i = 0; i < 64; i++)
            {
                float c = Math.Clamp((float)s.Dense64[i], -50f, 50f);
                clsIn[i] = (c - DenseMean[i]) / DenseStd[i];
            }
            float rScore = Math.Clamp((float)(s.ReplyScore / 100.0), -6f, 6f);
            float rDiff = Math.Clamp((float)((s.ReplyScore - s.BestReplyScore) / 100.0), -6f, 6f);
            float sCnt = Math.Clamp(s.SafeCount / 10.0f, -50f, 50f);
            clsIn[64] = (rScore - DenseMean[64]) / DenseStd[64];
            clsIn[65] = (rDiff - DenseMean[65]) / DenseStd[65];
            clsIn[66] = (sCnt - DenseMean[66]) / DenseStd[66];
            if (denseDim >= 79)
            {
                var t12 = s.Temporal12;
                if (denseDim >= 83 && t12 != null && t12.Length < 12) t12 = null;
                for (int i = 67; i < 79; i++)
                {
                    int ti = i - 67;
                    float tv = (t12 != null && ti < t12.Length) ? Math.Clamp((float)t12[ti], -10f, 10f) : 0f;
                    clsIn[i] = (tv - DenseMean[i]) / DenseStd[i];
                }
            }
            if (denseDim == 71 || denseDim == 83)
            {
                int auraOffset = denseDim - 4;
                for (int i = 0; i < 4; i++)
                {
                    float av = s.Aura4 != null && i < s.Aura4.Length
                        ? Math.Clamp((float)s.Aura4[i], -50f, 50f) : 0f;
                    int ai = auraOffset + i;
                    clsIn[ai] = (av - DenseMean[ai]) / DenseStd[ai];
                }
            }

            if (denseDim == 91)
            {
                Span<float> gr12 = stackalloc float[12];
                MetaSearchNet.FillGlobalRules12(s, gr12);
                for (int i = 0; i < gr12.Length; i++)
                    clsIn[79 + i] = (gr12[i] - DenseMean[79 + i]) / DenseStd[79 + i];
            }

            PoolCountAtomsMean(s.OwnDeck, clsIn.Slice(denseDim, eDim), eDim);
            PoolCountAtomsMean(s.OppPlayed, clsIn.Slice(denseDim + eDim, eDim), eDim);

            ReadOnlySpan<float> zoneSpan = ZoneEmb;
            Linear(clsIn, ClsProjW, ClsProjB, x.Slice(0, dm), clsInLen, dm);
            for (int i = 0; i < dm; i++) x[i] += zoneSpan[i];

            // 2) Card and effect tokens (Hand: 1, OwnBoard: 2, EnemyBoard: 3, OwnEffects: 4, EnemyEffects: 5)
            int tIdx = 1;
            Span<float> eVec = eDim <= 64 ? stackalloc float[eDim] : new float[eDim];
            int hAttrDim = HandAttrW.Length / eDim;
            int bAttrDim = BoardAttrW.Length / eDim;
            Span<float> handAttrs = stackalloc float[hAttrDim];
            handAttrs.Clear();
            Span<float> boardAttrs = stackalloc float[bAttrDim];
            ReadOnlySpan<float> tpw = TokProjW;
            ReadOnlySpan<float> tpb = TokProjB;

            for (int k = 0; k < hand.Length; k++, tIdx++)
            {
                var c = hand[k];
                handAttrs[0] = (float)c.Cost;
                handAttrs[1] = (float)c.CostDelta;
                handAttrs[2] = (float)c.Playable;
                if (hAttrDim >= 5)
                {
                    handAttrs[3] = (float)c.ScriptData1Log;
                    handAttrs[4] = (float)c.HasScriptData1;
                }
                if (hAttrDim >= 9)
                {
                    handAttrs[5] = (float)c.HandStatBoost;
                    handAttrs[6] = (float)c.HandKeywordScore;
                    handAttrs[7] = (float)c.HasAttachedOrStored;
                    handAttrs[8] = (float)c.HandStatsTotal;
                }
                ProjectCardAttributes(c.Id, handAttrs, HandAttrW, HandAttrB, eVec);
                var dst = x.Slice(tIdx * dm, dm);
                Linear(eVec, tpw, tpb, dst, eDim, dm);
                int zOff = 1 * dm;
                for (int i = 0; i < dm; i++) dst[i] += zoneSpan[zOff + i];
            }

            for (int side = 0; side < 2; side++)
            {
                var items = side == 0 ? ownB : oppB;
                int zOff = (side == 0 ? 2 : 3) * dm;
                for (int k = 0; k < items.Length; k++, tIdx++)
                {
                    var m = items[k];
                    FillBoardAtomAttributes(m, boardAttrs);
                    ProjectCardAttributes(m.Id, boardAttrs, BoardAttrW, BoardAttrB, eVec);
                    var dst = x.Slice(tIdx * dm, dm);
                    Linear(eVec, tpw, tpb, dst, eDim, dm);
                    for (int i = 0; i < dm; i++) dst[i] += zoneSpan[zOff + i];
                }
            }

            if (useEffects)
            {
                Span<float> effectAttrs = stackalloc float[7];
                for (int side = 0; side < 2; side++)
                {
                    var items = side == 0 ? ownEf : oppEf;
                    int zOff = (side == 0 ? 4 : 5) * dm;
                    foreach (var ef in items)
                    {
                        if (ef.Kind >= 5) continue;
                        for (int kind = 0; kind < 5; kind++)
                            effectAttrs[kind] = ef.Kind == kind ? 1f : 0f;
                        effectAttrs[5] = Math.Clamp((float)ef.Val1, -10f, 10f);
                        effectAttrs[6] = Math.Clamp((float)ef.Val2, -10f, 10f);
                        ProjectCardAttributes(ef.Id, effectAttrs, EffectAttrW, EffectAttrB, eVec);
                        var dst = x.Slice(tIdx * dm, dm);
                        Linear(eVec, tpw, tpb, dst, eDim, dm);
                        for (int i = 0; i < dm; i++) dst[i] += zoneSpan[zOff + i];
                        tIdx++;
                    }
                }
            }

            RunTransformerBlocks(x[..(tIdx * dm)], tIdx, dm, NHeads, FfnDim, LnEps, Blocks, gelu: false);
            Span<float> normCls = dm <= 128 ? stackalloc float[dm] : new float[dm];
            LayerNorm(x.Slice(0, dm), normCls, LnOutGamma, LnOutBeta, LnEps);
            return HeadB + DotSimd(HeadW, normCls);
        }

        internal static void RunTransformerBlocks(Span<float> x, int nTok, int dm, int nh, int ff,
            float eps, TransformerBlockWeights[] blocks, bool gelu)
        {
            int hd = dm / nh;
            int xSize = x.Length;
            int qkvSize = nTok * 3 * dm;
            float[] qkvArr = qkvSize <= 4096 ? null : new float[qkvSize];
            Span<float> qkv = qkvArr != null ? qkvArr : stackalloc float[qkvSize];

            float[] attnCtxArr = xSize <= 4096 ? null : new float[xSize];
            Span<float> attnCtx = attnCtxArr != null ? attnCtxArr : stackalloc float[xSize];

            Span<float> normTok = dm <= 128 ? stackalloc float[dm] : new float[dm];
            Span<float> projTok = dm <= 128 ? stackalloc float[dm] : new float[dm];
            Span<float> ffHid = ff <= 256 ? stackalloc float[ff] : new float[ff];
            Span<float> scores = nTok <= 64 ? stackalloc float[nTok] : new float[nTok];
            float scale = 1.0f / MathF.Sqrt(hd);

            for (int b = 0; b < blocks.Length; b++)
            {
                var blk = blocks[b];
                // LN1 + QKV projection per token
                for (int t = 0; t < nTok; t++)
                {
                    LayerNorm(x.Slice(t * dm, dm), normTok, blk.Ln1Gamma, blk.Ln1Beta, eps);
                    Linear(normTok, blk.QkvW, blk.QkvB, qkv.Slice(t * 3 * dm, 3 * dm), dm, 3 * dm);
                }

                // Multi-head attention
                attnCtx.Clear();
                for (int h = 0; h < nh; h++)
                {
                    int hOff = h * hd;
                    for (int t = 0; t < nTok; t++)
                    {
                        var qVec = qkv.Slice(t * 3 * dm + hOff, hd);
                        float maxS = float.NegativeInfinity;
                        for (int sTok = 0; sTok < nTok; sTok++)
                        {
                            var kVec = qkv.Slice(sTok * 3 * dm + dm + hOff, hd);
                            float sc = DotSimd(qVec, kVec) * scale;
                            scores[sTok] = sc;
                            if (sc > maxS) maxS = sc;
                        }
                        float wSum = 0f;
                        for (int sTok = 0; sTok < nTok; sTok++)
                        {
                            float w = MathF.Exp(scores[sTok] - maxS);
                            scores[sTok] = w;
                            wSum += w;
                        }
                        float invSum = 1f / wSum;
                        var dstH = attnCtx.Slice(t * dm + hOff, hd);
                        for (int sTok = 0; sTok < nTok; sTok++)
                        {
                            float w = scores[sTok] * invSum;
                            var vVec = qkv.Slice(sTok * 3 * dm + 2 * dm + hOff, hd);
                            for (int d = 0; d < hd; d++) dstH[d] += w * vVec[d];
                        }
                    }
                }

                // Out projection + Residual + LN2 + FFN + Residual
                for (int t = 0; t < nTok; t++)
                {
                    var xTok = x.Slice(t * dm, dm);
                    Linear(attnCtx.Slice(t * dm, dm), blk.OutW, blk.OutB, projTok, dm, dm);
                    for (int i = 0; i < dm; i++) xTok[i] += projTok[i];

                    LayerNorm(xTok, normTok, blk.Ln2Gamma, blk.Ln2Beta, eps);
                    Linear(normTok, blk.Ffn1W, blk.Ffn1B, ffHid, dm, ff);
                    if (gelu)
                    {
                        for (int i = 0; i < ff; i++)
                        {
                            float v = ffHid[i];
                            ffHid[i] = 0.5f * v * (1f + MathF.Tanh(0.7978845608f * (v + 0.044715f * v * v * v)));
                        }
                    }
                    else
                    {
                        for (int i = 0; i < ff; i++) if (ffHid[i] < 0f) ffHid[i] = 0f;
                    }
                    Linear(ffHid, blk.Ffn2W, blk.Ffn2B, projTok, ff, dm);
                    for (int i = 0; i < dm; i++) xTok[i] += projTok[i];
                }
            }
        }

        public double Score(MetaSample s, double blendOverride)
        {
            double blend = double.IsNaN(blendOverride) ? Blend : blendOverride;
            double rClamped = Math.Clamp(s.ReplyScore / 100.0, -6.0, 6.0);
            return AnchorBias + AnchorSlope * rClamped + blend * PredictResidual(s);
        }
    }

    internal sealed class MetaTransformerEnsemble
    {
        private readonly MetaTransformerNet[] _nets;

        private MetaTransformerEnsemble(MetaTransformerNet[] nets) => _nets = nets;

        public static MetaTransformerEnsemble Load(string spec)
        {
            V5PathGuard.OnV5Entry("MetaTransformerEnsemble.Load");
            var paths = spec.Split('|', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries);
            if (paths.Length == 0) throw new ArgumentException("Empty meta transformer spec.");
            var nets = paths.Select(p => JsonSerializer.Deserialize<MetaTransformerNet>(File.ReadAllText(p))).ToArray();
            return new MetaTransformerEnsemble(nets);
        }

        public double PredictResidual(MetaSample s)
        {
            double sum = 0;
            for (int i = 0; i < _nets.Length; i++) sum += _nets[i].PredictResidual(s);
            return sum / _nets.Length;
        }

        public double Score(MetaSample s, double blendOverride)
        {
            V5PathGuard.OnV5Entry("MetaTransformerEnsemble.Score");
            double sum = 0;
            for (int i = 0; i < _nets.Length; i++) sum += _nets[i].Score(s, blendOverride);
            return sum / _nets.Length;
        }
    }

    // transformer-verify <modelSpec> <verify-samples.jsonl> <verify-refs.json>
    public static int TransformerVerify(string[] args)
    {
        if (args.Length < 3)
        {
            Console.Error.WriteLine("Usage: Experiment transformer-verify <modelSpec> <verify-samples.jsonl> <verify-refs.json>");
            return 2;
        }
        var ens = MetaTransformerEnsemble.Load(args[0]);
        var refs = JsonSerializer.Deserialize<double[]>(File.ReadAllText(args[2]));
        var samples = File.ReadLines(args[1]).Select(l => JsonSerializer.Deserialize<MetaSample>(l)).ToArray();
        if (samples.Length != refs.Length)
            throw new InvalidDataException($"Length mismatch: samples={samples.Length}, refs={refs.Length}");

        double maxErr = 0;
        for (int i = 0; i < samples.Length; i++)
        {
            double pred = ens.PredictResidual(samples[i]);
            double err = Math.Abs(pred - refs[i]);
            if (err > maxErr) maxErr = err;
        }

        double sink = 0;
        for (int i = 0; i < 20; i++) sink += ens.PredictResidual(samples[i % samples.Length]);
        var sw = Stopwatch.StartNew();
        const int benchN = 500;
        for (int i = 0; i < benchN; i++)
            sink += ens.PredictResidual(samples[i % samples.Length]);
        sw.Stop();
        double msPerFinalist = sw.Elapsed.TotalMilliseconds / benchN;

        Console.WriteLine(JsonSerializer.Serialize(new
        {
            Count = samples.Length,
            MaxAbsError = maxErr,
            MsPerFinalist = Math.Round(msPerFinalist, 4),
            BenchSink = Math.Round(sink, 4)
        }));
        return maxErr < 1e-4 ? 0 : 1;
    }
}
