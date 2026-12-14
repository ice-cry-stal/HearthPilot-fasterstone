using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Text.Json;
using SabberStoneCore.Enums;
using SabberStoneCore.Model;
using SabberStoneCore.Tasks.PlayerTasks;

internal static partial class TurnValueExperiment
{
    private static string[] ExtractPublicPlays(Game game, int controllerEntityId) =>
        game.HistoryFacts.Query.Plays()
            .Where(f => f.ControllerId == controllerEntityId && f.DefinitionKnown && f.OriginKnown && f.StartedInDeck)
            .GroupBy(f => f.EntityId)
            .Select(g => g.First())
            .Select(f => Cards.FromAssetId(f.DbfId).Id)
            .ToArray();

    private static Budget ResolveSearchBudget(string name, BrainOptions brain) =>
        (name ?? "golden").ToLowerInvariant() switch
        {
            "" or "golden" => null,
            "fast" => new Budget(6000, 1500, 120, 6, 2, 64, 8, dedupe: true, turnSearchSeconds: 2, turnWallSeconds: 3, brain: brain),
            "trunc_fast" => new Budget(1200, 300, 60, 2, 1, 24, 4, dedupe: true, turnSearchSeconds: 0.6, turnWallSeconds: 1.0, brain: brain),
            "dedupe" => new Budget(28000, 7000, 500, 8, 5, 160, 16, dedupe: true, turnSearchSeconds: 45, turnWallSeconds: 55, brain: brain),
            "medium" => new Budget(60000, 16000, 800, 10, 6, 160, 20, dedupe: true, turnSearchSeconds: 45, turnWallSeconds: 55, brain: brain),
            "deep" => new Budget(120000, 32000, 1200, 12, 8, 160, 24, dedupe: true, turnSearchSeconds: 45, turnWallSeconds: 55, brain: brain),
            _ => throw new ArgumentException($"Unknown budget: {name}")
        };

    private static double[] ComputeTemporalBase(
        Game game,
        SabberStoneCore.Model.Entities.Controller ownCtrl,
        SabberStoneCore.Model.Entities.Controller oppCtrl,
        Dictionary<int, int> handEnterTurn,
        HashSet<int> mulliganKeptIds,
        IEnumerable<string> played,
        BrainOptions brain,
        AutoTemporalHistory? history = null)
    {
        var t = new double[12];
        ComputeTemporalBase(t, game, ownCtrl, oppCtrl, handEnterTurn, mulliganKeptIds, played, brain, history);
        return t;
    }

    private static void ComputeTemporalBase(Span<double> t, Game game,
        SabberStoneCore.Model.Entities.Controller ownCtrl, SabberStoneCore.Model.Entities.Controller oppCtrl,
        Dictionary<int, int> handEnterTurn, HashSet<int> mulliganKeptIds, IEnumerable<string> played,
        BrainOptions brain, AutoTemporalHistory? history = null)
    {
        var oppHand = oppCtrl.HandZone;
        int oppHeld2 = 0, oppHeld4 = 0, oppMull = 0, oppMaxAge = 0, oppSumAge = 0;
        for (int i = 0; i < oppHand.Count; i++)
        {
            int eid = oppHand.ReadSlot(i).Id;
            int enter = handEnterTurn.TryGetValue(eid, out int et) ? et : game.Turn;
            int age = Math.Max(0, game.Turn - enter);
            if (age >= 4) oppHeld2++;
            if (age >= 8) oppHeld4++;
            if (mulliganKeptIds.Contains(eid)) oppMull++;
            if (age > oppMaxAge) oppMaxAge = age;
            oppSumAge += age;
        }
        t[0] = oppHeld2 / 10.0;
        t[1] = oppHeld4 / 10.0;
        t[2] = oppMull / 4.0;
        t[3] = Math.Min(20, oppMaxAge) / 20.0;
        t[4] = oppHand.Count > 0 ? Math.Min(20.0, (double)oppSumAge / oppHand.Count) / 20.0 : 0.0;

        if (history is { } cached)
        {
            t[9] = Math.Min(10, cached.OppPlays) / 5.0;
            t[10] = Math.Min(10, cached.OwnPlays) / 5.0;
            t[11] = cached.MaxPosterior;
        }
        else
        {
            int minTurn = Math.Max(1, game.Turn - 2), oppPlays = 0, ownPlays = 0;
            foreach (var fact in game.HistoryFacts.Query.Plays())
                if (fact.Turn >= minTurn && fact.Turn < game.Turn)
                {
                    if (fact.ControllerId == oppCtrl.Id) oppPlays++;
                    else if (fact.ControllerId == ownCtrl.Id) ownPlays++;
                }
            t[9] = Math.Min(10, oppPlays) / 5.0;
            t[10] = Math.Min(10, ownPlays) / 5.0;
            t[11] = MaxDeckPosterior(oppCtrl.BaseClass, played, brain);
        }
    }

    private static double MaxDeckPosterior(CardClass opponentClass, IEnumerable<string> played, BrainOptions brain)
    {
        var post = DeckInference.Posterior(opponentClass, played, brain?.ExcludedDecks);
        double maxProb = 0.0;
        if (post != null)
            foreach (var kv in post)
                if (kv.Value > maxProb) maxProb = kv.Value;
        return maxProb;
    }

