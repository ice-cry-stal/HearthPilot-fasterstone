using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Linq;
using SabberStoneCore.Enums;
using SabberStoneCore.Model.Entities;
using SabberStoneCore.Tasks.PlayerTasks;

internal static partial class TurnValueExperiment
{
    internal sealed class IsMctsConfig
    {
        public int Sims { get; set; } = 256;
        public double CPuct { get; set; } = 1.4;
        public int MaxMs { get; set; }
        public int ReplyK { get; set; } = 4;
        public int ReplyR { get; set; } = 80;
        public bool FastLeaf { get; set; } = true;
        public bool ExpectWinProb { get; set; }
        public int FinalistTopK { get; set; } = 4;
        public int FinalistSamples { get; set; } = 3;
        public int FinalistReplyK { get; set; } = 6;
        public int FinalistReplyR { get; set; } = 120;
        public double FpuReduction { get; set; } = 0.25;
        public double PriorFloor { get; set; } = 0.05;
        public double PriorTemp { get; set; } = 25.0;
        public double ValueScale { get; set; } = 45.0;
        public int MaxTurnSteps { get; set; } = 16;
        public double RolloutEps { get; set; } = 0.10;
        internal bool CaptureSample { get; set; }
    }

    internal sealed record IsMctsPolicyEntry(string ActionKey, string ActionType, string SourceCardId, string TargetCardId,
        int ChooseOne, int Visits, double Prob, double MeanRawScore, double MeanNormValue, double Prior);
    internal sealed record IsMctsEndSample(FairBotState State, double ReplyScore);

    internal sealed class IsMctsResult
    {
        public BotAction BestAction { get; init; }
        public IReadOnlyList<BotAction> BestLine { get; init; } = Array.Empty<BotAction>();
        public double RootRawScore { get; init; }
        public double RootWinProb { get; init; }
        public double RootNormValue { get; init; }
        public int Simulations { get; init; }
        public int UniqueEotEvals { get; init; }
        public int CacheHits { get; init; }
        public long ElapsedMs { get; init; }
        public bool LethalFound { get; init; }
        public IReadOnlyList<KeyValuePair<BotAction, double>> Candidates { get; init; } = Array.Empty<KeyValuePair<BotAction, double>>();
        public IReadOnlyList<IsMctsPolicyEntry> RootPolicy { get; init; } = Array.Empty<IsMctsPolicyEntry>();
        internal IsMctsEndSample EndSample { get; init; }
    }

    internal static class IsMctsPlanner
    {
        private readonly record struct LegalAction(BotAction Action, PlayerTask Task, string Key);
        private readonly record struct EotValue(double Raw, double ReplyScore, bool CanLog = false, bool SurvivalUnsafe = false);

        internal static double ScoreToWinProb(double score)
        {
            if (score >= 999000) return 1.0;
            if (score <= -999000) return 0.0;
            if (!double.IsFinite(score)) return 0.5;
            return 1.0 / (1.0 + Math.Exp(-Math.Clamp(score / 100.0, -20.0, 20.0)));
        }

