extern alias simulator;

using System.Diagnostics;
using System.Text.Json;
using SabberStoneCore.Enums;
using SabberStoneCore.Model;
using SabberStoneCore.Model.Entities;
using SabberStoneCore.Tasks.PlayerTasks;

// Value lab: on-policy afterstate values.
//
// The earlier turn-value runs labelled candidate routes with rollouts whose continuation was the fast rule
// policy (LocalBot.Choose). That estimates values under a much weaker policy than the one actually playing,
// so ranking routes by it is not a policy-improvement step. Here every logged afterstate comes from a real
// game between the actual search pilots and is labelled with that game's result (Monte Carlo return, as in
// DouZero). Ranking candidate routes by V^pi(afterstate) is one step of policy iteration over the rule pilot.
internal static partial class TurnValueExperiment
{
    internal sealed record LabState(int Turn, int Rank, int Routes, double Static, double[] F);
    internal sealed record LabGame(int Seed, string Opponent, int Seat, string Policy, int Winner, int Turns,
        int Fallbacks, int Explored, LabState[] States);
    // One record per END_TURN, both sides: what was still available when the pilot chose to end its turn.
    internal sealed record LabTurn(int T, bool Us, int Base, int Left, int OwnHp, int FoeHp, string[] Hand,
        string[] Playable, int Attacks, bool HeroPower, string[] Played);
    internal sealed record LabTrace(int Seed, string Opponent, int Seat, int Winner, List<LabTurn> Turns);

    // The production NPC brain for an imported deck: GoldenPilot with an AutoDeckPlan derived from the card list.
    internal static DeckArchetype LabArchetype(ImportedDeck deck)
    {
        // 打脸法 is a face deck whose curve sits just above the Aggro cut; name it so its plan races.
        if (deck.Label == "打脸法") return DeckArchetype.Aggro;
        // 防战 is a control deck (armor, removal, late Colossals) though its curve reads Tempo.
        if (deck.Label == "防战") return DeckArchetype.Control;
        double cost = deck.Main.Where(card => !LocalDecks.IsFabledCompanion(card.Id)).Average(card => (double)card.Cost);
        return cost <= 2.9 ? DeckArchetype.Aggro : cost <= 3.6 ? DeckArchetype.Tempo : cost <= 4.3 ? DeckArchetype.Midrange : DeckArchetype.Control;
    }

    internal static bool GoldenReplyPool = true;

    // A learned residual for DeckPlanEvaluator (BrainOptions.Value): logit P(win) = a * H + sum_i b_i * f_i over the 33
    // LearnedValue features; the evaluator adds blend * (sum_i b_i * f_i) / a to every position it scores.
    internal sealed record LabLearnedValue(double A, double[] B, double Blend);

    internal static GoldenPilot LabGolden(ImportedDeck deck, LabLearnedValue learned = null)
    {
        if (learned != null)
        {
            var brain = new BrainOptions(replyPrior: GoldenReplyPool ? ReplyPrior.Inferred : ReplyPrior.Class,
                inferenceFloor: PoolBrain.InferenceFloor, excludedDecks: PoolBrain.ExcludedDecks,
                value: new LearnedValue("lab-golden", learned.B, learned.A), valueBlend: learned.Blend);
            var valued = NpcCatalog.All[0].WithBudget(NpcCatalog.All[0].Budget.WithBrain(brain));
            return new GoldenPilot(valued, AutoDeckPlan.Derive(LabNpcEntry(deck)));
        }
        var entry = LabNpcEntry(deck);
        var profile = GoldenReplyPool ? NpcCatalog.All[0].WithBudget(NpcCatalog.All[0].Budget.WithBrain(PoolBrain)) : NpcCatalog.All[0];
        return new GoldenPilot(profile, AutoDeckPlan.Derive(entry));
    }