    private static double[] WithActionTemporal(
        double[] baseT12,
        FairBotState postState,
        double prevOwnHp,
        double prevOppHp,
        double prevOwnAtk,
        double prevOppAtk) =>
        WithActionTemporal(baseT12, postState.Facts, prevOwnHp, prevOppHp, prevOwnAtk, prevOppAtk);

    private static double[] WithActionTemporal(double[] baseT12, FairFacts f,
        double prevOwnHp, double prevOppHp, double prevOwnAtk, double prevOppAtk)
    {
        var t = (double[])baseT12.Clone();
        WithActionTemporal(t.AsSpan(), f, prevOwnHp, prevOppHp, prevOwnAtk, prevOppAtk);
        return t;
    }

    private static void WithActionTemporal(Span<double> t, FairFacts f,
        double prevOwnHp, double prevOppHp, double prevOwnAtk, double prevOppAtk)
    {
        double ownHp = (double)f.Own.Hero.Health + f.Own.Hero.Armor;
        double oppHp = (double)f.Opponent.Hero.Health + f.Opponent.Hero.Armor;
        double ownAtk = 0, oppAtk = 0;
        for (int i = 0; i < f.Own.Board.Count; i++) ownAtk += Math.Max(0, f.Own.Board[i].Attack);
        for (int i = 0; i < f.Opponent.Board.Count; i++) oppAtk += Math.Max(0, f.Opponent.Board[i].Attack);
        t[5] = Math.Clamp((ownHp - prevOwnHp) / 15.0, -3.0, 3.0);
        t[6] = Math.Clamp((oppHp - prevOppHp) / 15.0, -3.0, 3.0);
        t[7] = Math.Clamp((ownAtk - prevOwnAtk) / 15.0, -3.0, 3.0);
        t[8] = Math.Clamp((oppAtk - prevOppAtk) / 15.0, -3.0, 3.0);
    }

    private static MetaSample ExtractMetaSample(
        FairBotState state,
        IEnumerable<string> played,
        int seat,
        string ownDeckLabel,
        string oppDeckLabel,
        double replyScore = 0.0,
        double bestReplyScore = 0.0,
        int safeCount = 1,
        int chosenRank = 0,
        double[] temporal12 = null) =>
        ExtractMetaSample(state.Facts, played, seat, ownDeckLabel, oppDeckLabel,
            replyScore, bestReplyScore, safeCount, chosenRank, temporal12);

    private static MetaSample ExtractMetaSample(
        FairFacts f, IEnumerable<string> played, int seat, string ownDeckLabel, string oppDeckLabel,
        double replyScore = 0.0, double bestReplyScore = 0.0, int safeCount = 1,
        int chosenRank = 0, double[] temporal12 = null)
    {
        var own = f.Own;
        var enemy = f.Opponent;

        var denseSpan = new float[64];
        MetaSearchNet.FillDense64(own, enemy, f.Turn, own.Hand, denseSpan);
        var dense64 = new double[64];
        for (int i = 0; i < 64; i++) dense64[i] = denseSpan[i];
        Span<float> auraSpan = stackalloc float[4];
        MetaSearchNet.FillAura4(own, enemy, auraSpan);
        var aura4 = new double[4];
        for (int i = 0; i < 4; i++) aura4[i] = auraSpan[i];

        var handAtoms = new List<CardAtom>(own.Hand.Count);
        foreach (var c in own.Hand)
        {
            if (c.Unknown || string.IsNullOrEmpty(c.CardId)) continue;
            handAtoms.Add(BuildHandAtom(c, own.Mana));
        }

        var deckAtoms = f.OwnDeckKnowledge
            .Where(kv => kv.Value > 0)
            .OrderBy(kv => kv.Key, StringComparer.Ordinal)
            .Select(kv => new CountAtom(kv.Key, kv.Value))
            .ToArray();

        var ownBoardAtoms = BuildBoardAtoms(own);
        var enemyBoardAtoms = BuildBoardAtoms(enemy);
        var oppPlayedAtoms = (played ?? Enumerable.Empty<string>())
            .GroupBy(id => id, StringComparer.Ordinal)
            .OrderBy(g => g.Key, StringComparer.Ordinal)
            .Select(g => new CountAtom(g.Key, g.Count()))
            .ToArray();

        return new MetaSample(
            seat, ownDeckLabel, oppDeckLabel, f.Turn,
            dense64, handAtoms.ToArray(), ownBoardAtoms, enemyBoardAtoms,
            deckAtoms, oppPlayedAtoms, replyScore, bestReplyScore, safeCount, chosenRank,
            temporal12, Aura4: aura4)
        {
            GlobalRules12 = MetaSearchNet.BuildGlobalRules20(own, enemy),
            OwnEffects = MetaSearchNet.BuildEffectAtoms(own),
            EnemyEffects = MetaSearchNet.BuildEffectAtoms(enemy),
        };
    }

