extern alias simulator;

using System.Diagnostics;
using System.Runtime.CompilerServices;
using System.Text.Json;
using SabberStoneCore.Enums;
using SabberStoneCore.Model;
using SabberStoneCore.Model.Entities;
using SabberStoneCore.Tasks.PlayerTasks;
using Simulation = simulator::HsSim.Simulation;

internal static partial class TurnValueExperiment
{
    private const int BeamNodes = 40, BeamWidth = 5, Worlds = 3, MaxRoutes = 4, RootsPerGame = 4;
    private const string DecisionPolicy = "lost-city-opening-v2", LostCityQuest = "TLC_602";
    private static readonly JsonSerializerOptions Json = new() { WriteIndented = true };
    private static readonly BotBudget ReplyBudget = BotBudget.ForStars(0).WithoutClock();
    private sealed record Route(BotAction[] Actions, double StaticScore);
    private sealed record Outcome(double[] Features, double Win, bool Interrupted);
    private sealed record Scene(int Seed, int Turn, string Opponent, string[][] Actions, Outcome[][] Routes);
    private sealed record Duel(int Seed, string Opponent, int Seat, bool Learned, bool LearnedOpponent,
        int Winner, string Policy, int OpeningQuestsOffered, int OpeningQuestsActivated);
    private sealed record ScalingCheckpoint(int TrainingGames, List<Scene> Scenes, TurnValueModel Model,
        Dictionary<string, TurnValueModel> Coaches);
    private sealed class Counters { public int SkippedRoots, SearchFallbacks, FailedWorlds, LearnedReplyPlans, LearnedOpponentPlans; }

    public static int Compare(string[] args)
    {
        if (args.Length != 5)
        {
            Console.Error.WriteLine("Usage: Experiment turn-value-compare <run-dir> <coach-run-dir> <tree-models> <output-dir> <deck-list>");
            return 2;
        }
        var meta = ExperimentMeta.Load("black-empire");
        var decks = ReadDecks(args[4], meta);
        using var source = JsonDocument.Parse(File.ReadAllText(Path.Combine(args[0], "report.json")));
        var report = source.RootElement;
        if (report.GetProperty("DecisionPolicy").GetString() != DecisionPolicy
            || report.GetProperty("Manifest").GetString() != meta.Manifest.Hash)
            throw new InvalidDataException("Stored evaluation uses a different opening policy or card pool.");
        var heldOut = File.ReadLines(Path.Combine(args[0], "rollouts.jsonl"))
            .Skip(report.GetProperty("Train").GetProperty("Roots").GetInt32())
            .Select(line => JsonSerializer.Deserialize<Scene>(line)).ToList();
        var heldOutFeatures = heldOut.SelectMany(scene => scene.Routes).SelectMany(route => route)
            .Select(row => row.Features).ToArray();
        var coaches = JsonSerializer.Deserialize<Dictionary<string, TurnValueModel>>(
            File.ReadAllText(Path.Combine(args[1], "opponent-models.json")));
        var policies = new Dictionary<string, ITurnValueModel>(StringComparer.Ordinal)
        {
            ["mlp"] = JsonSerializer.Deserialize<TurnValueModel>(File.ReadAllText(Path.Combine(args[0], "model.json")))
        };
        using var treeFile = JsonDocument.Parse(File.ReadAllText(args[2]));
        var maxPredictionErrors = new Dictionary<string, double>();
        foreach (var entry in treeFile.RootElement.GetProperty("Models").EnumerateObject())
        {
            var tree = entry.Value.Deserialize<TreeValueModel>();
            var reference = entry.Value.GetProperty("ReferencePredictions").Deserialize<double[]>();
            if (reference.Length != heldOutFeatures.Length)
                throw new InvalidDataException("Tree export and held-out data have different lengths.");
            double maxError = heldOutFeatures.Select((row, index) => Math.Abs(tree.Predict(row) - reference[index])).Max();
            if (maxError > 1e-10) throw new InvalidDataException($"Tree prediction mismatch for {entry.Name}: {maxError}.");
            maxPredictionErrors.Add(entry.Name, maxError);
            policies.Add(entry.Name, tree);
        }
        var ranking = policies.ToDictionary(pair => pair.Key, pair => Score(heldOut, pair.Value));
        var pairings = report.GetProperty("MatchResults").Deserialize<Duel[]>()
            .Where(duel => duel.Policy == "expanded" && duel.LearnedOpponent).ToArray();
        var deckIndex = decks.ToDictionary(deck => deck.Label);
        var stats = new Counters();
        var results = new List<Duel>();
        foreach (var pairing in pairings)
        {
            var opponent = deckIndex[pairing.Opponent];
            foreach (var (label, policy) in policies)
            {
                var outcome = PlayMatch(decks[0], opponent, pairing.Seat, pairing.Seed, meta, policy, coaches[opponent.Label], stats);
                results.Add(pairing with { Policy = label, Winner = outcome.Winner,
                    OpeningQuestsOffered = outcome.OpeningQuestsOffered, OpeningQuestsActivated = outcome.OpeningQuestsActivated });
            }
            if (results.Count % (16 * policies.Count) == 0)
                Console.WriteLine($"paired games per model: {results.Count / policies.Count}/{pairings.Length}");
        }
        var comparison = new
        {
            DecisionPolicy, Format = "FT_STANDARD", Meta = meta.Id, Manifest = meta.Manifest.Hash,
            TrainingOutcomes = treeFile.RootElement.GetProperty("TrainingOutcomes").GetInt32(),
            HeldOut = Describe(heldOut), Ranking = ranking, MaxPredictionErrors = maxPredictionErrors,
            Duels = results.GroupBy(duel => duel.Policy).Select(group => new
            {
                Policy = group.Key, Games = group.Count(), Wins = group.Count(duel => WinValue(duel) == 1),
                Draws = group.Count(duel => duel.Winner == 0),
                OpeningQuestsActivated = group.Sum(duel => duel.OpeningQuestsActivated)
            }).ToArray(),
            PairedChanges = maxPredictionErrors.Keys.ToDictionary(name => name, name => PairedChange(results, name, "mlp")),
            stats.SearchFallbacks, stats.FailedWorlds, Results = results
        };
        Directory.CreateDirectory(args[3]);
        File.WriteAllText(Path.Combine(args[3], "report.json"), JsonSerializer.Serialize(comparison, Json));
        return 0;
    }