    internal static NpcDeckEntry LabNpcEntry(ImportedDeck deck) =>
        new NpcDeckEntry("lab-" + deck.Label, 1, deck.Label, deck.Hero.Class.ToString(), deck.Hero.Id, "lab", "admitted", null,
            new NpcDeckTags(LabArchetype(deck), 3, 3, 0, 3, LadderBand.Bronze, LadderBand.Legend),
            new NpcDeckSource("lab", "", "", "", ""),
            deck.Main.GroupBy(card => card.Id).Select(group => new NpcDeckCard(group.Key, group.Count())),
            deck.Sideboards.Select(pair => new NpcDeckSideboard(pair.Key,
                pair.Value.GroupBy(id => id).Select(group => new NpcDeckCard(group.Key, group.Count())))));

    internal sealed class LabPolicy
    {
        public string Name = "rules";
        public ITurnValueModel Value;
        public double Epsilon;
        public int Worlds = 3;
        // Only routes whose static score is within this margin of the best one may be picked (infinite = no gate).
        public double Margin = double.PositiveInfinity;
        public int Routes = MaxRoutes, Nodes = BeamNodes;
        // Codex's turn-value pilot (TurnMove with its own model: learned beam bonus + 3-world rerank), for head-to-head runs.
        public ITurnValueModel Codex;
    }

    // Appended after the original 88 inputs so models trained on the four-deck pool still read the same prefix.
    private static readonly CardClass[] ExtraClasses = [CardClass.MAGE, CardClass.PRIEST, CardClass.PALADIN, CardClass.HUNTER,
        CardClass.ROGUE, CardClass.WARLOCK, CardClass.DEMONHUNTER, CardClass.DRUID];

    private static readonly Dictionary<string, string[]> labCards = new(StringComparer.Ordinal);

    private static string[] LabCards(ImportedDeck deck)
    {
        lock (labCards)
        {
            if (!labCards.TryGetValue(deck.Label, out var ids))
                labCards[deck.Label] = ids = deck.Main.Select(card => card.Id).Distinct().Order(StringComparer.Ordinal).ToArray();
            return ids;
        }
    }

    // pool "four": the original 防战/海盗战/兆示萨/鲜血K list. pool "all": 防战 first, then every other imported deck.
    private static ImportedDeck[] LabReadDecks(string pool, ExperimentMeta meta, string filePath = "standard-decks.json")
    {
        if (pool != "all") return ReadDecks(filePath, meta);
        var list = JsonSerializer.Deserialize<Dictionary<string, string>>(File.ReadAllText(filePath));
        const string primary = "防战";
        var decks = new List<ImportedDeck> { ImportedDeck.Parse(primary, list[primary], meta) };
        foreach (var (label, code) in list)
        {
            if (label == primary) continue;
            try { decks.Add(ImportedDeck.Parse(label, code, meta)); }
            catch (ArgumentException error) { Console.Error.WriteLine($"Skipped deck {label}: {error.Message}"); }
        }
        return decks.ToArray();
    }

    public static int LabInfo(string[] args)
    {
        var meta = ExperimentMeta.Load("black-empire");
        var decks = LabReadDecks(args.Length > 0 ? args[0] : "four", meta);
        foreach (var deck in decks)
        {
            Console.WriteLine($"== {deck.Label} ({deck.Hero.Class}) {deck.Main.Length} cards, archetype {LabArchetype(deck)}");
            foreach (var group in deck.Main.GroupBy(card => card.Id).OrderBy(g => g.First().Cost))
                Console.WriteLine($"  {group.Count()}x {group.First().Cost,2} {group.Key,-14} {group.First().Name} "
                    + $"{(group.First().Type == CardType.MINION ? $"{group.First().ATK}/{group.First().Health}" : "")}");
        }
        var setesh = Cards.FromId("BE_557");
        Console.WriteLine($"BE_557 {setesh?.Name}: cost {setesh?.Cost} {setesh?.ATK}/{setesh?.Health}");
        Console.WriteLine($"Features: {LabFeatureNames(decks[0]).Length}");
        File.WriteAllText("feature-names.json", JsonSerializer.Serialize(LabFeatureNames(decks[0])));
        for (int i = 0; i < decks.Length; i++)
            File.WriteAllText($"feature-names-{i}.json", JsonSerializer.Serialize(LabFeatureNames(decks[i])));
        return 0;
    }