    private static PlayerTask MetaMulliganTask(Game game, int actor, ImportedDeck deck, MetaSearchEnsemble metaEns, UniStoneEnsemble uniEns, int seed, List<PlayerTask> legal, Func<string, bool, double> mullBonus = null)
    {
        var ctrl = Seat(game, actor);
        var offered = ctrl.Choice.Choices.Select(id =>
            new MulliganCard(id, game.IdEntityDic[id].Card.Id, game.IdEntityDic[id].Card.Cost)).ToArray();
        bool hasCoin = game.FirstPlayer != ctrl;
        var deckIds = deck.Main.Select(c => c.Id).ToArray();
        int mullSeed = unchecked(seed * 131 + actor);
        var keeps = uniEns != null
            ? uniEns.ChooseMulligan(offered, hasCoin, deckIds, deck.Hero.Class, ctrl.Opponent.BaseClass, mullSeed, 16, mullBonus)
            : metaEns.ChooseMulligan(offered, hasCoin, deckIds, deck.Hero.Class, ctrl.Opponent.BaseClass, mullSeed, 16, mullBonus);
        var sorted = keeps.Order().ToArray();
        return legal.OfType<ChooseTask>().Single(t => t.Choices.SequenceEqual(sorted));
    }

    private sealed record MetaPlaySettings(
        MetaSearchEnsemble MetaEns,
        double HMix,
        double NnScale,
        string ReplyMode,
        bool UseMulligan,
        MetaTransformerEnsemble TfEns,
        double TfBlend,
        Budget Budget,
        LlmPlanBundle LlmBundle,
        IsMctsConfig MctsCfg,
        ActionDeltaEnsemble DeltaEns = null,
        UniStoneEnsemble UniEns = null);