    public static int Run(string[] args)
    {
        bool scaling = args.Length == 6 && args[4] == "--scale-from";
        bool useCoaches = scaling || args.Length == 5 && args[4] == "--learned-opponents";
        if ((args.Length != 4 && !useCoaches) || !int.TryParse(args[0], out int train) || train is < 1 or > 100_000
            || !int.TryParse(args[1], out int test) || test < 1)
        {
            Console.Error.WriteLine("Usage: Experiment turn-value <train-games> <test-games> <output-dir> <deck-list> [--learned-opponents | --scale-from RUN_DIR]");
            return 2;
        }
        var timer = Stopwatch.StartNew();
        var meta = ExperimentMeta.Load("black-empire");
        var decks = ReadDecks(args[3], meta);
        ScalingCheckpoint checkpoint = null;
        if (scaling)
        {
            try
            {
                if (string.Equals(Path.GetFullPath(args[2]), Path.GetFullPath(args[5]), StringComparison.OrdinalIgnoreCase))
                    throw new ArgumentException("Use a separate output directory for the scaling experiment.");
                checkpoint = ReadCheckpoint(args[5], train, decks, meta);
            }
            catch (Exception error) when (error is IOException or ArgumentException or InvalidOperationException or JsonException)
            {
                Console.Error.WriteLine(error.Message);
                return 2;
            }
        }
        var stats = new Counters();
        Directory.CreateDirectory(args[2]);
        var coaches = checkpoint?.Coaches ?? new Dictionary<string, TurnValueModel>(StringComparer.Ordinal);
        var coachSamples = new Dictionary<string, object>(StringComparer.Ordinal);
        if (useCoaches && checkpoint == null)
        {
            int gamesPerCoach = Math.Max(6, train / 2);
            for (int i = 0; i < decks.Length; i++)
            {
                var scenes = Collect(3_000_000 + i * 100_000, gamesPerCoach, decks[i], decks, meta, stats,
                    phase: $"coach {i + 1}/{decks.Length}", opening: true);
                coaches.Add(decks[i].Label, Fit(scenes));
                coachSamples.Add(decks[i].Label, Describe(scenes));
            }
            string coachPath = Path.Combine(args[2], "opponent-models.json");
            File.WriteAllText(coachPath, JsonSerializer.Serialize(coaches, Json));
            coaches = JsonSerializer.Deserialize<Dictionary<string, TurnValueModel>>(File.ReadAllText(coachPath));
        }
        int cachedGames = checkpoint?.TrainingGames ?? 0;
        var trainScenes = checkpoint?.Scenes ?? new List<Scene>();
        trainScenes.AddRange(Collect(cachedGames, train - cachedGames, decks[0], decks, meta, stats, coaches,
            scaling ? "additional training" : "train", useCoaches));
        var testScenes = Collect(scaling ? 1_100_000 : 1_000_000, test, decks[0], decks, meta, stats, coaches, "test", useCoaches);
        var model = Fit(trainScenes);
        string modelPath = Path.Combine(args[2], "model.json");
        File.WriteAllText(modelPath, JsonSerializer.Serialize(model, Json));
        model = JsonSerializer.Deserialize<TurnValueModel>(File.ReadAllText(modelPath));
        var ranking = Score(testScenes, model);
        var checkpointRanking = scaling ? Score(testScenes, checkpoint.Model) : null;
        Console.WriteLine(JsonSerializer.Serialize(ranking));

        var duels = new List<Duel>();
        bool[] opponentPolicies = scaling ? [true] : useCoaches ? [false, true] : [false];
        (string Label, TurnValueModel Model)[] policies = scaling
            ? [("rules", null), ("original", checkpoint.Model), ("expanded", model)]
            : [("rules", null), ("learned", model)];
        for (int i = 0; i < test; i++)
        {
            var opponent = decks[i % decks.Length];
            int seed = (scaling ? 2_100_000 : 2_000_000) + i;
            foreach (int seat in new[] { 1, 2 })
            {
                foreach (bool learnedOpponent in opponentPolicies)
                foreach (var (label, policy) in policies)
                {
                    var coach = learnedOpponent ? coaches[opponent.Label] : null;
                    var match = PlayMatch(decks[0], opponent, seat, seed, meta, policy, coach, stats);
                    duels.Add(new Duel(seed, opponent.Label, seat, policy != null, learnedOpponent, match.Winner,
                        label, match.OpeningQuestsOffered, match.OpeningQuestsActivated));
                }
            }
            Console.WriteLine($"duels: {i + 1}/{test} paired seeds");
        }
        var report = new
        {
            Format = "FT_STANDARD", Meta = meta.Id, Manifest = meta.Manifest.Hash, DecisionPolicy,
            PrimaryDeck = decks[0].Label, Opponents = decks.Select(deck => deck.Label).ToArray(),
            BeamNodes, BeamWidth, Worlds, MaxRoutes, RootsPerGame,
            CoachSamples = coachSamples, OpeningSamples = useCoaches,
            SourceCheckpoint = scaling ? Path.GetFullPath(args[5]) : null, ReusedTrainingGames = cachedGames,
            TrainingGames = train, HeldOutGames = test, Train = Describe(trainScenes), Test = Describe(testScenes), Ranking = ranking,
            OriginalRanking = checkpointRanking, PairedChange = scaling ? PairedChange(duels) : null,
            stats.SkippedRoots, stats.SearchFallbacks, stats.FailedWorlds,
            stats.LearnedReplyPlans, stats.LearnedOpponentPlans,
            Duels = duels.GroupBy(duel => (duel.Policy, duel.Learned, duel.LearnedOpponent)).Select(group => new
            {
                group.Key.Policy, group.Key.Learned, group.Key.LearnedOpponent, Games = group.Count(),
                Wins = group.Count(duel => duel.Winner == duel.Seat),
                Draws = group.Count(duel => duel.Winner == 0),
                OpeningQuestsOffered = group.Sum(duel => duel.OpeningQuestsOffered),
                OpeningQuestsActivated = group.Sum(duel => duel.OpeningQuestsActivated)
            }).ToArray(),
            MatchResults = duels, ElapsedSeconds = timer.Elapsed.TotalSeconds
        };
        File.WriteAllText(Path.Combine(args[2], "report.json"), JsonSerializer.Serialize(report, Json));
        using var output = File.CreateText(Path.Combine(args[2], "rollouts.jsonl"));
        foreach (var scene in trainScenes.Concat(testScenes)) output.WriteLine(JsonSerializer.Serialize(scene));
        return 0;
    }