        public static IsMctsResult PlanTurn(FairBotState rootView, GoldenPilot pilot, GoldenContext ctx, IsMctsConfig cfg,
            MetaTransformerEnsemble tfEns = null, double tfBlend = 0.0, double[] baseTemporal12 = null,
            Func<FairBotState, IReadOnlyList<BotAction>, double[]> policyPriorHook = null, UniStoneEnsemble uniEns = null)
        {
            var sw = Stopwatch.StartNew();
            var rootActions = rootView.Actions;
            if (rootActions.Length == 0 || rootView.RewindKeep != null)
                return new IsMctsResult { BestAction = rootActions.FirstOrDefault(), BestLine = rootActions, RootWinProb = 0.5, ElapsedMs = sw.ElapsedMilliseconds };

            var rootLegal = LegalActions(rootView);
            if (rootLegal.Length == 0)
                return new IsMctsResult { BestAction = rootActions[0], BestLine = rootActions.Take(1).ToArray(), RootWinProb = 0.5, ElapsedMs = sw.ElapsedMilliseconds };

            var profile = pilot.Profile;
            var played = (ctx.PublicInputs ?? pilot.PublicInputs)?.OpponentPlayed?.ToArray() ?? Array.Empty<string>();
            var eval = new EotEvaluator(rootView, pilot, ctx.ArtificialSeed, played, cfg, tfEns, tfBlend, baseTemporal12, uniEns);
            double baseline = rootActions.Any(IsEnd) ? eval.Evaluate(rootView).Raw : eval.StaticValue(rootView).Raw;
            double scale = double.IsFinite(cfg.ValueScale) && cfg.ValueScale > 0 ? cfg.ValueScale : 45.0;
            double Normalize(double score) => Math.Tanh((score - baseline) / scale);

            var rootKeys = rootLegal.ToDictionary(o => o.Action, o => o.Key);
            var legalKeys = rootLegal.Select(o => o.Key).ToHashSet(StringComparer.Ordinal);

            string RootKeyFor(BotAction action)
            {
                if (action == null) return null;
                if (rootKeys.TryGetValue(action, out var key)) return key;

                // The beam can retain a different representative of a collapsed placement or choice.
                var task = rootView.FingerprintGame.CurrentPlayer.Options().FirstOrDefault(t => action.Equals(BotAction.From(t)));
                if (task == null) return null;
                key = ActionKey(task, action, rootView.Facts.Own.Board.Count);
                return legalKeys.Contains(key) ? key : null;
            }

            (double Score, TurnLine BestLine, IReadOnlyList<BotAction> Line, int Nodes,
                Dictionary<string, (TurnLine Line, double Score)> ByFirstAction)
                RunBeam(FairBotState state, NpcProfile runProfile, int cap, BotAction firstAction, int runSeed,
                    double maxSeconds = double.PositiveInfinity)
            {
                var beamSw = double.IsFinite(maxSeconds) ? Stopwatch.StartNew() : null;
                var byFirst = new Dictionary<string, (TurnLine Line, double Score)>(StringComparer.Ordinal);
                var end = state.Actions.FirstOrDefault(IsEnd);
                bool atRoot = ReferenceEquals(state, rootView);

                void Record(BotAction action, TurnLine line, double score)
                {
                    string key = atRoot ? RootKeyFor(action) : action?.ToString();
                    if (key != null && double.IsFinite(score)
                        && (!byFirst.TryGetValue(key, out var old) || score > old.Score))
                        byFirst[key] = (line, score);
                }

                TurnLine bestLine = null;
                double bestScore = double.NegativeInfinity;
                var prevSelector = TurnPlannerJob.FinalistSelector;
                try
                {
                    TurnPlannerJob.FinalistSelector = (_, cands, _) =>
                    {
                        var ranked = TurnLine.Rank(cands).ToList();
                        if (ranked.Count == 0) return null;

                        var goldenBest = ranked[0];
                        TurnLine bestSafe = null;
                        double bestSafeScore = double.NegativeInfinity;
                        foreach (var n in ranked)
                        {
                            bool safe = !n.Survival.HasValue && Math.Abs(n.Value) < 999000 && n.State != null;
                            double score = safe ? eval.ScoreTurnLine(n)
                                : n.Survival is double survival ? n.Value - (1.0 - survival) * 400.0 : n.Value;
                            Record(n.Actions.FirstOrDefault() ?? end, n, score);
                            if (ReferenceEquals(n, goldenBest)) bestScore = score;
                            if (safe && score > bestSafeScore)
                            {
                                bestSafe = n;
                                bestSafeScore = score;
                            }
                        }
                        bestLine = goldenBest;
                        if (goldenBest.Value < 999000 && bestSafe != null)
                        {
                            bestLine = bestSafe;
                            bestScore = bestSafeScore;
                        }
                        return bestLine;
                    };

                    var job = new TurnPlannerJob(state, runProfile, pilot.Plan, runSeed, cap, played, ctx.PublicInputs,
                        firstAction: firstAction);
                    while (!job.IsDone)
                    {
                        if (double.IsFinite(maxSeconds) && beamSw.Elapsed.TotalSeconds >= maxSeconds)
                        {
                            job.StopSearch();
                            break;
                        }
                        job.StepNode();
                    }
                    var result = job.Result;
                    if (bestLine == null)
                    {
                        // Early lethal and searches without scored replies can bypass the selector.
                        bestScore = double.IsFinite(result.Value) ? result.Value : 0.0;
                        foreach (var candidate in result.Candidates)
                            Record(candidate.Key, null, candidate.Value);

                        if (result.Candidates.Count > 0 && (cfg.CaptureSample || result.Value >= 999000))
                        {
                            var endpoint = state;
                            foreach (var action in result.Line)
                            {
                                if (IsEnd(action)) break;
                                if (TryStep(endpoint, action, out var next)) endpoint = next;
                                else { endpoint = null; break; }
                            }
                            bestLine = new TurnLine
                            {
                                State = endpoint, Value = result.Value,
                                UnverifiedWin = result.Value >= 999000 && !job.HasVerifiedLethal
                            };
                        }
                    }
                    return (bestScore, bestLine, result.Line, result.Nodes, byFirst);
                }
                finally
                {
                    TurnPlannerJob.FinalistSelector = prevSelector;
                }
            }

            Dictionary<string, double> priorByKey = null;
            Dictionary<string, double> priorLogitByKey = null;
            if (policyPriorHook != null)
            {
                double[] priorLogits = policyPriorHook(rootView, rootLegal.Select(o => o.Action).ToArray());
                if (priorLogits != null && priorLogits.Length == rootLegal.Length)
                {
                    double maxLogit = priorLogits.Where(double.IsFinite).DefaultIfEmpty(double.NegativeInfinity).Max();
                    if (double.IsFinite(maxLogit))
                    {
                        var priorProbs = priorLogits.Select(logit => double.IsFinite(logit)
                            ? Math.Exp(Math.Max(logit - maxLogit, -700.0)) : 0.0).ToArray();
                        double totalPrior = priorProbs.Sum();
                        priorByKey = new Dictionary<string, double>(rootLegal.Length, StringComparer.Ordinal);
                        priorLogitByKey = new Dictionary<string, double>(rootLegal.Length, StringComparer.Ordinal);
                        for (int i = 0; i < rootLegal.Length; i++)
                        {
                            string key = rootLegal[i].Key;
                            priorByKey.Add(key, priorProbs[i] / totalPrior);
                            priorLogitByKey.Add(key, double.IsFinite(priorLogits[i]) ? priorLogits[i] : double.NegativeInfinity);
                        }
                    }
                }
            }

            IsMctsPolicyEntry[] BuildPolicy((LegalAction Option, double Score)[] ranked, double defaultPrior)
            {
                double max = ranked.Where(x => double.IsFinite(x.Score)).Select(x => x.Score).DefaultIfEmpty(0.0).Max();
                var weights = ranked.Select(x => double.IsFinite(x.Score) ? Math.Exp((x.Score - max) / 20.0) : 0.0).ToArray();
                double total = weights.Sum();
                var included = ranked.Select(x => x.Option.Key).ToHashSet(StringComparer.Ordinal);
                return ranked.Select((x, i) =>
                    {
                        bool scored = double.IsFinite(x.Score);
                        double prob = total > 0 ? weights[i] / total : 0.0;
                        return PolicyEntry(x.Option, scored ? Math.Max(1, (int)Math.Round(prob * 100)) : 0,
                            prob, scored ? x.Score : 0.0, scored ? Normalize(x.Score) : 0.0,
                            priorByKey?.GetValueOrDefault(x.Option.Key, defaultPrior) ?? defaultPrior);
                    })
                    .Concat(rootLegal.Where(o => !included.Contains(o.Key)).Select(o =>
                        PolicyEntry(o, 0, 0, 0, 0, priorByKey?.GetValueOrDefault(o.Key, 0.0) ?? 0.0)))
                    .ToArray();
            }

            int W = Math.Clamp(cfg.Sims / 64, 3, 6);
            var detWorlds = new FairBotState[W];
            for (int w = 0; w < W; w++)
                detWorlds[w] = rootView.DeterminizeOwnDeck(w);

            bool IsStochastic(LegalAction opt)
            {
                if (IsEnd(opt.Action)) return false;
                if (rootView.HasPendingChoice) return true;
                if (!TryStep(detWorlds[0], opt.Action, out var s0)) return false;
                bool stepped = TryStep(detWorlds[1], opt.Action, out var s1);
                return s0.HasPendingChoice || s0.Facts.Own.DeckCount != rootView.Facts.Own.DeckCount
                    || s0.Facts.Own.Hand.Count > rootView.Facts.Own.Hand.Count
                    || !stepped || EotEvaluator.EotKey(s0) != EotEvaluator.EotKey(s1);
            }

            var rootMeta = rootLegal.Select(o => (Option: o, IsStochastic: IsStochastic(o))).ToArray();
            var b = profile.Budget;
            bool timed = cfg.MaxMs > 0;
            double baseSec = double.PositiveInfinity;
            if (timed)
            {
                double wallSec = b.TurnWallSeconds > 0 ? b.TurnWallSeconds : double.PositiveInfinity;
                baseSec = Math.Clamp(cfg.MaxMs * 0.60 / 1000.0, Math.Min(0.5, wallSec), wallSec);
            }

            bool hasAnyStochastic = rootView.HasPendingChoice || rootMeta.Any(m => m.IsStochastic);
            if (!hasAnyStochastic)
            {
                var beam = RunBeam(rootView, profile, b.PlanNodes, firstAction: null,
                    runSeed: ctx.ArtificialSeed, maxSeconds: baseSec);
                var bestAction = beam.Line.FirstOrDefault() ?? rootLegal[0].Action;
                var ranked = rootLegal.Where(o => beam.ByFirstAction.ContainsKey(o.Key))
                    .Select(o => (Option: o, Score: beam.ByFirstAction[o.Key].Score))
                    .OrderByDescending(x => x.Score).ThenBy(x => x.Option.Key, StringComparer.Ordinal).ToArray();
                var endState = cfg.CaptureSample ? beam.BestLine?.State : null;
                return new IsMctsResult
                {
                    BestAction = bestAction, BestLine = beam.Line.Count > 0 ? beam.Line : new[] { bestAction },
                    RootRawScore = beam.Score, RootNormValue = Normalize(beam.Score), RootWinProb = ScoreToWinProb(beam.Score),
                    Simulations = 1, UniqueEotEvals = beam.ByFirstAction.Count, ElapsedMs = sw.ElapsedMilliseconds,
                    LethalFound = beam.Score >= 999000 && beam.BestLine is { UnverifiedWin: false },
                    Candidates = ranked.Select(x => new KeyValuePair<BotAction, double>(x.Option.Action, x.Score)).ToArray(),
                    RootPolicy = BuildPolicy(ranked, ranked.Length > 0 ? 1.0 / ranked.Length : 0.0),
                    EndSample = endState == null ? null : new IsMctsEndSample(endState, beam.BestLine.Value)
                };
            }

            var subBudget = new Budget(
                Math.Min(b.TurnNodes, 24000),
                Math.Min(b.PlanNodes, 6000),
                Math.Min(b.LethalNodes, 600),
                Math.Min(b.ReplyK, 6),
                Math.Min(b.ReplyL, 4),
                Math.Min(b.ReplyR, 100),
                Math.Min(b.OwnBeamWidth, 10),
                dedupe: true, turnSearchSeconds: b.TurnSearchSeconds, turnWallSeconds: b.TurnWallSeconds, brain: b.Brain);
            var subProfile = profile.WithBudget(subBudget);

            var shortlist = rootMeta;
            var baseScores = new Dictionary<string, double>(StringComparer.Ordinal);
            double BaseScore(LegalAction option) => baseScores.GetValueOrDefault(option.Key, double.NegativeInfinity);
            string baselineKey = null;
            Dictionary<string, (TurnLine Line, double Score)> baseEntries = null;
            IReadOnlyList<BotAction> baseFullLine = null;
            if (!rootView.HasPendingChoice)
            {
                var baseResult = RunBeam(rootView, profile, b.PlanNodes, firstAction: null,
                    runSeed: ctx.ArtificialSeed, maxSeconds: baseSec);
                if (baseResult.Score >= 999000 && baseResult.BestLine is { UnverifiedWin: false })
                {
                    var bestLethal = baseResult.Line?.FirstOrDefault() ?? rootLegal[0].Action;
                    var rankedLethal = rootLegal.Where(o => baseResult.ByFirstAction.ContainsKey(o.Key))
                        .Select(o => (Option: o, Score: baseResult.ByFirstAction[o.Key].Score))
                        .OrderByDescending(x => x.Score).ThenBy(x => x.Option.Key, StringComparer.Ordinal).ToArray();
                    var lethalEnd = cfg.CaptureSample ? baseResult.BestLine?.State : null;
                    return new IsMctsResult
                    {
                        BestAction = bestLethal,
                        BestLine = baseResult.Line is { Count: > 0 } ? baseResult.Line : new[] { bestLethal },
                        RootRawScore = baseResult.Score, RootNormValue = Normalize(baseResult.Score), RootWinProb = ScoreToWinProb(baseResult.Score),
                        Simulations = 1, UniqueEotEvals = baseResult.ByFirstAction.Count, ElapsedMs = sw.ElapsedMilliseconds,
                        LethalFound = true,
                        Candidates = rankedLethal.Select(x => new KeyValuePair<BotAction, double>(x.Option.Action, x.Score)).ToArray(),
                        RootPolicy = BuildPolicy(rankedLethal, rankedLethal.Length > 0 ? 1.0 / rankedLethal.Length : 0.0),
                        EndSample = lethalEnd == null ? null : new IsMctsEndSample(lethalEnd, baseResult.BestLine.Value)
                    };
                }

                baseEntries = baseResult.ByFirstAction;
                baseFullLine = baseResult.Line;
                baselineKey = RootKeyFor(baseFullLine?.FirstOrDefault());
                foreach (var pair in baseResult.ByFirstAction)
                    baseScores.Add(pair.Key, pair.Value.Score);
                int maxCands = Math.Clamp(cfg.FinalistTopK, 2, 8);
                var ranked = rootMeta.OrderByDescending(m => BaseScore(m.Option)).ToArray();
                var otherStoch = ranked.Where(m => m.IsStochastic && m.Option.Key != baselineKey).ToArray();
                var topStochastic = new List<(LegalAction Option, bool IsStochastic)>();
                if (otherStoch.Length > 0)
                    topStochastic.Add(otherStoch[0]);
                int extraStochCount = Math.Max(0, maxCands - 3);
                if (extraStochCount > 0 && otherStoch.Length > 1)
                {
                    var firstExtraKey = otherStoch[0].Option.Key;
                    var remStoch = otherStoch.Where(m => m.Option.Key != firstExtraKey);
                    if (priorLogitByKey != null)
                        remStoch = remStoch.OrderByDescending(m => priorLogitByKey[m.Option.Key]);
                    topStochastic.AddRange(remStoch.Take(extraStochCount));
                }
                var topQuiet = ranked.Where(m => !m.IsStochastic && m.Option.Key != baselineKey && baseScores.ContainsKey(m.Option.Key)).Take(1);
                shortlist = rootMeta.Where(m => m.Option.Key == baselineKey).Concat(topStochastic).Concat(topQuiet)
                    .DistinctBy(m => m.Option.Key, StringComparer.Ordinal).Take(maxCands).ToArray();
                if (shortlist.Length == 0)
                    shortlist = ranked.Take(1).ToArray();
            }

            var subCache = new Dictionary<string, (double Score, IReadOnlyList<BotAction> Line, FairBotState EndState,
                double ReplyScore)>(StringComparer.Ordinal);
            var stochasticSourceIds = rootMeta.Where(m => m.IsStochastic && m.Option.Action.Source != 0)
                .Select(m => m.Option.Action.Source).ToHashSet();
            int cacheHits = 0, endEvals = 0, simulations = 0;
            var results = new List<(LegalAction Option, double MeanQ, double MeanProb, double BaseScore,
                IReadOnlyList<BotAction> RepSubLine, IsMctsEndSample RepSample, bool IsStochastic)>();

            (double Score, IReadOnlyList<BotAction> Line, FairBotState EndState, double ReplyScore)
                Continue(FairBotState state, int w)
            {
                if (state.IsTerminal)
                {
                    double score = eval.StaticValue(state).Raw;
                    return (score, Array.Empty<BotAction>(), state, score);
                }

                if (state.CanExpand && state.Actions.Length > 0)
                {
                    double remSec = timed
                        ? Math.Clamp((cfg.MaxMs - sw.ElapsedMilliseconds) / 1000.0, 0.15, 1.25)
                        : double.PositiveInfinity;
                    var beam = RunBeam(state, subProfile, subBudget.PlanNodes, firstAction: null,
                        runSeed: unchecked(ctx.ArtificialSeed + w * 97), maxSeconds: remSec);
                    if (beam.Line.Count > 0)
                        return (beam.Score, beam.Line, cfg.CaptureSample ? beam.BestLine?.State : null,
                            beam.BestLine?.Value ?? beam.Score);
                }

                var full = eval.EvaluateFullReply(state);
                return (full.Raw, Array.Empty<BotAction>(), state, full.ReplyScore);
            }

            bool TryReuseBaseEntry((LegalAction Option, bool IsStochastic) candidate)
            {
                var opt = candidate.Option;
                if (baseEntries == null || !baseEntries.TryGetValue(opt.Key, out var baseEntry)
                    || !double.IsFinite(baseEntry.Score))
                    return false;

                IReadOnlyList<BotAction> subLine = opt.Key == baselineKey && baseFullLine != null && baseFullLine.Count > 1
                    ? baseFullLine.Skip(1).ToArray()
                    : (baseEntry.Line?.Actions != null && baseEntry.Line.Actions.Count > 1
                        ? baseEntry.Line.Actions.Skip(1).ToArray()
                        : Array.Empty<BotAction>());
                var endSample = cfg.CaptureSample && baseEntry.Line?.State != null
                    ? new IsMctsEndSample(baseEntry.Line.State, baseEntry.Line.Value)
                    : null;
                results.Add((opt, baseEntry.Score, ScoreToWinProb(baseEntry.Score), baseEntry.Score,
                    subLine, endSample, candidate.IsStochastic));
                simulations++;
                return true;
            }

            bool limitWorlds = timed && sw.ElapsedMilliseconds >= cfg.MaxMs * 0.45;
            int effW = limitWorlds ? Math.Min(W, 2) : W;
            bool TimeUp(int w) => timed && sw.ElapsedMilliseconds >= cfg.MaxMs && (!rootView.HasPendingChoice || w >= 1);

            int[] candWorlds = new int[shortlist.Length];
            var candOutcomes = new List<(double Score, IReadOnlyList<BotAction> Line, FairBotState EndState, double ReplyScore)>[shortlist.Length];
            for (int i = 0; i < shortlist.Length; i++)
            {
                candOutcomes[i] = new();
                var opt = shortlist[i].Option;
                if (IsEnd(opt.Action))
                {
                    var full = eval.EvaluateFullReply(rootView);
                    results.Add((opt, full.Raw, ScoreToWinProb(full.Raw), BaseScore(opt), Array.Empty<BotAction>(),
                        cfg.CaptureSample ? new IsMctsEndSample(rootView, full.ReplyScore) : null, shortlist[i].IsStochastic));
                    endEvals++;
                    simulations++;
                    candWorlds[i] = 0;
                    continue;
                }

                candWorlds[i] = 1;
                if (shortlist[i].IsStochastic || (!limitWorlds && TryStep(detWorlds[0], opt.Action, out var probe)
                    && probe.Facts.Own.Mana > 0
                    && (probe.HasPendingChoice || probe.Facts.Own.Hand.Any(c => stochasticSourceIds.Contains(c.EntityId)))))
                    candWorlds[i] = effW;
                if (candWorlds[i] == 1 && !shortlist[i].IsStochastic && TryReuseBaseEntry(shortlist[i]))
                    candWorlds[i] = 0;
            }

            for (int w = 0; w < effW; w++)
            {
                if (TimeUp(w)) break;
                for (int i = 0; i < shortlist.Length; i++)
                {
                    if (TimeUp(w)) break;
                    if (w >= candWorlds[i]) continue;
                    var opt = shortlist[i].Option;
                    if (!TryStep(detWorlds[w], opt.Action, out var state)) continue;

                    string key = EotEvaluator.EotKey(state);
                    if (state.HasPendingChoice)
                        key += "|C:" + string.Join(",", state.Actions.Select(a => a.ToString()));
                    if (state.HasPendingChoice || (state.CanExpand && state.Actions.Length > 0
                        && state.Facts.Own.Hand.Any(c => stochasticSourceIds.Contains(c.EntityId))))
                        key += "|W:" + w;
                    if (subCache.TryGetValue(key, out var outcome))
                        cacheHits++;
                    else
                    {
                        outcome = Continue(state, w);
                        subCache.Add(key, outcome);
                    }

                    if (!double.IsFinite(outcome.Score)) continue;
                    candOutcomes[i].Add(outcome);
                }
            }

            for (int i = 0; i < shortlist.Length; i++)
            {
                var opt = shortlist[i].Option;
                if (IsEnd(opt.Action) || candWorlds[i] == 0) continue;

                var outcomes = candOutcomes[i];
                int countW = outcomes.Count;
                if (timed && countW == 0 && TryReuseBaseEntry(shortlist[i])) continue;
                simulations += countW;
                double meanQ = countW > 0 ? outcomes.Sum(x => x.Score) / countW : double.NegativeInfinity;
                double meanProb = countW > 0 ? outcomes.Sum(x => ScoreToWinProb(x.Score)) / countW : double.NegativeInfinity;
                var rep = outcomes.OrderBy(x => Math.Abs(x.Score - meanQ)).FirstOrDefault();
                results.Add((opt, meanQ, meanProb, BaseScore(opt), rep.Line ?? Array.Empty<BotAction>(),
                    rep.EndState == null ? null : new IsMctsEndSample(rep.EndState, rep.ReplyScore), shortlist[i].IsStochastic));
            }

            var rankedResults = cfg.ExpectWinProb
                ? results.OrderByDescending(x => double.IsFinite(x.MeanProb)
                    ? Math.Round(x.MeanProb + 1e-4 * Math.Tanh((double.IsFinite(x.MeanQ) ? x.MeanQ : 0.0) / 200.0), 5)
                    : double.NegativeInfinity)
                : results.OrderByDescending(x => double.IsFinite(x.MeanQ) ? Math.Round(x.MeanQ, 3) : double.NegativeInfinity);
            var ordered = rankedResults
                .ThenByDescending(x => x.IsStochastic ? 1 : 0)
                .ThenByDescending(x => x.MeanQ)
                .ThenByDescending(x => x.BaseScore)
                .ThenBy(x => x.Option.Key, StringComparer.Ordinal).ToArray();
            var winner = ordered[0];
            var best = winner.Option.Action;
            double rootScore = double.IsFinite(winner.MeanQ) ? winner.MeanQ : baseline;
            return new IsMctsResult
            {
                BestAction = best,
                BestLine = IsEnd(best) ? new[] { best } : new[] { best }.Concat(winner.RepSubLine).ToArray(),
                RootRawScore = rootScore, RootNormValue = Normalize(rootScore), RootWinProb = ScoreToWinProb(rootScore),
                Simulations = simulations, UniqueEotEvals = subCache.Count + endEvals, CacheHits = cacheHits,
                ElapsedMs = sw.ElapsedMilliseconds,
                Candidates = ordered.Where(x => double.IsFinite(x.MeanQ))
                    .Select(x => new KeyValuePair<BotAction, double>(x.Option.Action, x.MeanQ)).ToArray(),
                RootPolicy = BuildPolicy(ordered.Select(x => (x.Option, x.MeanQ)).ToArray(), 1.0 / shortlist.Length),
                EndSample = winner.RepSample
            };
        }

