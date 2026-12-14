using SabberStoneCore.Enums;
using SabberStoneCore.Model;
using SabberStoneCore.Tasks.PlayerTasks;

internal static partial class TurnValueExperiment
{
    public static int AutoStoneHpProbeMine(string[] args) => AutoStoneDuelCore(args, mineHpProbe: true);

    private sealed record AutoHpProbe(int Seed, int Seat, int Turn, string Primary, string Opponent,
        int CardsPlayedThisTurn, int OwnMana, int OwnMaxMana, int OwnHp, int OwnArmor,
        int OwnHandCount, int OwnBoardCount, int OppBoardCount, string HeroPowerId,
        AutoState StateHp, AutoEvent[] EventsHp, AutoState StatePass, AutoEvent[] EventsPass);

    private sealed partial class AutoStoneSeatPolicy
    {
        public AutoHpProbe CaptureHpProbe(Game game, List<PlayerTask> legal, string opponent)
        {
            var own = game.CurrentPlayer;
            if (own.PlayerId != actor || game.Step != Step.MAIN_ACTION || own.Choice != null || legal.Count != 2)
                return null;
            var hp = legal.Find(task => task.PlayerTaskType == PlayerTaskType.HERO_POWER);
            var pass = legal.Find(task => task.PlayerTaskType == PlayerTaskType.END_TURN);
            if (hp == null || pass == null) return null;

            int worldSeed = search.UseBeamEv ? Salt(seed, actor, game.Turn, 0) : Salt(seed, actor, game.Turn);
            var root = FairBotState.Create(game, actor, worldSeed, DeckStyle.Control,
                new FairOptions { TrackOwnDeck = true, Observations = trace.Ledger(actor), RemoveOpponentSecrets = true,
                    MaterializeOwnDeckTriggers = true, ExplicitOwnDeck = explicitOwnDeck,
                    ShowOwnCarriedCards = true, ShowPublicCaptures = true });
            var rootLog = trace.Log(actor);
            var hpLog = rootLog.Clone();
            var passLog = rootLog.Clone();

            var hpState = ApplyProbeAction(root, hpLog, BotAction.From(hp));
            var hpEnd = V7SearchTasks(hpState).Single(task => task.PlayerTaskType == PlayerTaskType.END_TURN);
            hpState = ApplyProbeAction(hpState, hpLog, BotAction.From(hpEnd));
            var passState = ApplyProbeAction(root, passLog, BotAction.From(pass));

            return new AutoHpProbe(seed, actor, game.Turn, deck.Label, opponent, own.NumCardsPlayedThisTurn,
                own.RemainingMana, own.BaseMana, own.Hero.Health, own.Hero.Armor, own.HandZone.Count,
                own.BoardZone.Count, own.Opponent.BoardZone.Count, AutoCardId(hp.Source ?? own.Hero.HeroPower),
                SimulationSample(hpState, hpLog, out _, needPointers: false), hpLog.Recent(),
                SimulationSample(passState, passLog, out _, needPointers: false), passLog.Recent());
        }

        private static FairBotState ApplyProbeAction(FairBotState state, AutoEventLog log, BotAction move)
        {
            var task = V7SearchTasks(state).Single(move.Matches);
            var action = log.Before(state.FingerprintGame, task);
            var next = state.ApplyLegal(move);
            log.After(next.FingerprintGame, action);
            return next;
        }
    }
}