    private static ImportedDeck[] ReadDecks(string path, ExperimentMeta meta)
    {
        var list = JsonSerializer.Deserialize<Dictionary<string, string>>(File.ReadAllText(path));
        string[] names = ["\u9632\u6218", "\u6d77\u76d7\u6218", "\u5146\u793a\u8428", "\u9c9c\u8840K"];
        return names.Select(name => ImportedDeck.Parse(name, list[name], meta)).ToArray();
    }

    private static ScalingCheckpoint ReadCheckpoint(string directory, int train, ImportedDeck[] decks, ExperimentMeta meta)
    {
        using var sourceReport = JsonDocument.Parse(File.ReadAllText(Path.Combine(directory, "report.json")));
        var report = sourceReport.RootElement;
        if (!report.TryGetProperty("DecisionPolicy", out var decisionPolicy) || decisionPolicy.GetString() != DecisionPolicy)
            throw new ArgumentException("Source run used a different opening policy. Train a fresh checkpoint before scaling.");
        int games = report.GetProperty("TrainingGames").GetInt32();
        if (games < 1 || games >= train || !report.GetProperty("OpeningSamples").GetBoolean()
            || report.GetProperty("Manifest").GetString() != meta.Manifest.Hash)
            throw new ArgumentException("Scaling needs a smaller opening-inclusive run under the same meta.");

        var coaches = JsonSerializer.Deserialize<Dictionary<string, TurnValueModel>>(
            File.ReadAllText(Path.Combine(directory, "opponent-models.json")));
        if (coaches == null || decks.Any(deck => !coaches.ContainsKey(deck.Label)))
            throw new ArgumentException("Source run needs the complete set of frozen opponent models.");

        var expected = report.GetProperty("Train").GetProperty("Roots").GetInt32();
        var scenes = File.ReadLines(Path.Combine(directory, "rollouts.jsonl")).Take(expected)
            .Select(line => JsonSerializer.Deserialize<Scene>(line)).ToList();
        if (scenes.Count != expected || scenes.Any(scene => scene == null || scene.Seed < 0 || scene.Seed >= games))
            throw new InvalidDataException("Source training scenes are missing or out of order.");

        var model = JsonSerializer.Deserialize<TurnValueModel>(File.ReadAllText(Path.Combine(directory, "model.json")));
        if (model == null || JsonSerializer.Serialize(Fit(scenes)) != JsonSerializer.Serialize(model))
            throw new InvalidDataException("Source training scenes do not reproduce the saved model.");
        return new ScalingCheckpoint(games, scenes, model, coaches);
    }