        private sealed class EotEvaluator
        {
            private readonly FairFacts root;
            private readonly NpcProfile profile;
            private readonly int seed;
            private readonly string[] played;
            private readonly IsMctsConfig cfg;
            private readonly Func<MetaSample, double, double> finalistScore;
            private readonly double blend;
            private readonly double[] temporal;
            private readonly DeckPlanEvaluator evaluator;
            private readonly Dictionary<string, EotValue> cache = new(StringComparer.Ordinal);
            private readonly Dictionary<string, EotValue> fullCache = new(StringComparer.Ordinal);
            internal int UniqueEotEvals => cache.Count;
            internal int CacheHits { get; private set; }

            internal EotEvaluator(FairBotState state, GoldenPilot pilot, int seed, string[] played, IsMctsConfig cfg,
                MetaTransformerEnsemble transformer, double blend, double[] baseTemporal12, UniStoneEnsemble uniEns)
            {
                root = state.Facts;
                profile = pilot.Profile;
                this.seed = seed;
                this.played = played;
                this.cfg = cfg;
                finalistScore = transformer != null ? transformer.Score : uniEns == null ? null : uniEns.ScoreFinalist;
                this.blend = blend;
                temporal = new double[12];
                if (baseTemporal12 != null) Array.Copy(baseTemporal12, temporal, Math.Min(temporal.Length, baseTemporal12.Length));
                evaluator = new DeckPlanEvaluator(pilot.Plan, profile.Budget.Brain)
                {
                    RecurringValue = profile.Fixes.On("recurring-value"), ZeroDoomed = profile.Fixes.On("doomed-minions"),
                    DeathFixes = profile.Fixes, TriggerFixes = profile.Fixes, OwnDeckValue = profile.Fixes.On("own-deck-value")
                };
                evaluator.SetOpponentEvidence(state.ReplyClass, played);
                if (evaluator.TriggerValue) evaluator.SetTriggerEvidence(state.OwnEvidence, state.OpponentEvidence);
            }