    internal static string[] LabFeatureNames(ImportedDeck primary)
    {
        var cards = LabCards(primary);
        return LearnedValue.FeatureNames
            .Concat(["first", "vsWarrior", "vsShaman", "vsDeathKnight", "static", "questProgress", "ownArmor", "enemyArmor",
                "floatMana", "otherHand", "enemyMinionsReadyAtk", "ownHeroHealth", "enemyHeroHealth"])
            .Concat(cards.Select(id => "hand:" + id)).Concat(cards.Select(id => "deck:" + id))
            .Concat(ExtraClasses.Select(cls => "vs" + cls)).ToArray();
    }

    internal static double[] LabFeatures(Game game, int seat, double staticScore, ImportedDeck primary)
    {
        var labCards = LabCards(primary);
        var ctrl = Seat(game, seat);
        var foe = ctrl.Opponent;
        var own = new FairPlayer(ctrl, true);
        var enemy = new FairPlayer(foe);
        var f = new List<double>(LearnedValue.Features(own, enemy, game.Turn, own.Hand));
        var cls = foe.BaseClass;
        var quest = ctrl.SecretZone.ModernQuests.FirstOrDefault();
        int otherHand = 0;
        var hand = new double[labCards.Length];
        foreach (var card in ctrl.HandZone)
        {
            int index = Array.BinarySearch(labCards, card.Card.Id, StringComparer.Ordinal);
            if (index >= 0) hand[index]++; else otherHand++;
        }
        var deck = new double[labCards.Length];
        foreach (var card in ctrl.DeckZone)
        {
            if (card is Unknown) continue;
            int index = Array.BinarySearch(labCards, card.Card.Id, StringComparer.Ordinal);
            if (index >= 0) deck[index]++;
        }
        f.AddRange([
            game.FirstPlayer == ctrl ? 1 : 0, cls == CardClass.WARRIOR ? 1 : 0, cls == CardClass.SHAMAN ? 1 : 0,
            cls == CardClass.DEATHKNIGHT ? 1 : 0, Math.Clamp(staticScore, -1000, 1000),
            quest == null ? -1 : quest[GameTag.QUEST_PROGRESS], ctrl.Hero.Armor, foe.Hero.Armor,
            ctrl.RemainingMana, otherHand, Math.Min(1000, foe.BoardZone.Where(m => m.AttackDamage > 0).Sum(m => (long)m.AttackDamage)),
            ctrl.Hero.Health, foe.Hero.Health]);
        f.AddRange(hand);
        f.AddRange(deck);
        foreach (var extra in ExtraClasses) f.Add(cls == extra ? 1 : 0);
        return f.ToArray();
    }

    private static PlayerTask LabMove(Game game, List<PlayerTask> legal, Queue<BotAction> plan, ref int turn, LabPolicy policy,
        ImportedDeck deck, ImportedDeck enemy, int seed, int step, Counters stats, Random rng,
        ref (int Rank, int Routes, double Static) last, ref int explored)
    {
        if (game.Turn != turn) { plan.Clear(); turn = game.Turn; last = (-1, 0, 0); }
        var opening = OpeningQuest(game, legal);
        if (opening != null) { plan.Clear(); return opening; }
        var task = NextPlannedAction(legal, plan);
        if (task != null || legal.Count < 2 || game.Step == Step.BEGIN_MULLIGAN
            || legal.Any(candidate => candidate is ChooseTask)) return task;
        int seat = legal[0].Controller.PlayerId;
        var view = View(game, seat, Salt(seed, game.Turn, step), simulateKnownEffects: true);
        if (view != null)
        {
            var routes = policy.Routes == MaxRoutes && policy.Nodes == BeamNodes ? Generate(view, null) : LabGenerate(view, policy.Nodes, policy.Routes);
            if (routes.Length != 0)
            {
                int pick = 0;
                if (policy.Value != null && routes.Length > 1)
                    pick = LabRank(view, routes, deck, enemy, seat, step, seed, policy, stats);
                if (policy.Epsilon > 0 && routes.Length > 1 && rng.NextDouble() < policy.Epsilon)
                {
                    int other = rng.Next(routes.Length - 1);
                    pick = other >= pick ? other + 1 : other;
                    explored++;
                }
                last = (pick, routes.Length, routes[pick].StaticScore);
                foreach (var action in routes[pick].Actions) plan.Enqueue(action);
                task = NextPlannedAction(legal, plan);
            }
        }
        if (task == null) stats.SearchFallbacks++;
        return task;
    }