    private static object PairedChange(List<Duel> duels, string variant = "expanded", string baseline = "original")
    {
        // Keep both seats together because they share the same matchup and shuffle seed.
        var effects = duels.GroupBy(duel => duel.Seed).Select(seed =>
            seed.Where(duel => duel.Policy == variant).Average(WinValue)
            - seed.Where(duel => duel.Policy == baseline).Average(WinValue)).ToArray();
        var random = new Random(383);
        const int trials = 5000;
        var bootstrap = new double[trials];
        for (int trial = 0; trial < trials; trial++)
        {
            for (int i = 0; i < effects.Length; i++)
                bootstrap[trial] += effects[random.Next(effects.Length)];
            bootstrap[trial] /= effects.Length;
        }
        Array.Sort(bootstrap);
        return new { Seeds = effects.Length, Difference = effects.Average(), Low95 = bootstrap[125], High95 = bootstrap[4874] };
    }

    private static double WinValue(Duel duel) => duel.Winner == duel.Seat ? 1 : 0;

    private static TurnValueModel Fit(List<Scene> scenes) => TurnValueModel.Fit(scenes
        .Select(scene => scene.Routes.SelectMany(route => route).Select(row => (row.Features, row.Win)).ToArray()).ToArray());

    private static object Describe(List<Scene> scenes) => new
    {
        Roots = scenes.Count, Routes = scenes.Sum(scene => scene.Routes.Length),
        Outcomes = scenes.Sum(scene => scene.Routes.Sum(route => route.Length)),
        Interrupted = scenes.Sum(scene => scene.Routes.Sum(route => route.Count(row => row.Interrupted)))
    };

    private static object Score(List<Scene> scenes, ITurnValueModel model)
    {
        var informative = scenes.Select(scene => new
        {
            Truth = scene.Routes.Select(route => route.Average(row => row.Win)).ToArray(),
            Predicted = scene.Routes.Select(route => route.Average(row => model.Predict(row.Features))).ToArray()
        }).Where(row => row.Truth.Max() > row.Truth.Min()).ToArray();
        return new
        {
            InformativeRoots = informative.Length,
            LearnedMeanReturn = informative.Length == 0 ? (double?)null
                : informative.Average(row => row.Truth[Best(row.Predicted)]),
            StaticMeanReturn = informative.Length == 0 ? (double?)null : informative.Average(row => row.Truth[0]),
            OracleMeanReturn = informative.Length == 0 ? (double?)null : informative.Average(row => row.Truth.Max()),
            Brier = scenes.Count == 0 ? (double?)null : scenes.SelectMany(scene => scene.Routes)
                .SelectMany(route => route).Average(row => Math.Pow(model.Predict(row.Features) - row.Win, 2))
        };
    }

    private static int Best(double[] values) => Enumerable.Range(0, values.Length).MaxBy(index => values[index]);