            internal double ScoreTurnLine(TurnLine line)
            {
                if (line == null) return double.NegativeInfinity;
                if (line.Survival is double surv) return line.Value - (1.0 - surv) * 400.0;
                if (Math.Abs(line.Value) >= 999000) return line.Value;
                if (finalistScore != null && line.State != null)
                {
                    var t12 = WithActionTemporal(temporal, line.State, root.Own.Hero.Health + (double)root.Own.Hero.Armor,
                        root.Opponent.Hero.Health + (double)root.Opponent.Hero.Armor,
                        root.Own.Board.Sum(m => (double)Math.Max(0, m.Attack)), root.Opponent.Board.Sum(m => (double)Math.Max(0, m.Attack)));
                    var sample = ExtractMetaSample(line.State, played, root.Own.PlayerId, "", "", line.Value, line.Value, temporal12: t12);
                    double s = 100.0 * finalistScore(sample, blend);
                    return double.IsFinite(s) ? s : line.Value;
                }
                return double.IsFinite(line.Value) ? line.Value : 0.0;
            }

            internal EotValue StaticValue(FairBotState state)
            {
                if (state.IsTerminal)
                    return new EotValue(state.Facts.Own.PlayState switch
                    {
                        PlayState.WON => 1_000_000,
                        PlayState.LOST => -1_000_000,
                        _ => -100
                    }, 0);
                double value = GoldenAblation.LegacyEval ? state.Evaluate() : state.Evaluate(evaluator);
                return new EotValue(double.IsFinite(value) ? value : 0, 0);
            }