    private static int LabRank(FairBotState view, Route[] routes, ImportedDeck primary, ImportedDeck opponent,
        int seat, int step, int seed, LabPolicy policy, Counters stats)
    {
        var sum = new double[routes.Length];
        int evaluated = 0;
        for (int sample = 0; sample < policy.Worlds; sample++)
        {
            try
            {
                var world = World(view, primary, opponent, seat, Salt(seed, step, sample + 1));
                var scores = routes.Select(route =>
                {
                    var game = world.CloneExact(history: true);
                    ExecuteSimulatedRoute(game, route, seat);
                    if (game.State == State.COMPLETE)
                    {
                        int winner = Winner(game);
                        return winner == seat ? 1.0 : winner == 0 ? .5 : 0;
                    }
                    return policy.Value.Predict(LabFeatures(game, seat, route.StaticScore, primary));
                }).ToArray();
                for (int i = 0; i < scores.Length; i++) sum[i] += scores[i];
                evaluated++;
            }
            catch (Exception error) when (UnusableWorld(error))
            {
                stats.FailedWorlds++;
            }
        }
        if (evaluated == 0) return 0;
        double top = routes[0].StaticScore;
        int best = 0;
        for (int i = 1; i < routes.Length; i++)
            if (top - routes[i].StaticScore <= policy.Margin && sum[i] > sum[best]) best = i;
        return best;
    }