    private static List<Scene> Collect(int start, int count, ImportedDeck primary, ImportedDeck[] opponents,
        ExperimentMeta meta, Counters stats, IReadOnlyDictionary<string, TurnValueModel> coaches = null,
        string phase = "train", bool opening = false, bool simulateKnownEffects = false)
    {
        var result = new List<Scene>();
        for (int i = 0; i < count; i++)
        {
            int seed = start + i, index = start < 1_000_000 ? seed : i;
            int seat = 1 + index / opponents.Length % 2;
            var opponent = opponents[index % opponents.Length];
            var coach = coaches?.GetValueOrDefault(opponent.Label);
            var game = CreateGame(primary, opponent, seat, seed, meta);
            int roots = 0, lastTurn = -1;
            var plan = new Queue<BotAction>();
            int plannedTurn = -1;
            int[] counters = new int[3];
            for (int step = 0; game.State != State.COMPLETE && roots < RootsPerGame; step++)
            {
                var legal = Legal(game, step);
                var actor = legal[0].Controller;
                var openingAction = OpeningQuest(game, legal);
                if (openingAction != null)
                {
                    Apply(game, openingAction);
                    continue;
                }
                if (actor.PlayerId == seat && game.Turn >= (opening ? 1 : 5) + roots * 4 && game.Turn != lastTurn
                    && legal.Count > 1 && !legal.Any(task => task is ChooseTask))
                {
                    lastTurn = game.Turn;
                    var scene = SampleScene(game, primary, opponent, seat, seed, coach, stats, simulateKnownEffects);
                    if (scene != null) { result.Add(scene); roots++; }
                }
                var task = coach != null && actor.PlayerId != seat
                    ? TurnMove(game, legal, plan, ref plannedTurn, coach, opponent, primary, seed, step, stats, out _, simulateKnownEffects) : null;
                Apply(game, task ?? SearchMove(game, legal, counters, simulateKnownEffects));
            }
            Console.WriteLine($"{phase} {i + 1}/{count}, roots={result.Count}, skipped={stats.SkippedRoots}, failed-worlds={stats.FailedWorlds}");
        }
        return result;
    }

    private static Scene SampleScene(Game game, ImportedDeck primary, ImportedDeck opponent, int seat, int seed,
        TurnValueModel coach, Counters stats, bool simulateKnownEffects)
    {
        var view = View(game, seat, Salt(seed, game.Turn, 0), simulateKnownEffects);
        if (view == null) { stats.SkippedRoots++; return null; }
        var routes = Generate(view, null);
        if (routes.Length < 2) { stats.SkippedRoots++; return null; }
        var rows = routes.Select(_ => new List<Outcome>()).ToArray();
        for (int sample = 0; sample < Worlds; sample++)
        {
            try
            {
                int worldSeed = Salt(seed, game.Turn, sample + 1);
                var world = World(view, primary, opponent, seat, worldSeed);
                // Keep a world for every route or discard it for every route.
                var outcomes = routes.Select(route => Rollout(world, route, seat, coach, opponent, primary, worldSeed, stats, simulateKnownEffects)).ToArray();
                for (int i = 0; i < outcomes.Length; i++) rows[i].Add(outcomes[i]);
            }
            catch (Exception error) when (UnusableWorld(error))
            {
                if (stats.FailedWorlds == 0) Console.Error.WriteLine($"First failed world: {error.Message}");
                stats.FailedWorlds++;
            }
        }
        if (rows[0].Count == 0) { stats.SkippedRoots++; return null; }
        return new Scene(seed, game.Turn, opponent.Label, routes.Select(route => route.Actions.Select(action => action.ToString()).ToArray()).ToArray(),
            rows.Select(route => route.ToArray()).ToArray());
    }

    private static Game World(FairBotState view, ImportedDeck primary, ImportedDeck opponent, int seat, int seed,
        string prior = null)
    {
        var game = view.FingerprintGame.CloneExact(history: true);
        game.SetRandomSeed(seed);
        var rng = new Random(seed);
        prior ??= WorldPrior;
        if (primary == null) MaterializeFair(game, Seat(game, seat), rng, prior);
        else Materialize(game, Seat(game, seat), primary, rng, false);
        // "list" reads the opponent's real deck list (the original, leaky behaviour); see FairWorld.cs.
        if (prior == "list") Materialize(game, Seat(game, 3 - seat), opponent, rng, true);
        else MaterializeFair(game, Seat(game, 3 - seat), rng, prior);
        return game;
    }

