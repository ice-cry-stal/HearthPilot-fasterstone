using System.Text.Json;
using SabberStoneCore.Actions;
using SabberStoneCore.Enums;
using SabberStoneCore.Model;
using SabberStoneCore.Model.Entities;
using SabberStoneCore.Tasks.PlayerTasks;

internal static partial class TurnValueExperiment
{
    private const string SeteshCard = "BE_557", SeteshTimer = "BE_557e2", ArmorGolem = "BE_561t";
    private const string Director = "BE_009", TimeWarp = "UNG_028t", Coin = "GAME_005";

    private sealed record ObservedAction(int Step, int Turn, int Seat, int OwnTurn, string Action, string Card, int Cost,
        int Mana, int Armor, string Target);
    private sealed record ArmorConversion(int Turn, int Entity, int Attack, int Health);
    private sealed record ExtraFinish(int Turn, string Source, bool GolemDealtFaceDamage, bool GolemLethal);
    private sealed record ControlAuditGame(int Seed, int Seat, string Opponent, int Winner, int SeteshPlays, int YoggPlays,
        int TimeWarpPlays, int FaceSwings, int GolemLethal, ArmorConversion[] Golems, ExtraFinish[] ExtraTurnKills,
        ObservedAction[] CoinPowers, ObservedAction[] HeroPowers);

    public static int AuditControlWarrior(string[] args)
    {
        if (args.Length != 4)
        {
            Console.Error.WriteLine("Usage: Experiment turn-value-control-audit <model-dir> <coach-run> <deck-list> <output-dir>");
            return 2;
        }
        var meta = ExperimentMeta.Load("black-empire");
        var decks = ReadDecks(args[2], meta);
        var deckIndex = decks.ToDictionary(deck => deck.Label);
        var coaches = LoadCoaches(args[1]);
        using var source = JsonDocument.Parse(File.ReadAllText(Path.Combine(args[0], "evaluation.json")));
        if (source.RootElement.GetProperty("DecisionPolicy").GetString() != DecisionPolicy
            || source.RootElement.GetProperty("Manifest").GetString() != meta.Manifest.Hash)
            throw new InvalidDataException("Evaluation metadata is incompatible with this replay.");
        var pairings = source.RootElement.GetProperty("Results").Deserialize<Duel[]>()
            .Where(duel => duel.Policy == "lightgbm").ToArray();
        using var artifact = JsonDocument.Parse(File.ReadAllText(Path.Combine(args[0], "lightgbm-engine.json")));
        var model = artifact.RootElement.GetProperty("Model").Deserialize<TreeValueModel>();
        var stats = new Counters();
        var games = new List<ControlAuditGame>();
        Directory.CreateDirectory(args[3]);
        using var trace = File.CreateText(Path.Combine(args[3], "actions.jsonl"));
        foreach (var pairing in pairings)
        {
            var opponent = deckIndex[pairing.Opponent];
            var game = CreateGame(decks[0], opponent, pairing.Seat, pairing.Seed, meta);
            var actions = new List<ObservedAction>();
            var golems = new List<ArmorConversion>();
            HashSet<int> timers = [], oldGolems = [];
            int seat = pairing.Seat;
            var result = PlayMatch(decks[0], opponent, seat, pairing.Seed, meta, model, coaches[opponent.Label], stats,
                startingState: game, observeAction: (state, task, step) =>
                {
                    var actor = task.Controller;
                    bool heroPower = task.PlayerTaskType == PlayerTaskType.HERO_POWER;
                    var card = heroPower ? actor.Hero.HeroPower : task.Source;
                    actions.Add(new ObservedAction(step, state.Turn, actor.PlayerId,
                        state.HistoryFacts.Query.TurnsTaken(actor.Id), task.PlayerTaskType.ToString(),
                        card?.Card.Id, card?.Cost ?? 0, actor.RemainingMana, actor.Hero.Armor, task.ActionTarget?.Card.Id));
                    var player = Seat(state, seat);
                    timers = SeteshTimers(player);
                    oldGolems = player.BoardZone.Where(card => card.Card.Id == ArmorGolem).Select(card => card.Id).ToHashSet();
                }, simulateKnownEffects: true, observeResult: (state, _, _) =>
                {
                    var player = Seat(state, seat);
                    if (!timers.Except(SeteshTimers(player)).Any()) return;
                    foreach (var token in player.BoardZone.Where(card => card.Card.Id == ArmorGolem && !oldGolems.Contains(card.Id)))
                        golems.Add(new ArmorConversion(state.Turn, token.Id, token.AttackDamage, token.Health));
                });
            if (result.Winner != pairing.Winner)
                throw new InvalidOperationException($"Replay winner changed for seed {pairing.Seed}, seat {seat}.");

            var row = SummarizeControlGame(game, pairing, actions, golems, result.Winner);
            games.Add(row);
            trace.WriteLine(JsonSerializer.Serialize(new { pairing.Seed, pairing.Seat, pairing.Opponent, row.Winner, actions, golems }));
            if (games.Count % 8 == 0) Console.WriteLine($"Verified {games.Count}/{pairings.Length} LightGBM replays.");
        }
        var report = new
        {
            Games = games.Count, Wins = games.Count(game => game.Winner == game.Seat),
            SeteshGames = games.Count(game => game.SeteshPlays > 0),
            ConversionGames = games.Count(game => game.Golems.Length > 0),
            Conversions = games.Sum(game => game.Golems.Length),
            GolemFaceDamageGames = games.Count(game => game.FaceSwings > 0),
            GolemLethalGames = games.Count(game => game.GolemLethal > 0),
            YoggGames = games.Count(game => game.YoggPlays > 0), TimeWarpGames = games.Count(game => game.TimeWarpPlays > 0),
            ComboFinishes = games.SelectMany(game => game.ExtraTurnKills).ToArray(),
            HeroPowers = games.SelectMany(game => game.HeroPowers.Select(action => (game, action)))
                .GroupBy(pair => pair.action.Seat == pair.game.Seat ? "\u9632\u6218 (LightGBM)" : pair.game.Opponent + " (MLP)")
                .Select(group => new { Player = group.Key, No = group.Count(), Early = group.Count(pair => pair.action.OwnTurn <= 4) }).ToArray(),
            CoinPowerCases = games.SelectMany(game => game.CoinPowers.Select(action => new
                { game.Seed, game.Seat, game.Opponent, Action = action })).ToArray(),
            Details = games
        };
        File.WriteAllText(Path.Combine(args[3], "report.json"), JsonSerializer.Serialize(report, Json));
        return 0;
    }

