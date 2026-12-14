using SabberStoneCore.Enums;
using SabberStoneCore.Model;
using SabberStoneCore.Tasks.PlayerTasks;

internal static partial class TurnValueExperiment
{
    private sealed record AutoTruncOppContext(ExperimentMeta Meta, BrainOptions Brain, MetaPlaySettings OppSettings)
    {
        public static AutoTruncOppContext Create(AutoSearchOptions search, Dictionary<string, string> options, AutoRun run) =>
            search.ReplyMode != "trunc_crn" || search.TruncOpp == "self" ? null :
                new(run.Meta, run.Brain, CreateTruncOppSettings(search.TruncOpp, search.TruncOppBudget, options, run.Brain));
    }

    private static void PlayTruncatedRollout(Game game, AutoMatchTrace trace, int seed, int rootTurn, int plies,
        IAutoStoneEvaluator model, AutoSearchOptions search, double temperature,
        ImportedDeck deck1, ImportedDeck deck2, ExperimentMeta meta = null, BrainOptions brain = null,
        MetaPlaySettings p1 = null, MetaPlaySettings p2 = null,
        AutoV63Context v63 = null)
    {
        if (game.State == State.COMPLETE) return;
        long stopTurn = (long)rootTurn + 1 + plies;
        int steps = 0;
        AutoStoneSeatPolicy Policy(int seat, ImportedDeck deck) =>
            new(model, seed, seat, deck, temperature, 0, search, trace, 0, 4, v63);
        AutoStoneSeatPolicy[] policies = [null, p1 == null ? Policy(1, deck1) : null, p2 == null ? Policy(2, deck2) : null];
        int externalSeat = (p1 == null) == (p2 == null) ? 0 : p1 == null ? 1 : 2;
        SrbPlayMatch(meta, brain, game, trace, seed, deck1, deck2, p1, p2, externalSeat,
            (live, actor, legal) => policies[actor].Choose(live, legal, false),
            (live, legal, task) => ComboApply(live, trace, legal, task),
            stopAtBoundary: live => live.Turn >= stopTurn || steps++ >= 160);
    }

    private static Game TruncatedFairWorld(FairBotState view, ImportedDeck ownDeck, int seat, int seed)
    {
        var game = World(view, ownDeck, null, seat, seed, prior: "pool");
        var opponent = Seat(game, 3 - seat);
        if (opponent.Choice?.Choices.Any(id => !game.IdEntityDic.TryGetValue(id, out _)) == true)
            throw new NotSupportedException("Private historical choice offers are unavailable in a fair view.");
        game.Reseed(Salt(seed, 9973, 1));
        return game;
    }

    private static void PlayTruncatedFairRollout(Game game, AutoMatchTrace trace, int seed, int rootTurn, int plies,
        IAutoStoneEvaluator model, AutoSearchOptions search, double temperature, int seat, ImportedDeck deck,
        AutoTruncOppContext opponent)
    {
        var sampledDeck = opponent?.OppSettings == null ? null : SampledRolloutDeck(game, 3 - seat);
        PlayTruncatedRollout(game, trace, seed, rootTurn, plies, model, search, temperature,
            seat == 1 ? deck : sampledDeck, seat == 2 ? deck : sampledDeck, opponent?.Meta, opponent?.Brain,
            seat == 1 ? null : opponent?.OppSettings, seat == 2 ? null : opponent?.OppSettings);
    }

    private sealed class TruncatedLeaves(double[] outcomes, string evaluation = "v")
    {
        private readonly List<(int Index, AutoState State, AutoEvent[] History)> pending = [];

        public void Add(int index, Game game, AutoMatchTrace trace, int seat, Func<double> staticLogit = null)
        {
            if (game.State == State.COMPLETE)
            {
                double outcome = SrbOutcome(Winner(game), seat);
                outcomes[index] = evaluation == "v_logit" ? 12 * outcome - 6 : outcome;
            }
            else if (evaluation == "v63_static")
                outcomes[index] = ScoreToProb(staticLogit());
            else
            {
                var (state, history) = SrbEncode(game, trace, seat);
                pending.Add((index, state, history));
            }
        }