    private static void Materialize(Game game, Controller actor, ImportedDeck prior, Random random, bool includeHand)
    {
        var fallback = prior.Main.Select(card => card?.Id).Where(id => !string.IsNullOrEmpty(id)).ToArray();
        var pool = fallback.ToList();
        var observed = actor.HandZone.Where(card => card is not Unknown).Concat(actor.BoardZone.Cast<IPlayable>())
            .Concat(actor.GraveyardZone).Concat(actor.SecretZone).Select(card => card.Card.Id);
        foreach (string card in observed) pool.Remove(card);
        var slots = actor.DeckZone.Where(card => card is Unknown)
            .Concat(includeHand ? actor.HandZone.Where(card => card is Unknown) : Enumerable.Empty<IPlayable>()).ToArray();
        if (slots.Length > 0 && fallback.Length == 0)
            throw new InvalidOperationException($"No cards in the deck prior for {actor.BaseClass}.");
        foreach (var slot in slots)
        {
            int index = random.Next(pool.Count == 0 ? fallback.Length : pool.Count);
            string id = pool.Count == 0 ? fallback[index] : pool[index];
            if (pool.Count != 0) pool.RemoveAt(index);
            ReplaceUnknown(null, game, actor, slot, id);
        }
    }

    private static Outcome Rollout(Game world, Route route, int seat, TurnValueModel coach,
        ImportedDeck opponent, ImportedDeck primary, int seed, Counters stats, bool simulateKnownEffects)
    {
        var game = world.CloneExact(history: true);
        bool interrupted = ExecuteSimulatedRoute(game, route, seat);
        var features = TurnValueModel.Features(Seat(game, seat), game.Turn);
        int[] counters = new int[3];
        int replyTurn = game.Turn;
        int plannedTurn = -1;
        var plan = new Queue<BotAction>();
        for (int step = 0; game.State != State.COMPLETE; step++)
        {
            var legal = Legal(game, step);
            bool reply = game.Turn == replyTurn && legal[0].Controller.PlayerId != seat;
            bool usedModel = false;
            var task = reply && coach != null
                ? TurnMove(game, legal, plan, ref plannedTurn, coach, opponent, primary, seed, step, stats,
                    out usedModel, simulateKnownEffects, sampledWorld: true) : null;
            if (usedModel) stats.LearnedReplyPlans++;
            Apply(game, task ?? (reply ? SearchMove(game, legal, counters, simulateKnownEffects, sampledWorld: true)
                : FastMove(game, legal)));
        }
        int winner = Winner(game);
        return new Outcome(features, winner == 0 ? .5 : winner == seat ? 1 : 0, interrupted);
    }

    private static bool ExecuteSimulatedRoute(Game game, Route route, int seat)
    {
        bool interrupted = false;
        foreach (var action in route.Actions)
        {
            if (game.State == State.COMPLETE || game.CurrentPlayer.PlayerId != seat) break;
            var task = Simulation.Legal(game).FirstOrDefault(candidate => action.Equals(BotAction.From(candidate)));
            if (task == null) { interrupted = true; break; }
            Apply(game, task);
        }
        for (int i = 0; game.State != State.COMPLETE && game.CurrentPlayer.PlayerId == seat; i++)
        {
            if (i >= 40) throw new InvalidOperationException("Turn settlement limit exceeded.");
            var legal = Simulation.Legal(game);
            Apply(game, legal.FirstOrDefault(task => task.PlayerTaskType == PlayerTaskType.END_TURN) ?? FastMove(game, legal));
        }
        return interrupted;
    }

    private static (int Winner, int OpeningQuestsOffered, int OpeningQuestsActivated) PlayMatch(ImportedDeck primary, ImportedDeck opponent, int seat, int seed,
        ExperimentMeta meta, ITurnValueModel model, TurnValueModel coach, Counters stats, Game startingState = null,
        int firstStep = 0, Action<Game, PlayerTask, int> observeAction = null, bool simulateKnownEffects = false,
        Action<Game, PlayerTask, int> observeResult = null)
    {
        var game = startingState ?? CreateGame(primary, opponent, seat, seed, meta);
        Queue<BotAction>[] plans = [null, new(), new()];
        int[] turns = [-1, -1, -1];
        int[] counters = new int[3];
        int openingQuestsOffered = 0, openingQuestsActivated = 0;
        for (int step = firstStep; game.State != State.COMPLETE; step++)
        {
            var legal = Legal(game, step);
            int actor = legal[0].Controller.PlayerId;
            bool ours = actor == seat;
            var opening = OpeningQuest(game, legal);
            var task = TurnMove(game, legal, plans[actor], ref turns[actor], ours ? model : coach,
                ours ? primary : opponent, ours ? opponent : primary, seed, step, stats, out bool usedModel, simulateKnownEffects);
            if (!ours && usedModel) stats.LearnedOpponentPlans++;
            task ??= SearchMove(game, legal, counters, simulateKnownEffects);
            observeAction?.Invoke(game, task, step);
            Apply(game, task);
            observeResult?.Invoke(game, task, step);
            if (opening != null)
            {
                openingQuestsOffered++;
                if (Seat(game, actor).SecretZone.ModernQuests.Any(card => card.Card.Id == LostCityQuest)) openingQuestsActivated++;
                else throw new InvalidOperationException("An available Lost City quest did not activate on its opening turn.");
            }
        }
        int expectedQuests = (primary.Main.Any(card => card.Id == LostCityQuest) ? 1 : 0)
            + (opponent.Main.Any(card => card.Id == LostCityQuest) ? 1 : 0);
        if (startingState == null && openingQuestsActivated != expectedQuests)
            throw new InvalidOperationException($"Expected {expectedQuests} Lost City quests on opening turns, got {openingQuestsActivated}.");
        return (Winner(game), openingQuestsOffered, openingQuestsActivated);
    }