    private static MetaGame MetaPlayMatch(
        ImportedDeck deck1,
        ImportedDeck deck2,
        int seed,
        ExperimentMeta meta,
        MetaPlaySettings p1Settings,
        MetaPlaySettings p2Settings,
        double epsilon,
        double mullEps,
        bool logSamples,
        bool mctsLog,
        BrainOptions brain,
        Func<Game, int, List<PlayerTask>, PlayerTask> selectAction = null,
        int externalSeat = 0,
        Action<Game, List<PlayerTask>, PlayerTask> observeDecision = null,
        Action<Game> beforeDecision = null,
        Action<Game> afterTask = null,
        Action<IReadOnlyList<KeyValuePair<BotAction, double>>> observeCandidates = null,
        bool allowSearchFallback = true,
        Game singleDecisionGame = null,
        Func<FairBotState, string[], double[]> finalistTemporal = null,
        Game initialGame = null,
        Action<Game, List<PlayerTask>, PlayerTask> applyTask = null,
        Func<Game, List<PlayerTask>, bool> stopBeforeDecision = null,
        Func<Game, List<PlayerTask>, PlayerTask> overrideTask = null,
        Action<Game> beforeLegal = null)
    {
        // Note: CreateGame puts deckA as Player1 when seat==1 and deckB as Player1 when seat==2.
        var game = singleDecisionGame ?? initialGame ?? CreateGame(deck1, deck2, 1, seed, meta);
        var pilot1 = BuildCleanGolden(deck1, brain, p1Settings?.Budget);
        var pilot2 = BuildCleanGolden(deck2, brain, p2Settings?.Budget);
        int idx1 = 0, idx2 = 0;
        var rng = new Random(Salt(seed, p1Settings != null && p2Settings == null ? 1 : 2, 239));
        var samples = logSamples ? new List<MetaSample>() : null;
        int dec1 = 0, dec2 = 0, exp1 = 0, exp2 = 0;
        bool initializedHands = false;
        bool loggedTurn0 = false;
        var handEnterTurn = new Dictionary<int, int>();
        var mulliganKeptIds = new HashSet<int>();
        var lastTrackedTurn = new int[3];
        var prevOwnHp = new double[3];
        var prevOppHp = new double[3];
        var prevOwnAtk = new double[3];
        var prevOppAtk = new double[3];
        var curOwnHp = new double[3];
        var curOppHp = new double[3];
        var curOwnAtk = new double[3];
        var curOppAtk = new double[3];

        string[] currentPublicOwn = Array.Empty<string>();
        var p1Hooks = p1Settings?.MetaEns?.CreateHooks(p1Settings.HMix, p1Settings.NnScale, p1Settings.ReplyMode, () => currentPublicOwn)
            ?? p1Settings?.UniEns?.CreateHooks(p1Settings.HMix, p1Settings.NnScale, p1Settings.ReplyMode, () => currentPublicOwn);
        var p2Hooks = p2Settings?.MetaEns?.CreateHooks(p2Settings.HMix, p2Settings.NnScale, p2Settings.ReplyMode, () => currentPublicOwn)
            ?? p2Settings?.UniEns?.CreateHooks(p2Settings.HMix, p2Settings.NnScale, p2Settings.ReplyMode, () => currentPublicOwn);

        PlayerTask PlanIsMcts(int actor, ImportedDeck activeDeck, ImportedDeck otherDeck,
            GoldenPilot pilot, List<PlayerTask> legal, MetaPlaySettings settings, ref int decisionIndex)
        {
            bool isP1 = actor == 1;
            int turn = game.Turn, index = decisionIndex;
            int artificialSeed = unchecked((isP1 ? 991 : 997) * turn + index * (isP1 ? 37 : 31) + seed);
            var style = LabDeckStyles.StyleFor(LabArchetype(activeDeck));
            IsMctsResult result = null;
            FairBotState rootView = null;
            GoldenPublicInputs inputs = null;
            double[] temporal = null;
            var mctsCfg = settings.MctsCfg;

            PilotDecision Decide(FairBotState view)
            {
                rootView = view;
                // The fair-view factory projects these plays, including unrevealed secrets.
                inputs = pilot.PublicInputs;
                var context = new GoldenContext(turn, index, artificialSeed, pilot.Profile, inputs);
                if (settings.TfEns != null || settings.UniEns != null || logSamples)
                {
                    var own = Seat(game, actor);
                    temporal = ComputeTemporalBase(game, own, own.Opponent, handEnterTurn,
                        mulliganKeptIds, inputs?.OpponentPlayed, brain);
                }
                result = IsMctsPlanner.PlanTurn(view, pilot, context, mctsCfg, settings.TfEns, settings.TfBlend, temporal,
                    policyPriorHook: settings.DeltaEns != null
                        ? (st, acts) => settings.DeltaEns.ScoreActions(st, acts, inputs?.OpponentPlayed)
                        : settings.UniEns == null ? null : (st, acts) => settings.UniEns.ScoreActions(st, acts, inputs?.OpponentPlayed),
                    uniEns: settings.UniEns);
                return new PilotDecision
                {
                    Action = result.BestAction,
                    Value = result.RootRawScore,
                    Nodes = result.Simulations,
                    Depth = result.BestLine.Count,
                    Stop = result.LethalFound ? SearchStop.Terminal
                        : result.Simulations == 0 ? SearchStop.Forced
                        : result.Simulations < mctsCfg.Sims ? SearchStop.Clock : SearchStop.Nodes,
                    Candidates = result.Candidates
                };
            }

            var decision = BotDriver.Decide(game, actor, style, Decide, ref decisionIndex, pilot.Options, legal,
                allowFallback: allowSearchFallback);
            if (decision.Trace.Kind == "search") observeCandidates?.Invoke(decision.Trace.PilotDecision.Candidates);
            if (decision.Trace.Kind != "search" || result == null)
                return decision.Task;

            if (result.Simulations > 0)
            {
                if (isP1) dec1++; else dec2++;
            }
            if (logSamples && result.EndSample is { } eotSample)
            {
                var sampleTemporal = WithActionTemporal(temporal, eotSample.State, prevOwnHp[actor],
                    prevOppHp[actor], prevOwnAtk[actor], prevOppAtk[actor]);
                samples.Add(ExtractMetaSample(eotSample.State, inputs?.OpponentPlayed, actor,
                    activeDeck.Label, otherDeck.Label, eotSample.ReplyScore, eotSample.ReplyScore,
                    temporal12: sampleTemporal));
            }
            if (logSamples && mctsLog)
            {
                // The policy actions are legal at the root, not at the selected end of turn.
                var rootTemporal = WithActionTemporal(temporal, rootView, prevOwnHp[actor],
                    prevOppHp[actor], prevOwnAtk[actor], prevOppAtk[actor]);
                double replyScore = result.EndSample?.ReplyScore ?? result.RootRawScore;
                var policySample = ExtractMetaSample(rootView, inputs?.OpponentPlayed, actor, activeDeck.Label,
                    otherDeck.Label, replyScore, replyScore, temporal12: rootTemporal);
                policySample.IsRoot = true;
                policySample.MctsRootValue = result.RootNormValue;
                policySample.MctsPolicy = result.RootPolicy.Take(16).ToArray();
                samples.Add(policySample);
            }
            return decision.Task;
        }

        for (int step = 0; game.State != State.COMPLETE; step++)
        {
            if (!initializedHands && game.Step != Step.BEGIN_MULLIGAN)
            {
                initializedHands = true;
                bool resumed = initialGame != null && game.Turn > 1;
                foreach (int seatNum in new[] { 1, 2 })
                {
                    foreach (var c in Seat(game, seatNum).HandZone)
                    {
                        handEnterTurn[c.Id] = resumed ? game.Turn : 0;
                        if (!resumed) mulliganKeptIds.Add(c.Id);
                    }
                }
            }
            if (initializedHands)
            {
                foreach (int seatNum in new[] { 1, 2 })
                    foreach (var c in Seat(game, seatNum).HandZone)
                        if (!handEnterTurn.ContainsKey(c.Id))
                            handEnterTurn[c.Id] = game.Turn;
            }

            if (logSamples && !loggedTurn0 && game.Step != Step.BEGIN_MULLIGAN)
            {
                loggedTurn0 = true;
                foreach (int seatNum in new[] { 1, 2 })
                {
                    var ctrl = Seat(game, seatNum);
                    var opp = ctrl.Opponent;
                    var handCards = ctrl.HandZone
                        .Where(c => !string.IsNullOrEmpty(c.Card?.Id))
                        .Select(c => (c.Card.Id, c.Cost))
                        .ToList();
                    var deckCounts = new Dictionary<string, int>(StringComparer.Ordinal);
                    foreach (var d in ctrl.DeckZone)
                    {
                        if (!string.IsNullOrEmpty(d.Card?.Id))
                            deckCounts[d.Card.Id] = deckCounts.GetValueOrDefault(d.Card.Id) + 1;
                    }
                    samples.Add(MetaSearchEnsemble.BuildTurn0MetaSample(
                        seatNum,
                        seatNum == 1 ? deck1.Label : deck2.Label,
                        seatNum == 1 ? deck2.Label : deck1.Label,
                        seatNum == 2,
                        ctrl.BaseClass,
                        opp.BaseClass,
                        handCards,
                        deckCounts,
                        opp.HandZone.Count,
                        opp.DeckZone.Count));
                }
            }

            beforeLegal?.Invoke(game);
            var legal = Legal(game, step);
            int actor = legal[0].Controller.PlayerId;
            bool isP1 = actor == 1;
            var activeDeck = isP1 ? deck1 : deck2;
            var otherDeck = isP1 ? deck2 : deck1;
            var activePilot = isP1 ? pilot1 : pilot2;
            var settings = isP1 ? p1Settings : p2Settings;
            beforeDecision?.Invoke(game);
            if (stopBeforeDecision?.Invoke(game, legal) == true) break;

            if (overrideTask?.Invoke(game, legal) is { } forcedTask)
            {
                if (applyTask == null) Apply(game, forcedTask);
                else applyTask(game, legal, forcedTask);
                afterTask?.Invoke(game);
                continue;
            }

            if (actor == externalSeat)
            {
                var externalTask = selectAction(game, actor, legal);
                observeDecision?.Invoke(game, legal, externalTask);
                if (applyTask == null) Apply(game, externalTask);
                else applyTask(game, legal, externalTask);
                afterTask?.Invoke(game);
                continue;
            }

            PlayerTask task;
            if (game.Step == Step.BEGIN_MULLIGAN)
            {
                var actorPlan = settings?.LlmBundle?.ForDeck(activeDeck.Label);
                var metaEns = settings?.MetaEns;
                bool useMetaMull = (metaEns != null || settings?.UniEns != null) && settings.UseMulligan;
                var baseTask = useMetaMull
                    ? MetaMulliganTask(game, actor, activeDeck, metaEns, settings.UniEns, seed, legal, actorPlan != null ? actorPlan.MulliganBonus : null)
                    : GoldenMulliganTask(game, actor, activeDeck, activePilot, legal);
                task = baseTask;
                if (mullEps > 0 && rng.NextDouble() < mullEps && legal.Count > 1)
                {
                    var ctrl = Seat(game, actor);
                    var questIds = ctrl.Choice.Choices
                        .Where(id => QuestValue.IsQuest(game.IdEntityDic[id].Card.Id))
                        .ToArray();
                    var alts = legal.OfType<ChooseTask>()
                        .Where(t => !ReferenceEquals(t, baseTask) && questIds.All(q => t.Choices.Contains(q)))
                        .ToArray();
                    if (alts.Length > 0) task = alts[rng.Next(alts.Length)];
                }
            }
            else if (legal.Count == 1)
            {
                task = legal[0];
            }
            else
            {
                int turn = game.Turn;
                int index = isP1 ? idx1 : idx2;
                bool useIsMcts = settings?.MctsCfg != null;
                var hooks = isP1 ? p1Hooks : p2Hooks;
                var tfEns = settings?.TfEns;
                var uniEns = settings?.UniEns;
                var ownCtrl = Seat(game, actor);
                var oppCtrl = ownCtrl.Opponent;
                double ownHpNow = (double)ownCtrl.Hero.Health + ownCtrl.Hero.Armor;
                double oppHpNow = (double)oppCtrl.Hero.Health + oppCtrl.Hero.Armor;
                double ownAtkNow = ownCtrl.BoardZone.Where(m => !m.IsDead && !m.Untouchable).Sum(m => (double)Math.Max(0, m.AttackDamage));
                double oppAtkNow = oppCtrl.BoardZone.Where(m => !m.IsDead && !m.Untouchable).Sum(m => (double)Math.Max(0, m.AttackDamage));
                if (turn != lastTrackedTurn[actor])
                {
                    if (lastTrackedTurn[actor] != 0)
                    {
                        prevOwnHp[actor] = curOwnHp[actor];
                        prevOppHp[actor] = curOppHp[actor];
                        prevOwnAtk[actor] = curOwnAtk[actor];
                        prevOppAtk[actor] = curOppAtk[actor];
                    }
                    else
                    {
                        prevOwnHp[actor] = ownHpNow;
                        prevOppHp[actor] = oppHpNow;
                        prevOwnAtk[actor] = ownAtkNow;
                        prevOppAtk[actor] = oppAtkNow;
                    }
                    curOwnHp[actor] = ownHpNow;
                    curOppHp[actor] = oppHpNow;
                    curOwnAtk[actor] = ownAtkNow;
                    curOppAtk[actor] = oppAtkNow;
                    lastTrackedTurn[actor] = turn;
                }

                if (hooks.HasValue && string.Equals(settings.ReplyMode, "sym", StringComparison.OrdinalIgnoreCase))
                    currentPublicOwn = ExtractPublicPlays(game, ownCtrl.Id);
                else
                    currentPublicOwn = Array.Empty<string>();

                var deckPlan = settings?.LlmBundle?.ForDeck(activeDeck.Label);
                if (settings != null)
                {
                    if (hooks.HasValue && deckPlan != null)
                        DeckPlanEvaluator.NeuralSearchOverride = (own, enemy, trn, dk, hnd, oppPl, hVal, rev) =>
                            hooks.Value.SearchHook(own, enemy, trn, dk, hnd, oppPl, hVal, rev) + deckPlan.ScoreState(own, enemy, trn, dk, hnd);
                    else if (hooks.HasValue)
                        DeckPlanEvaluator.NeuralSearchOverride = hooks.Value.SearchHook;
                    else if (deckPlan != null)
                        DeckPlanEvaluator.NeuralSearchOverride = (own, enemy, trn, dk, hnd, oppPl, hVal, rev) =>
                            hVal + deckPlan.ScoreState(own, enemy, trn, dk, hnd);

                    ReplyModel.NeuralReplyPolicyEval = hooks?.ReplyHook;
                    DeckPlanEvaluator.LlmDiscoverOverride = deckPlan != null ? deckPlan.ScoreDiscover : null;
                }

                if (!useIsMcts && (logSamples || epsilon > 0 || tfEns != null || uniEns != null))
                {
                    double pOwnHp = prevOwnHp[actor], pOppHp = prevOppHp[actor], pOwnAtk = prevOwnAtk[actor], pOppAtk = prevOppAtk[actor];
                    TurnPlannerJob.FinalistSelector = (root, candidates, played) =>
                    {
                        var ranked = TurnLine.Rank(candidates).ToList();
                        if (ranked.Count == 0) return null;
                        var goldenBest = ranked[0];
                        if (goldenBest.Value >= 999000 || goldenBest.Survival.HasValue) return goldenBest;
                        var safe = ranked.Where(n => !n.Survival.HasValue && Math.Abs(n.Value) < 999000 && n.State != null).ToList();
                        if (safe.Count == 0) return goldenBest;

                        if (isP1) dec1++; else dec2++;
                        double bestReply = safe[0].Value;
                        int chosenIdx = 0;
                        MetaSample[] built = null;
                        var baseT12 = ComputeTemporalBase(game, ownCtrl, oppCtrl, handEnterTurn, mulliganKeptIds, played, brain);

                        if ((tfEns != null || uniEns != null) && safe.Count > 1)
                        {
                            built = new MetaSample[safe.Count];
                            double bestSc = double.NegativeInfinity;
                            for (int i = 0; i < safe.Count; i++)
                            {
                                var t12 = finalistTemporal?.Invoke(safe[i].State, played as string[] ?? played?.ToArray()) ??
                                    WithActionTemporal(baseT12, safe[i].State, pOwnHp, pOppHp, pOwnAtk, pOppAtk);
                                built[i] = ExtractMetaSample(safe[i].State, played, actor, activeDeck.Label, otherDeck.Label,
                                    safe[i].Value, bestReply, safe.Count, i, t12);
                                double sc = tfEns?.Score(built[i], settings.TfBlend) ?? uniEns.ScoreFinalist(built[i], settings.TfBlend);
                                if (sc > bestSc) { bestSc = sc; chosenIdx = i; }
                            }
                        }

                        if (epsilon > 0 && safe.Count > 1 && rng.NextDouble() < epsilon)
                        {
                            int other = rng.Next(safe.Count - 1);
                            chosenIdx = other >= chosenIdx ? other + 1 : other;
                            if (isP1) exp1++; else exp2++;
                        }
                        if (logSamples)
                        {
                            var s = built != null
                                ? built[chosenIdx]
                                : ExtractMetaSample(safe[chosenIdx].State, played, actor, activeDeck.Label, otherDeck.Label,
                                    safe[chosenIdx].Value, bestReply, safe.Count, chosenIdx,
                                    WithActionTemporal(baseT12, safe[chosenIdx].State, pOwnHp, pOppHp, pOwnAtk, pOppAtk));
                            samples.Add(s);
                        }
                        return safe[chosenIdx];
                    };
                }

                try
                {
                    int salt = isP1 ? 991 : 997;
                    if (useIsMcts)
                    {
                        ref int decisionIndex = ref (isP1 ? ref idx1 : ref idx2);
                        task = PlanIsMcts(actor, activeDeck, otherDeck, activePilot, legal, settings, ref decisionIndex);
                    }
                    else
                    {
                        ref int decisionIndex = ref (isP1 ? ref idx1 : ref idx2);
                        var decision = BotDriver.Decide(game, actor, LabDeckStyles.StyleFor(LabArchetype(activeDeck)),
                            view => activePilot.DecidePilot(view, new GoldenContext(turn, index,
                                unchecked(salt * turn + index * (isP1 ? 37 : 31) + seed), activePilot.Profile)),
                            ref decisionIndex, activePilot.Options, legal, allowFallback: allowSearchFallback);
                        task = decision.Task;
                        if (decision.Trace.Kind == "search") observeCandidates?.Invoke(decision.Trace.PilotDecision.Candidates);
                    }
                }
                finally
                {
                    DeckPlanEvaluator.NeuralSearchOverride = null;
                    DeckPlanEvaluator.LlmDiscoverOverride = null;
                    ReplyModel.NeuralReplyPolicyEval = null;
                    TurnPlannerJob.FinalistSelector = null;
                }
            }
            observeDecision?.Invoke(game, legal, task);
            if (singleDecisionGame != null) break;
            if (applyTask == null) Apply(game, task);
            else applyTask(game, legal, task);
            afterTask?.Invoke(game);
        }

        return new MetaGame(seed, deck1.Label, deck2.Label, Winner(game), game.Turn,
            dec1, dec2, exp1, exp2, samples != null ? samples.ToArray() : []);
    }