    private static LabGame LabPlayMatch(ImportedDeck primary, ImportedDeck opponent, int seat, int seed, ExperimentMeta meta,
        LabPolicy policy, ITurnValueModel coach, Counters stats, LabPolicy opponentPolicy = null,
        List<LabTurn> trace = null, GoldenPilot golden = null, GoldenPilot goldenOurs = null)
    {
        int ourIndex = 0;
        int goldenIndex = 0;
        var played = new List<string>();
        var game = CreateGame(primary, opponent, seat, seed, meta);
        Queue<BotAction>[] plans = [null, new(), new()];
        int[] turns = [-1, -1, -1];
        int[] counters = new int[3];
        var rng = new Random(Salt(seed, seat, 97));
        var states = new List<LabState>();
        (int Rank, int Routes, double Static) last = (-1, 0, 0), foeLast = (-1, 0, 0);
        int fallbacks = stats.SearchFallbacks, explored = 0, foeExplored = 0;
        for (int step = 0; game.State != State.COMPLETE; step++)
        {
            var legal = Legal(game, step);
            int actor = legal[0].Controller.PlayerId;
            bool ours = actor == seat;
            PlayerTask task = null;
            if (ours && goldenOurs != null && game.Step != Step.BEGIN_MULLIGAN && legal.Count > 1)
            {
                int turn = game.Turn, index = ourIndex;
                task = BotDriver.Decide(game, actor, LabDeckStyles.StyleFor(LabArchetype(primary)),
                    view => goldenOurs.DecidePilot(view, new GoldenContext(turn, index, unchecked(991 * turn + index * 37 + seed), goldenOurs.Profile,
                        new GoldenPublicInputs(PublicPlayed(Seat(game, 3 - actor))))),
                    ref ourIndex, goldenOurs.Options, legal).Task;
            }
            else if (ours && goldenOurs != null) task = null;
            else if (!ours && golden != null && game.Step != Step.BEGIN_MULLIGAN && legal.Count > 1)
            {
                int turn = game.Turn, index = goldenIndex;
                task = BotDriver.Decide(game, actor, LabDeckStyles.StyleFor(LabArchetype(opponent)),
                    view => golden.DecidePilot(view, new GoldenContext(turn, index, unchecked(997 * turn + index * 31 + seed), golden.Profile,
                        new GoldenPublicInputs(PublicPlayed(Seat(game, 3 - actor))))),
                    ref goldenIndex, golden.Options, legal).Task;
            }
            else task = ours && policy.Codex != null
                ? TurnMove(game, legal, plans[actor], ref turns[actor], policy.Codex, primary, opponent, seed, step, stats, out _,
                    simulateKnownEffects: true)
                : ours
                ? LabMove(game, legal, plans[actor], ref turns[actor], policy, primary, opponent, seed, step, stats, rng, ref last, ref explored)
                : opponentPolicy != null
                ? LabMove(game, legal, plans[actor], ref turns[actor], opponentPolicy, opponent, primary, seed, step, stats, rng,
                    ref foeLast, ref foeExplored)
                : TurnMove(game, legal, plans[actor], ref turns[actor], coach, opponent, primary, seed, step, stats, out _,
                    simulateKnownEffects: true);
            task ??= SearchMove(game, legal, counters, simulateKnownEffects: true);
            if (ours && goldenOurs != null && task.PlayerTaskType == PlayerTaskType.END_TURN)
            {
                try
                {
                    var view = goldenOurs.Options.FairViewFactory(game, seat, Salt(seed, game.Turn, 7), LabDeckStyles.StyleFor(LabArchetype(primary)));
                    var ended = view.ForReplyEndTurn();
                    var evaluator = new DeckPlanEvaluator(goldenOurs.Plan, goldenOurs.Profile.Budget.Brain) {
                        RecurringValue = goldenOurs.Profile.Fixes.On("recurring-value"), ZeroDoomed = goldenOurs.Profile.Fixes.On("doomed-minions"),
                        DeathFixes = goldenOurs.Profile.Fixes, TriggerFixes = goldenOurs.Profile.Fixes, OwnDeckValue = goldenOurs.Profile.Fixes.On("own-deck-value") };
                    var f = ended.Facts;
                    double h = evaluator.Evaluate(f);
                    if (Math.Abs(h) < 998000)
                        states.Add(new LabState(game.Turn, -5, 0, h, LearnedValue.Features(f.Own, f.Opponent, f.Turn, f.Own.Hand)));
                }
                catch (Exception error) when (error is InvalidOperationException or NotSupportedException || FairHistory.IsPrivate(error)) { }
            }
            if (trace != null)
            {
                if (task.PlayerTaskType == PlayerTaskType.PLAY_CARD && task.Source != null) played.Add(task.Source.Card.Id);
                if (task.PlayerTaskType == PlayerTaskType.END_TURN)
                {
                    var me = legal[0].Controller;
                    trace.Add(new LabTurn(game.Turn, ours, me.BaseMana, me.RemainingMana, me.Hero.Health + me.Hero.Armor,
                        me.Opponent.Hero.Health + me.Opponent.Hero.Armor,
                        me.HandZone.Select(card => card.Card.Id).ToArray(),
                        legal.Where(t => t.PlayerTaskType == PlayerTaskType.PLAY_CARD && t.Source != null)
                            .Select(t => t.Source.Card.Id).Distinct().ToArray(),
                        legal.Count(t => t.PlayerTaskType is PlayerTaskType.MINION_ATTACK or PlayerTaskType.HERO_ATTACK),
                        legal.Any(t => t.PlayerTaskType == PlayerTaskType.HERO_POWER), played.ToArray()));
                    played.Clear();
                }
            }
            Apply(game, task);
            if (ours && game.State != State.COMPLETE && game.CurrentPlayer.PlayerId != seat)
                states.Add(new LabState(game.Turn, last.Rank, last.Routes, last.Static, LabFeatures(game, seat, last.Static, primary)));
        }
        return new LabGame(seed, opponent.Label, seat, policy.Name, Winner(game), game.Turn,
            stats.SearchFallbacks - fallbacks, explored, states.ToArray());
    }

    private static ITurnValueModel LoadLabModel(string path, ImportedDeck deck)
    {
        using var export = JsonDocument.Parse(File.ReadAllText(path));
        int inputs = export.RootElement.GetProperty("Inputs").GetInt32();
        if (inputs > LabFeatureNames(deck).Length)
            throw new InvalidDataException($"{path} expects {inputs} inputs, {deck.Label} features have {LabFeatureNames(deck).Length}.");
        return export.RootElement.GetProperty("Model").Deserialize<TreeValueModel>();
    }