    private static HashSet<int> SeteshTimers(Controller player) =>
        (player.AppliedEnchantments ?? []).Where(effect => effect.Card.Id == SeteshTimer).Select(effect => effect.Id).ToHashSet();

    private static ControlAuditGame SummarizeControlGame(Game game, Duel pairing, List<ObservedAction> actions,
        List<ArmorConversion> golems, int winner)
    {
        int seat = pairing.Seat;
        var player = Seat(game, seat);
        var query = game.HistoryFacts.Query;
        var plays = query.Plays().Where(play => play.ControllerId == player.Id && play.DefinitionKnown).ToArray();
        int CountPlays(string id) => plays.Count(play => play.DbfId == Cards.FromId(id).AssetId);
        var yoggTurns = plays.Where(play => play.DbfId == Cards.FromId(Director).AssetId).Select(play => play.Turn + 1).ToHashSet();
        var warpTurns = query.Events<ExtraTurnStartedFact>().Where(turn => turn.ControllerId == player.Id
            && game.IdEntityDic.TryGetValue(turn.GrantSourceId, out var source) && source.Card.Id == TimeWarp).Select(turn => turn.Turn).ToHashSet();
        var golemIds = golems.Select(token => token.Entity).ToHashSet();
        var faceHits = query.Damage().Where(hit => hit.VictimId == player.Opponent.Hero.Id
            && golemIds.Contains(hit.SourceId) && hit.Amount > 0).ToArray();
        var lethal = query.Events<HeroFatalFact>().Where(hit => hit.ControllerId == player.Opponent.Id).ToArray();
        var finishes = lethal.Where(hit => golems.Any(golem => golem.Turn <= hit.Turn)
            && (yoggTurns.Contains(hit.Turn) || warpTurns.Contains(hit.Turn)))
            .Select(hit => new ExtraFinish(hit.Turn, yoggTurns.Contains(hit.Turn) ? Director : TimeWarp,
                faceHits.Any(face => face.Turn == hit.Turn), golemIds.Contains(hit.SourceId))).ToArray();
        var powers = actions.Where(action => action.Action == "HERO_POWER").ToArray();
        var coinPowers = actions.Zip(actions.Skip(1)).Where(pair => pair.First.Card == Coin
            && pair.Second.Action == "HERO_POWER" && pair.First.Seat == pair.Second.Seat && pair.First.Turn == pair.Second.Turn
            && pair.First.Mana < pair.Second.Cost).Select(pair => pair.Second).ToArray();
        return new ControlAuditGame(pairing.Seed, seat, pairing.Opponent, winner, CountPlays(SeteshCard), CountPlays(Director),
            CountPlays(TimeWarp), faceHits.Length, lethal.Count(hit => golemIds.Contains(hit.SourceId)),
            golems.ToArray(), finishes, coinPowers, powers);
    }
}