            internal static string EotKey(FairBotState state)
            {
                var handKey = string.Join(";", state.Facts.Own.Hand.Select(card =>
                    $"{card.CardId}:{card.Cost}:{card.Tags.GetValueOrDefault(GameTag.TAG_SCRIPT_DATA_NUM_1)}"));
                return GoldenPublicKey.For(state) + "|" + handKey;
            }

            internal EotValue Evaluate(FairBotState state)
            {
                if (state.HasPendingChoice && !state.IsTerminal) return StaticValue(state);
                string key = EotKey(state);
                if (cache.TryGetValue(key, out var value))
                {
                    CacheHits++;
                    return value;
                }

                value = cfg.FastLeaf || state.IsTerminal ? StaticValue(state) : EvaluateReply(state, cfg.ReplyR, cfg.ReplyK);
                cache.Add(key, value);
                return value;
            }

            internal EotValue EvaluateFullReply(FairBotState state)
            {
                if (state.IsTerminal) return StaticValue(state);
                string key = EotKey(state);
                if (fullCache.TryGetValue(key, out var cached)) return cached;
                var full = EvaluateReply(state, cfg.FinalistReplyR, cfg.FinalistReplyK);
                fullCache.Add(key, full);
                return full;
            }

            private EotValue EvaluateReply(FairBotState state, int replyR, int replyK)
            {
                ReplyJob reply;
                try
                {
                    reply = ReplyModel.Job(state, profile, seed, evaluator, played, Math.Max(0, replyR), Math.Max(1, replyK));
                    while (!reply.IsDone) reply.StepNode();
                }
                catch (Exception ex) when (ex is not OutOfMemoryException)
                {
                    if (ex is SimulationFailureException fault) state.ReportFault(fault);
                    return StaticValue(state);
                }
                double raw = reply.Value;
                if (!double.IsFinite(raw)) return StaticValue(state);
                // Use the beam's continuous safety penalty for reply risk in the value backups.
                if (reply.Survival is double survival)
                    return new EotValue(raw - (1 - survival) * 400, raw, SurvivalUnsafe: survival < 0.99);
                if (Math.Abs(raw) >= 999000) return new EotValue(raw, raw);
                if (finalistScore == null) return new EotValue(raw, raw, true);

                var t12 = WithActionTemporal(temporal, state, root.Own.Hero.Health + (double)root.Own.Hero.Armor,
                    root.Opponent.Hero.Health + (double)root.Opponent.Hero.Armor,
                    root.Own.Board.Sum(m => (double)Math.Max(0, m.Attack)), root.Opponent.Board.Sum(m => (double)Math.Max(0, m.Attack)));
                // Each endpoint has a standalone score so the cache does not depend on simulation order.
                var sample = ExtractMetaSample(state, played, root.Own.PlayerId, "", "", raw, raw, temporal12: t12);
                double blended = 100 * finalistScore(sample, blend);
                return new EotValue(double.IsFinite(blended) ? blended : raw, raw, true);
            }
        }