        public void Evaluate(IAutoStoneEvaluator model)
        {
            if (pending.Count == 0) return;
            var values = model.EvaluateValues(pending.Select(item => item.State).ToArray(),
                pending.Select(item => item.History).ToArray());
            for (int i = 0; i < pending.Count; i++)
                outcomes[pending[i].Index] = evaluation == "v_logit"
                    ? Math.Clamp(values[i], -6, 6) : ScoreToProb(values[i]);
        }
    }

    private sealed partial class AutoStoneSeatPolicy
    {
        public static void VerifyTruncatedCrn(Game original, ImportedDeck deck1, ImportedDeck deck2, BrainOptions brain)
        {
            var budget = ResolveSearchBudget("trunc_fast", brain);
            if (budget.TurnNodes != 1200 || budget.PlanNodes != 300 || budget.LethalNodes != 60 ||
                budget.ReplyK != 2 || budget.ReplyL != 1 || budget.ReplyR != 24 || budget.OwnBeamWidth != 4 ||
                !budget.Dedupe || budget.TurnSearchSeconds != 0.6 || budget.TurnWallSeconds != 1.0 || budget.Brain != brain)
                throw new InvalidOperationException("Unexpected trunc_fast budget.");

            var game = original.CloneExact(history: true);
            var trace = new AutoMatchTrace(17, deck1, deck2, brain, false, false);
            PlayerTask[] legal;
            int power;
            do
            {
                trace.BeforeDecision(game);
                legal = Legal(game, 0).ToArray();
                power = Array.FindIndex(legal, task => task.PlayerTaskType == PlayerTaskType.HERO_POWER);
                if (power < 0) ComboApply(game, trace, legal.ToList(), legal.Single(task => task.PlayerTaskType == PlayerTaskType.END_TURN));
            } while (power < 0 && game.Turn <= 8);
            if (power < 0) throw new InvalidOperationException("Expected a legal hero power for the rollout fixture.");

            int seat = game.CurrentPlayer.PlayerId, rootTurn = game.Turn;
            var own = seat == 1 ? deck1 : deck2;
            PlayerTask[] actions = [legal.Single(task => task.PlayerTaskType == PlayerTaskType.END_TURN), legal[power]];
            var search = AutoSearch(new Dictionary<string, string>
            {
                ["reply_mode"] = "trunc_crn", ["rollout_k"] = "2", ["trunc_worlds"] = "2"
            });
            if (search.TruncLethalK != 0 || search.TruncOpp != "self" ||
                search.TruncOppBudget != "trunc_fast" || search.TruncMargin != 0)
                throw new InvalidOperationException("Unexpected trunc_crn defaults.");
            var custom = AutoSearch(new Dictionary<string, string>
            {
                ["reply_mode"] = "trunc_crn", ["trunc_lethal_k"] = "65535", ["trunc_opp"] = "V63FAST",
                ["trunc_opp_budget"] = "MEDIUM", ["trunc_margin"] = "1"
            });
            if (custom.TruncLethalK != ushort.MaxValue || custom.TruncOpp != "v63fast" ||
                custom.TruncOppBudget != "medium" || custom.TruncMargin != 1)
                throw new InvalidOperationException("Unexpected parsed trunc_crn settings.");
            (string Key, string Value)[] invalid =
            [
                ("trunc_lethal_k", "-1"), ("trunc_lethal_k", "65536"), ("trunc_opp", "v5"),
                ("trunc_opp_budget", "unknown"), ("trunc_opp_budget", ""), ("trunc_margin", "NaN"),
                ("trunc_margin", "Infinity"), ("trunc_margin", "-0.01"), ("trunc_margin", "1.01")
            ];
            foreach (var (key, value) in invalid)
            {
                try { _ = AutoSearch(new Dictionary<string, string> { ["reply_mode"] = "trunc_crn", [key] = value }); }
                catch (ArgumentException) { continue; }
                throw new InvalidOperationException($"Expected AutoSearch to reject {key}={value}.");
            }
            var model = new TruncatedVerifyEvaluator(rootTurn);
            AutoStoneSeatPolicy Policy(AutoSearchOptions settings) =>
                new(model, 17, seat, own, 0, 0, settings, trace, 0, 1);
            if (Policy(search with { ReplyMode = "none" }).ChooseGumbelSearch(game, actions, 0, [0, 0], false, false).Chosen != 0 ||
                Policy(search).ChooseGumbelSearch(game, actions, 0, [0, 0], false, false).Chosen != 1 ||
                model.TruncatedBatchSizes.Count != 1 || model.TruncatedBatchSizes[0] != 4)
                throw new InvalidOperationException("Expected one four-leaf value batch and a CRN rerank at root turn + 3.");
            if (Policy(search with { TruncMargin = 0.1 }).ChooseGumbelSearch(game, actions, 0, [0, 0], false, false).Chosen != 0 ||
                model.TruncatedBatchSizes.Count != 1)
                throw new InvalidOperationException("Expected the Q probability gap to skip truncated replies.");
            if (Policy(search with { TruncMargin = 0.9 }).ChooseGumbelSearch(game, actions, 0, [0, 0], false, false).Chosen != 1 ||
                !model.TruncatedBatchSizes.SequenceEqual(new[] { 4, 4 }))
                throw new InvalidOperationException("Expected a truncated reply batch within the Q probability margin.");

            var terminal = game.CloneExact(history: true);
            terminal.State = State.COMPLETE;
            var exact = new double[3];
            var leaves = new TruncatedLeaves(exact);
            for (int i = 0; i < exact.Length; i++)
            {
                Seat(terminal, seat).PlayState = i == 0 ? PlayState.WON : PlayState.LOST;
                Seat(terminal, 3 - seat).PlayState = i == 1 ? PlayState.WON : PlayState.LOST;
                leaves.Add(i, terminal, null, seat);
            }
            leaves.Evaluate(null);
            if (!exact.SequenceEqual(new[] { 1.0, 0.0, 0.5 }))
                throw new InvalidOperationException("Truncated terminal probabilities must be exact.");

            var changed = game.CloneExact(history: true);
            var enemy = Seat(changed, 3 - seat);
            var replacement = own.Main.First(card => card.Id != enemy.HandZone[0].Card.Id);
            ReplaceUnknown(null, changed, enemy, enemy.HandZone[0], replacement.Id);
            enemy.DeckCards.Clear();
            enemy.DeckCards.AddRange(own.Main);
            var first = SrbFair(game, seat, 17, trace.Ledger(seat));
            var second = SrbFair(changed, seat, 17, trace.Ledger(seat));
            var expected = EnemyHidden(TruncatedFairWorld(first, own, seat, 42));
            if (!expected.SequenceEqual(EnemyHidden(TruncatedFairWorld(second, own, seat, 42))) ||
                expected.SequenceEqual(EnemyHidden(TruncatedFairWorld(first, own, seat, 43))) ||
                EnemyHidden(TruncatedFairWorld(first, null, seat, 42)).Any(string.IsNullOrEmpty))
                throw new InvalidOperationException("Pool worlds must vary by seed and ignore the true opponent hand and list.");

            IEnumerable<string> EnemyHidden(Game world)
            {
                var foe = Seat(world, 3 - seat);
                return foe.HandZone.Concat(foe.DeckZone).Select(card => card.Card.Id);
            }
        }