    private static MetaPlaySettings ReadMetaPlaySettings(Dictionary<string, string> options,
        bool opponent, bool logSamples, BrainOptions brain, string defaultBudget = "golden")
    {
        string prefix = opponent ? "opp_" : "";
        string Opt(string key, string fallback = "") => options.GetValueOrDefault(prefix + key, fallback);
        int IntOpt(string key, int fallback) => options.TryGetValue(prefix + key, out var value)
            ? int.Parse(value, CultureInfo.InvariantCulture) : fallback;
        double DoubleOpt(string key, double fallback) => options.TryGetValue(prefix + key, out var value)
            ? double.Parse(value, CultureInfo.InvariantCulture) : fallback;

        string metaSpec = Opt(opponent ? "meta_spec" : "meta");
        string tfSpec = Opt("tf");
        string uniSpec = Opt("unistone");
        string llmPlanPath = Opt("llm_plan");
        string priorSpec = Opt("mcts_prior");
        IsMctsConfig mctsCfg = null;
        if (string.Equals(Opt("search", "beam"), "ismcts", StringComparison.OrdinalIgnoreCase))
        {
            mctsCfg = new IsMctsConfig { FastLeaf = Opt("mcts_fast", "1") == "1" };
            mctsCfg.Sims = IntOpt("mcts_sims", mctsCfg.Sims);
            mctsCfg.CPuct = DoubleOpt("mcts_cpuct", mctsCfg.CPuct);
            mctsCfg.MaxMs = IntOpt("mcts_ms", mctsCfg.MaxMs);
            mctsCfg.FinalistTopK = IntOpt("mcts_topk", mctsCfg.FinalistTopK);
            mctsCfg.FinalistReplyK = IntOpt("mcts_reply_k", mctsCfg.FinalistReplyK);
            mctsCfg.FinalistReplyR = IntOpt("mcts_reply_r", mctsCfg.FinalistReplyR);
            mctsCfg.ReplyK = IntOpt("mcts_reply_k", mctsCfg.ReplyK);
            mctsCfg.ReplyR = IntOpt("mcts_reply_r", mctsCfg.ReplyR);
            mctsCfg.ExpectWinProb = string.Equals(Opt("mcts_ev", "logit"), "prob", StringComparison.OrdinalIgnoreCase);
            mctsCfg.CaptureSample = logSamples || mctsCfg.FastLeaf;
        }

        return new MetaPlaySettings(
            string.IsNullOrWhiteSpace(metaSpec) ? null : MetaSearchEnsemble.Load(metaSpec),
            DoubleOpt("hmix", 0.5), DoubleOpt("nscale", 45.0), Opt("sreply", "sym"), Opt("mull", "0") == "1",
            string.IsNullOrWhiteSpace(tfSpec) ? null : MetaTransformerEnsemble.Load(tfSpec),
            DoubleOpt("tf_blend", 0.6), ResolveSearchBudget(Opt("budget", defaultBudget), brain),
            string.IsNullOrWhiteSpace(llmPlanPath) ? null : LlmPlanBundle.Load(llmPlanPath),
            mctsCfg, string.IsNullOrWhiteSpace(priorSpec) ? null : ActionDeltaEnsemble.Load(priorSpec),
            string.IsNullOrWhiteSpace(uniSpec) ? null : UniStoneEnsemble.Load(uniSpec));
    }