        private static bool IsEnd(BotAction action) => action.Type == PlayerTaskType.END_TURN;
        private static string CardId(IPlayable entity) => entity == null || entity is Unknown ? "" : entity.Card.Id;

        private static IsMctsPolicyEntry PolicyEntry(LegalAction option, int visits, double prob,
            double meanRawScore, double meanNormValue, double prior)
        {
            var task = option.Task;
            var action = option.Action;
            var source = task.Source;
            var target = task.ActionTarget;
            if (source == null && action.Source != 0)
                task.Game.IdEntityDic.TryGetValue(action.Source, out source);
            if (task is ChooseTask choice)
            {
                if (choice.Controller.Choice is { } pending)
                    choice.Game.IdEntityDic.TryGetValue(pending.SourceId, out source);
                if (choice.Choices.Count == 1)
                    choice.Game.IdEntityDic.TryGetValue(choice.Choices[0], out target);
            }
            return new IsMctsPolicyEntry(option.Key, action.Type.ToString(), CardId(source), CardId(target),
                action.ChooseOne, visits, prob, meanRawScore, meanNormValue, prior);
        }

        private static LegalAction[] LegalActions(FairBotState state)
        {
            if (!state.CanExpand) return Array.Empty<LegalAction>();
            var bot = state.FingerprintGame.CurrentPlayer;
            int boardCount = state.Facts.Own.Board.Count;
            var legal = new List<LegalAction>();
            foreach (var task in bot.Options())
            {
                var action = BotAction.From(task);
                string key = ActionKey(task, action, boardCount);
                legal.Add(new LegalAction(action, task, key));
            }

            var allActions = legal.Select(option => option.Action).ToArray();
            var filtered = TurnBeam.FilterLegalActions(state.Facts, allActions);
            var kept = new HashSet<BotAction>(filtered);
            var keys = new HashSet<string>(StringComparer.Ordinal);
            return legal.Where(option => kept.Contains(option.Action) && keys.Add(option.Key)).ToArray();
        }