        private sealed class TruncatedVerifyEvaluator(int rootTurn) : IAutoStoneEvaluator
        {
            public List<int> TruncatedBatchSizes { get; } = [];
            public (float, float[]) EvaluateStep(AutoState state, AutoEvent[] history, AutoAction[] actions) =>
                (0, Array.ConvertAll(actions, action => action.ActionType == AutoEnd ? 1f : 0f));
            public (float, float[])[] EvaluateSteps(AutoState[] states, AutoEvent[][] events, AutoAction[][] actions) =>
                actions.Select((set, i) => EvaluateStep(states[i], events[i], set)).ToArray();

            public float[] EvaluateValues(AutoState[] states, AutoEvent[][] histories)
            {
                bool truncated = states.Any(state => state.Turn != rootTurn + 1);
                if (truncated)
                {
                    if (states.Any(state => state.Turn != rootTurn + 3))
                        throw new InvalidOperationException("Truncation did not stop at own EOT.");
                    TruncatedBatchSizes.Add(states.Length);
                }
                return Array.ConvertAll(histories, history =>
                    history.Any(ev => ev.IsOwn && ev.Turn == rootTurn && ev.EventType == AutoHeroPower + 1) == truncated ? 2f : -2f);
            }

            public IReadOnlyList<int> ChooseMulligan(MulliganCard[] offered, bool hasCoin, IReadOnlyList<string> deckCardIds,
                CardClass ownClass, CardClass oppClass, int seed, int drawsPerMask) =>
                throw new InvalidOperationException("A truncated rollout must start after mulligan.");
        }