    private static PlayerTask TurnMove(Game game, List<PlayerTask> legal, Queue<BotAction> plan, ref int turn,
        ITurnValueModel model, ImportedDeck deck, ImportedDeck enemy, int seed, int step, Counters stats,
        out bool usedModel, bool simulateKnownEffects = false, bool sampledWorld = false)
    {
        usedModel = false;
        if (game.Turn != turn) { plan.Clear(); turn = game.Turn; }
        var opening = OpeningQuest(game, legal);
        if (opening != null) { plan.Clear(); return opening; }
        var task = NextPlannedAction(legal, plan);
        if (task != null || legal.Count < 2 || game.Step == Step.BEGIN_MULLIGAN
            || legal.Any(candidate => candidate is ChooseTask)) return task;
        int seat = legal[0].Controller.PlayerId;
        var view = View(game, seat, Salt(seed, game.Turn, step), simulateKnownEffects, sampledWorld);
        if (view != null)
        {
            var routes = Generate(view, model);
            if (routes.Length != 0)
            {
                var best = model == null ? routes[0] : Rerank(view, routes, deck, enemy, seat, step, seed, model, stats);
                foreach (var action in best.Actions) plan.Enqueue(action);
                task = NextPlannedAction(legal, plan);
                usedModel = task != null && model != null;
            }
        }
        if (task == null) stats.SearchFallbacks++;
        return task;
    }

    private static Route Rerank(FairBotState view, Route[] routes, ImportedDeck primary, ImportedDeck opponent,
        int seat, int step, int seed, ITurnValueModel model, Counters stats)
    {
        var weights = new double[routes.Length];
        int evaluated = 0;
        for (int sample = 0; sample < Worlds; sample++)
        {
            try
            {
                var world = World(view, primary, opponent, seat, Salt(seed, step, sample + 1));
                var scores = routes.Select(route =>
                {
                    var game = world.CloneExact(history: true);
                    ExecuteSimulatedRoute(game, route, seat);
                    if (game.State == State.COMPLETE)
                        return Winner(game) == seat ? 1 : Winner(game) == 0 ? .5 : 0;
                    return model.Predict(TurnValueModel.Features(Seat(game, seat), game.Turn));
                }).ToArray();
                for (int i = 0; i < scores.Length; i++) weights[i] += scores[i];
                evaluated++;
            }
            catch (Exception error) when (UnusableWorld(error))
            {
                stats.FailedWorlds++;
            }
        }
        return evaluated == 0 ? routes[0] : routes[Best(weights)];
    }

    private static bool UnusableWorld(Exception error) => error is InvalidOperationException or ArgumentException
        or KeyNotFoundException or IndexOutOfRangeException or NotImplementedException || FairHistory.IsPrivate(error);

    private static PlayerTask NextPlannedAction(List<PlayerTask> legal, Queue<BotAction> plan)
    {
        if (plan.Count == 0) return null;
        var next = plan.Dequeue();
        var task = legal.FirstOrDefault(candidate => next.Equals(BotAction.From(candidate)));
        if (task == null) plan.Clear();
        return task;
    }

    private static FairOptions SearchViewOptions(bool simulateKnownEffects, bool sampledWorld) => new()
    {
        TrackOwnDeck = true, RemoveOpponentSecrets = true,
        ShowOwnCarriedCards = simulateKnownEffects, MaterializeOwnDeckTriggers = simulateKnownEffects && !sampledWorld
    };

    private static FairBotState View(Game game, int seat, int seed, bool simulateKnownEffects = false, bool sampledWorld = false)
    {
        // Opponent secrets are outside the pilot's sampled world representation.
        if (Seat(game, 3 - seat).SecretZone.Any(card => card.IsSecret)) return null;
        try
        {
            return FairBotState.Create(game, seat, seed, DeckStyle.Control, SearchViewOptions(simulateKnownEffects, sampledWorld));
        }
        catch (NotSupportedException) { return null; }
    }