    // lab-play <first-seed> <seeds> <policy: rules | path/to/lightgbm-engine.json> <opponent: rules | coach-dir | lab:DIR>
    //          <epsilon> <out.jsonl> [margin=X] [worlds=N] [primary=I]
    // lab:DIR holds deck0.json .. deck3.json (lightgbm-engine exports); a missing file means rules for that deck.
    public static int LabPlay(string[] args)
    {
        if (args.Length < 6 || !int.TryParse(args[0], out int first) || !int.TryParse(args[1], out int count)
            || !double.TryParse(args[4], System.Globalization.CultureInfo.InvariantCulture, out double epsilon))
        {
            Console.Error.WriteLine("Usage: Experiment lab-play <first-seed> <seeds> <policy> <opponent> <epsilon> <out.jsonl> [margin=X] [worlds=N] [primary=I]");
            return 2;
        }
        var meta = ExperimentMeta.Load("black-empire");
        var options = args.Skip(6).Select(arg => arg.Split('=', 2)).ToDictionary(pair => pair[0], pair => pair[1]);
        var decks = LabReadDecks(options.GetValueOrDefault("pool", "four"), meta);
        WorldPrior = options.GetValueOrDefault("prior", "pool");
        if (WorldPrior is not ("list" or "class" or "meta" or "pool")) throw new ArgumentException("prior must be list, class, meta or pool.");
        if (WorldPrior == "meta") SetMetaPopulation(LabReadDecks("all", meta));
        // GoldenPilot's reply prior: "pool" (default) = Bayesian inference over the imported decks; "builtin" = shipping class table.
        GoldenReplyPool = options.GetValueOrDefault("reply", "pool") == "pool";
        if (WorldPrior == "pool" || GoldenReplyPool) InstallPool(LabReadDecks("all", meta));
        var primaryDeck = decks[options.TryGetValue("primary", out var primaryText) ? int.Parse(primaryText) : 0];
        var policy = new LabPolicy { Epsilon = epsilon };
        bool goldenUs = args[2] == "golden";
        LabLearnedValue learnedValue = options.TryGetValue("value", out var valuePath)
            ? JsonSerializer.Deserialize<LabLearnedValue>(File.ReadAllText(valuePath)) : null;
        if (learnedValue != null && options.TryGetValue("blend", out var blendText))
            learnedValue = learnedValue with { Blend = double.Parse(blendText, System.Globalization.CultureInfo.InvariantCulture) };
        if (goldenUs) policy.Name = "golden";
        else if (args[2].StartsWith("codex:", StringComparison.Ordinal))
        {
            string path = args[2][6..];
            policy.Name = "codex-" + Path.GetFileNameWithoutExtension(path);
            policy.Codex = path.EndsWith("model.json", StringComparison.Ordinal)
                ? JsonSerializer.Deserialize<TurnValueModel>(File.ReadAllText(path))
                : JsonDocument.Parse(File.ReadAllText(path)).RootElement.GetProperty("Model").Deserialize<TreeValueModel>();
        }
        else if (args[2] != "rules")
        {
            policy.Value = LoadLabModel(args[2], primaryDeck);
            policy.Name = Path.GetFileName(Path.GetDirectoryName(Path.GetFullPath(args[2])));
        }
        if (options.TryGetValue("margin", out var margin))
            policy.Margin = double.Parse(margin, System.Globalization.CultureInfo.InvariantCulture);
        if (options.TryGetValue("worlds", out var worlds)) policy.Worlds = int.Parse(worlds);
        if (options.TryGetValue("routes", out var routeCount)) policy.Routes = int.Parse(routeCount);
        if (options.TryGetValue("nodes", out var nodes)) policy.Nodes = int.Parse(nodes);
        Dictionary<string, TurnValueModel> coaches = null;
        var opponentPolicies = new Dictionary<string, LabPolicy>(StringComparer.Ordinal);
        bool labOpponents = args[3].StartsWith("lab:", StringComparison.Ordinal);
        if (labOpponents || args[3] == "rules" && options.ContainsKey("oppnodes"))
        {
            // Opponents play through LabMove: their own value model when lab:DIR has one, else rules, at oppnodes.
            int oppNodes = options.TryGetValue("oppnodes", out var oppText) ? int.Parse(oppText) : BeamNodes;
            for (int i = 0; i < decks.Length; i++)
            {
                string path = labOpponents ? Path.Combine(args[3][4..], $"deck{i}.json") : null;
                opponentPolicies[decks[i].Label] = new LabPolicy { Name = $"deck{i}", Nodes = oppNodes,
                    Value = path != null && File.Exists(path) ? LoadLabModel(path, decks[i]) : null };
            }
        }
        else if (args[3] != "rules" && args[3] != "golden") coaches = LoadCoaches(args[3]);
        bool goldenOpponents = args[3] == "golden";
        using var traceOut = options.TryGetValue("trace", out var tracePath) ? new StreamWriter(tracePath) : null;
        // The four-deck pool keeps its original rotation (mirror included); the full pool rotates over every other deck.
        var opponentPool = options.GetValueOrDefault("pool", "four") == "all"
            ? decks.Where(deck => deck != primaryDeck).ToArray() : decks;
        var stats = new Counters();
        var timer = Stopwatch.StartNew();
        using var output = new StreamWriter(args[5], append: false) { AutoFlush = false };
        for (int seed = first; seed < first + count; seed++)
        {
            var opponent = opponentPool[seed % opponentPool.Length];
            foreach (int seat in new[] { 1, 2 })
            {
                LabGame result;
                try
                {
                    var turns = traceOut != null ? new List<LabTurn>() : null;
                    result = LabPlayMatch(primaryDeck, opponent, seat, seed, meta, policy, coaches?[opponent.Label], stats,
                        opponentPolicies.GetValueOrDefault(opponent.Label), turns, goldenOpponents ? LabGolden(opponent) : null,
                        goldenUs ? LabGolden(primaryDeck, learnedValue) : null);
                    traceOut?.WriteLine(JsonSerializer.Serialize(new LabTrace(seed, opponent.Label, seat, result.Winner, turns)));
                }
                catch (Exception error) when (error is not OutOfMemoryException)
                {
                    Console.Error.WriteLine($"seed {seed} seat {seat}: {error.GetType().Name}: {error.Message}");
                    result = new LabGame(seed, opponent.Label, seat, policy.Name, -1, 0, 0, 0, []);
                }
                output.WriteLine(JsonSerializer.Serialize(result));
            }
            output.Flush();
        }
        Console.WriteLine(JsonSerializer.Serialize(new { Games = count * 2, timer.Elapsed.TotalSeconds, stats.SearchFallbacks, stats.FailedWorlds,
            WorldPrior, GoldenReplyPool, InferenceQueries = DeckInference.Queries, InferenceReads = DeckInference.Reads, DeckInference.LastRead }));
        return 0;
    }
}

internal static partial class TurnValueExperiment
{
    // Generate with a configurable beam size and route count (same heuristic, dedupe and first-action diversity).
    private static Route[] LabGenerate(FairBotState view, int nodes, int maxRoutes)
    {
        var beam = new TurnBeam(view, state => state.Evaluate(), nodes, BeamWidth, false, dedupe: true, defensiveDiversity: true);
        while (!beam.IsDone) beam.StepNode();
        var end = view.Actions.FirstOrDefault(action => action.Type == PlayerTaskType.END_TURN);
        var routes = beam.ScoredLeaves.Where(line => line.Actions.Count != 0)
            .Select(line => new Route(line.Actions.Last().Type == PlayerTaskType.END_TURN
                ? line.Actions.ToArray() : line.Actions.Append(end).Where(action => action != null).ToArray(), line.Value));
        if (end != null) routes = routes.Append(new Route([end], view.Evaluate()));
        return routes.OrderByDescending(route => route.StaticScore).GroupBy(route => route.Actions[0].WithoutPosition)
            .Select(group => group.First()).Take(maxRoutes).ToArray();
    }
}