        private double[] EvaluateTruncatedCrnReplies(AutoEndpoint[] endpoints, double[] eotProbs, int turnSeed, int rootTurn)
        {
            int worlds = search.TruncWorlds;
            var outcomes = new double[checked(endpoints.Length * worlds)];
            Array.Fill(outcomes, double.NaN);
            var leaves = new TruncatedLeaves(outcomes);
            var scores = new double[endpoints.Length];
            var terminal = new bool[endpoints.Length];
            var innerSearch = search with
            {
                RolloutK = Math.Max(1, search.TruncRolloutK), RolloutTemp = search.TruncTemp, LethalK = search.TruncLethalK,
                GumbelM = Math.Min(search.GumbelM, Math.Max(1, search.TruncRolloutK)),
                ReplyMode = "none", PlanReuse = false, SiblingLog = "off", SiblingTeacher = "none",
                EotEval = search.EotEval is "neural" or "neural_h" or "delta" ? search.EotEval : "neural"
            };
            for (int i = 0; i < endpoints.Length; i++)
            {
                var endpoint = endpoints[i];
                var settled = endpoint.State;
                if (!settled.IsTerminal && settled.Facts.CurrentPlayerId == actor)
                    settled = SettleEot(settled, endpoint.BeforeEnd);
                if (settled.IsTerminal)
                {
                    terminal[i] = true;
                    scores[i] = V7TerminalScore(settled, 1_000_000);
                    continue;
                }
                if (settled.Facts.CurrentPlayerId == actor || settled.Facts.Turn != rootTurn + 1) continue;

                var ownLog = endpoint.Log;
                var oppLog = endpoint.ReplyLog;
                if (settled != endpoint.State)
                {
                    var before = (endpoint.BeforeEnd ?? endpoint.State).FingerprintGame;
                    var pass = EndTurnTask.Any(Seat(before, actor));
                    ownLog = ownLog.Clone();
                    ownLog.After(settled.FingerprintGame, ownLog.Before(before, pass));
                    if (oppLog != null)
                    {
                        oppLog = oppLog.Clone();
                        oppLog.After(settled.FingerprintGame, oppLog.Before(before, pass));
                    }
                }

                for (int w = 0; w < worlds; w++)
                {
                    int worldSeed = Salt(turnSeed, w, 9001);
                    var branch = TryV7Simulation(() => TruncatedFairWorld(settled, deck, actor, worldSeed));
                    if (branch == null) continue;
                    try
                    {
                        var rolloutTrace = AutoMatchTrace.ForTruncatedRollout(branch, worldSeed, actor, ownLog, oppLog, trace.Brain);
                        PlayTruncatedFairRollout(branch, rolloutTrace, worldSeed, rootTurn, search.TruncPlies,
                            model, innerSearch, search.TruncTemp, actor, deck, truncOpp);
                        leaves.Add(i * worlds + w, branch, rolloutTrace, actor);
                    }
                    catch (Exception error) when (FairHistory.IsPrivate(error) || error is SimulationFailureException)
                    {
                        // This world requires information the fair projection deliberately discarded.
                    }
                }
            }
            leaves.Evaluate(model);
            for (int i = 0; i < scores.Length; i++)
            {
                if (terminal[i]) continue;
                double sum = 0;
                int count = 0;
                foreach (double prob in outcomes.AsSpan(i * worlds, worlds))
                {
                    if (!double.IsFinite(prob)) continue;
                    sum += prob;
                    count++;
                }
                double mean = count > 0 ? sum / count : eotProbs[i];
                double blended = (1 - search.ReplyBlend) * eotProbs[i] + search.ReplyBlend * mean;
                scores[i] = ProbToLogit(Math.Clamp(blended, 1e-6, 1 - 1e-6));
            }
            return scores;
        }
    }
}