    private static Route[] Generate(FairBotState view, ITurnValueModel model)
    {
        double Value(FairBotState state)
        {
            double heuristic = state.Evaluate();
            if (model == null || Math.Abs(heuristic) >= 999000) return heuristic;
            double learned = model.Predict(TurnValueModel.Features(Seat(state.FingerprintGame, state.Facts.Own.PlayerId), state.Facts.Turn));
            return heuristic + 24 * (learned - .5);
        }
        var beam = new TurnBeam(view, Value, BeamNodes, BeamWidth, false, dedupe: true, defensiveDiversity: true);
        while (!beam.IsDone) beam.StepNode();
        var end = view.Actions.FirstOrDefault(action => action.Type == PlayerTaskType.END_TURN);
        var routes = beam.ScoredLeaves.Where(line => line.Actions.Count != 0)
            .Select(line => new Route(line.Actions.Last().Type == PlayerTaskType.END_TURN
                ? line.Actions.ToArray() : line.Actions.Append(end).Where(action => action != null).ToArray(), line.Value));
        if (end != null) routes = routes.Append(new Route([end], Value(view)));
        return routes.OrderByDescending(route => route.StaticScore).GroupBy(route => route.Actions[0].WithoutPosition)
            .Select(group => group.First()).Take(MaxRoutes).ToArray();
    }

    private static Game CreateGame(ImportedDeck primary, ImportedDeck opponent, int seat, int seed, ExperimentMeta meta) =>
        ImportedDeck.CreateGame(seat == 1 ? primary : opponent, seat == 1 ? opponent : primary, seed, meta);

    private static Controller Seat(Game game, int seat) => game.Player1.PlayerId == seat ? game.Player1 : game.Player2;
    private static int Winner(Game game) => game.Player1.PlayState == PlayState.WON ? 1 : game.Player2.PlayState == PlayState.WON ? 2 : 0;
    private static int Salt(int seed, int point, int sample) => unchecked(seed * 7919 + point * 104729 + sample * 196613);

    private static List<PlayerTask> Legal(Game game, int step)
    {
        if (game.Turn > 200 || step >= 4000) throw new InvalidOperationException("Simulation turn or action limit exceeded.");
        var legal = Simulation.Legal(game);
        return legal.Count == 0 ? throw new InvalidOperationException("Empty legal-action list.") : legal;
    }

    private static PlayerTask OpeningQuest(Game game, List<PlayerTask> legal) => game.Turn is 1 or 2
        ? legal.FirstOrDefault(task => task.PlayerTaskType == PlayerTaskType.PLAY_CARD && task.Source?.Card.Id == LostCityQuest)
        : null;

    private static PlayerTask FastMove(Game game, List<PlayerTask> legal)
    {
        if (game.Step == Step.BEGIN_MULLIGAN)
        {
            var keep = legal[0].Controller.HandZone.Where(card => card.Card.Id == LostCityQuest)
                .Select(card => card.Id).Order().ToArray();
            return legal.OfType<ChooseTask>().Single(task => task.Choices.SequenceEqual(keep));
        }
        return OpeningQuest(game, legal) ?? LocalBot.Choose(legal);
    }

    private static PlayerTask SearchMove(Game game, List<PlayerTask> legal, int[] counters, bool simulateKnownEffects = false,
        bool sampledWorld = false)
    {
        if (game.Step == Step.BEGIN_MULLIGAN || legal.Count == 1) return FastMove(game, legal);
        var opening = OpeningQuest(game, legal);
        if (opening != null) return opening;
        int seat = legal[0].Controller.PlayerId;
        return BotDriver.Decide(game, seat, DeckStyle.Control,
            view => PilotDecision.From(BotSearch.Choose(view, ReplyBudget)), ref counters[seat],
            new DriverOptions { FairViewFactory = (source, owner, seed, style) => FairBotState.Create(source, owner, seed, style,
                SearchViewOptions(simulateKnownEffects, sampledWorld)) }, legal).Task;
    }

    private static void Apply(Game game, PlayerTask task)
    {
        if (!Simulation.Process(game, task)) throw new InvalidOperationException("Engine rejected a legal action.");
    }

    [UnsafeAccessor(UnsafeAccessorKind.StaticMethod, Name = "ReplaceUnknown")]
    private static extern void ReplaceUnknown(FairBotState _, Game game, Controller player, IPlayable old, string cardId,
        int deckPosition = -1);
}