    public static int MetaPlay(string[] args)
    {
        if (args.Length < 4 || !int.TryParse(args[0], out int first) || !int.TryParse(args[1], out int count)
            || !double.TryParse(args[2], CultureInfo.InvariantCulture, out double epsilon))
        {
            Console.Error.WriteLine("Usage: Experiment meta-play <first-seed> <seeds> <eps> <out.jsonl> [decks=...] [floor=0.15] [log=1] [meta=PATH] [unistone=PATH] [opp_unistone=PATH] [hmix=0.5] [nscale=45] [sreply=sym|minimax|off] [opp_meta=0|1] [primary=-1] [budget=golden|dedupe|medium|deep] [search=beam|ismcts] [mcts_sims=256] [mcts_cpuct=1.4] [mcts_ms=0] [mcts_fast=1] [mcts_log=0] [mcts_ev=logit|prob] [mcts_prior=PATH] [mcts_topk=6] [mcts_reply_k=N] [mcts_reply_r=N] [opp_meta_spec=PATH] [opp_search=beam|ismcts] [opp_mcts_ev=logit|prob] [opp_mcts_prior=PATH] [opp_budget=...] [opp_tf=PATH] [opp_llm_plan=PATH]");
            return 2;
        }

        var meta = ExperimentMeta.Load("black-empire");
        var options = args.Skip(4).Select(a => a.Split('=', 2)).Where(p => p.Length == 2).ToDictionary(p => p[0], p => p[1]);
        string decksFile = options.GetValueOrDefault("decks", "standard-decks-top50.json");
        var decks = LabReadDecks("all", meta, decksFile);
        InstallPool(decks);

        double floor = options.TryGetValue("floor", out var fTxt) ? double.Parse(fTxt, CultureInfo.InvariantCulture) : 0.15;
        bool logSamples = options.GetValueOrDefault("log", "1") == "1";
        bool mctsLog = options.GetValueOrDefault("mcts_log", "0") == "1";
        bool oppMeta = options.GetValueOrDefault("opp_meta", "0") == "1";
        double mullEps = options.TryGetValue("mull_eps", out var meTxt) ? double.Parse(meTxt, CultureInfo.InvariantCulture) : 0.0;
        int primaryIdx = options.TryGetValue("primary", out var pTxt) ? int.Parse(pTxt) : -1;
        var brain = new BrainOptions(replyPrior: ReplyPrior.Inferred, inferenceFloor: floor,
            excludedDecks: LocalDecks.PlayerCoreStarterDecks.Select(d => d.Id));
        bool arena = options.GetValueOrDefault("arena", "0") == "1" || new[] { "opp_meta_spec", "opp_unistone", "opp_search", "opp_budget", "opp_tf", "opp_llm_plan" }
            .Any(options.ContainsKey);

        var candidate = ReadMetaPlaySettings(options, opponent: false, logSamples, brain);
        if (!arena && candidate.MetaEns == null && candidate.UniEns == null && candidate.LlmBundle == null && candidate.MctsCfg == null)
            candidate = null;
        var arenaOpponent = arena ? ReadMetaPlaySettings(options, opponent: true, logSamples, brain) : null;

        var timer = Stopwatch.StartNew();
        using var output = new StreamWriter(args[3], append: false) { AutoFlush = false };
        int nDecks = decks.Length;

        void PlayPaired(int seed, ImportedDeck primaryDeck, ImportedDeck opponentDeck)
        {
            foreach (int seat in new[] { 1, 2 })
            {
                var d1 = seat == 1 ? primaryDeck : opponentDeck;
                var d2 = seat == 1 ? opponentDeck : primaryDeck;
                var p1Settings = seat == 1 ? candidate : arenaOpponent;
                var p2Settings = seat == 1 ? arenaOpponent : candidate;
                try
                {
                    var gm = MetaPlayMatch(d1, d2, seed, meta, p1Settings, p2Settings,
                        epsilon, mullEps, logSamples, mctsLog, brain);
                    if (logSamples)
                        output.WriteLine(JsonSerializer.Serialize(new
                        {
                            Seed = seed, Seat = seat, Primary = primaryDeck.Label, Opponent = opponentDeck.Label,
                            gm.Winner, gm.Turns, gm.Samples
                        }));
                    else
                        output.WriteLine(JsonSerializer.Serialize(new
                        {
                            Seed = seed, Seat = seat, Primary = primaryDeck.Label, Opponent = opponentDeck.Label,
                            gm.Winner, gm.Turns
                        }));
                }
                catch (Exception ex) when (ex is not OutOfMemoryException)
                {
                    Console.Error.WriteLine($"seed {seed} seat {seat}: {ex.GetType().Name}: {ex.Message}");
                    output.WriteLine(JsonSerializer.Serialize(new
                    {
                        Seed = seed, Seat = seat, Primary = primaryDeck.Label, Opponent = opponentDeck.Label,
                        Winner = -1, Turns = 0
                    }));
                }
            }
        }

        for (int seed = first; seed < first + count; seed++)
        {
            if (primaryIdx >= 0)
            {
                var primaryDeck = decks[primaryIdx];
                var oppPool = decks.Where(d => d != primaryDeck).ToArray();
                var opponent = oppPool[Math.Abs(seed) % oppPool.Length];

                PlayPaired(seed, primaryDeck, opponent);
            }
            else
            {
                int i = ((seed % nDecks) + nDecks) % nDecks;
                int offset = (((seed / nDecks) * 7 + seed * 3) % (nDecks - 1) + (nDecks - 1)) % (nDecks - 1);
                int j = (i + 1 + offset) % nDecks;
                var deckA = decks[i];
                var deckB = decks[j];

                if (arena)
                {
                    PlayPaired(seed, deckA, deckB);
                    output.Flush();
                    continue;
                }

                // Test each deck on both sides of the existing first-seat policy matchup.
                foreach (var (d1, d2) in new[] { (deckA, deckB), (deckB, deckA) })
                {
                    try
                    {
                        var gm = MetaPlayMatch(d1, d2, seed, meta, candidate, oppMeta ? candidate : null,
                            epsilon, mullEps, logSamples, mctsLog, brain);
                        output.WriteLine(JsonSerializer.Serialize(gm));
                    }
                    catch (Exception ex) when (ex is not OutOfMemoryException)
                    {
                        Console.Error.WriteLine($"seed {seed} {d1.Label} vs {d2.Label}: {ex.GetType().Name}: {ex.Message}");
                        output.WriteLine(JsonSerializer.Serialize(new MetaGame(seed, d1.Label, d2.Label, -1, 0, 0, 0, 0, 0, [])));
                    }
                }
            }
            output.Flush();
        }

        Console.WriteLine(JsonSerializer.Serialize(new
        {
            Games = count * 2,
            Seconds = Math.Round(timer.Elapsed.TotalSeconds, 2)
        }));
        return 0;
    }
}