        private static string ActionKey(PlayerTask task, BotAction action, int boardCount)
        {
            static string TargetKey(IPlayable target, int id) => id == 0 ? "" : $"{CardId(target)}#{id}";

            if (IsEnd(action)) return "END";
            if (action.Type == PlayerTaskType.HERO_POWER) return "HP->" + TargetKey(task.ActionTarget, action.Target);
            if (task is ChooseTask choice)
            {
                string PickKey(int id)
                {
                    if (!choice.Game.IdEntityDic.TryGetValue(id, out var entity) || entity is Unknown)
                        return TargetKey(null, id);
                    // Offers can get new IDs. Targets already in play must stay distinct.
                    return choice.Controller.Choice?.ChoiceType == ChoiceType.TARGET
                        || entity.Zone?.Type is Zone.PLAY or Zone.HAND or Zone.SECRET
                        ? TargetKey(entity, id) : CardId(entity);
                }
                return "CHOOSE:" + string.Join(",", choice.Choices.Select(PickKey));
            }

            var source = task.Source ?? (action.Type == PlayerTaskType.HERO_ATTACK ? task.Controller.Hero : null);
            int position = action.Type == PlayerTaskType.PLAY_CARD && boardCount >= 2 ? action.Position : 0;
            return $"{action.Type}:{CardId(source)}#{action.Source}->{CardId(task.ActionTarget)}#{action.Target}:c{action.ChooseOne}:p{position}";
        }

        private static bool TryStep(FairBotState state, BotAction action, out FairBotState next)
        {
            next = state;
            // ReplyJob executes END_TURN from the pre-pass state.
            if (IsEnd(action)) return true;
            try
            {
                next = state.Apply(action);
                return true;
            }
            catch (Exception ex) when (ex is not OutOfMemoryException)
            {
                if (ex is SimulationFailureException fault) state.ReportFault(fault);
                return false;
            }
        }
    }
}
