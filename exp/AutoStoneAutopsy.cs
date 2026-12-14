extern alias simulator;
using System.Text;
using System.Text.Json;
using SabberStoneCore.Enums;
using SabberStoneCore.Model;
using SabberStoneCore.Model.Entities;
using SabberStoneCore.Tasks.PlayerTasks;
using Simulation = simulator::HsSim.Simulation;

internal static partial class TurnValueExperiment
{
    private sealed record AutopsyEnd(int Mana, int MinionAttacks, int MinionFaceAttacks, int MinionAttackDamage,
        bool HeroAttack, bool HeroFaceAttack, int HeroAttackDamage, bool HeroPower, string PowerId, int PowerCost,
        int NoCoin, int Minions, string[] PlayableCards, int Locations, int OwnHp, int OppHp, int OwnAttack,
        int OppAttack, int Taunts, int TauntHealth, string[] OwnBoard, string[] OppBoard);

    private sealed record AutoAutopsyTurn
    {
        public int Seed { get; init; }
        public int Seat { get; init; }
        public int Winner { get; set; }
        public bool R5Won => Winner == Seat;
        public bool ActorWon => Winner == ActorSeat;
        public int GameTurns { get; set; }
        public int Turn { get; init; }
        public int PlayerTurn { get; init; }
        public string Side => ActorSeat == Seat ? "R5" : "v5";
        public int ActorSeat { get; init; }
        public string Deck { get; init; }
        public string OppDeck { get; init; }
        public int StartMana { get; init; }
        public int StartBaseMana { get; init; }
        public int StartOwnEffHp { get; init; }
        public int StartOppEffHp { get; init; }
        public int StartOwnHandCount => StartOwnHandCardIds.Length;
        public int StartOppHandCount { get; init; }
        public int StartOwnBoardCount => StartOwnBoard.Length;
        public int StartOwnBoardAtk { get; init; }
        public int StartOppBoardCount => StartOppBoard.Length;
        public int StartOppBoardAtk { get; init; }
        public string[] StartOwnHandCardIds { get; init; }
        public string[] StartOwnBoard { get; init; }
        public string[] StartOppBoard { get; init; }
        public string[] Actions { get; set; } = [];
        public int ActionCount => Actions.Length;
        public int ChoiceCount { get; set; }
        public bool EndedByTerminal { get; set; }
        public bool V7LethalHitThisTurn { get; set; }
        public bool LethalBoostThisTurn { get; set; }

        internal AutopsyEnd End { get; set; }
        public int UnspentMana => End?.Mana ?? 0;
        public int UnusedAttacks => UnusedMinionAttacks + (UnusedHeroAttack ? 1 : 0);
        public int UnusedMinionAttacks => End?.MinionAttacks ?? 0;
        public int UnusedMinionFaceAttacks => End?.MinionFaceAttacks ?? 0;
        public int UnusedMinionAttackDmg => End?.MinionAttackDamage ?? 0;
        public bool UnusedHeroAttack => End?.HeroAttack ?? false;
        public bool UnusedHeroFaceAttack => End?.HeroFaceAttack ?? false;
        public int UnusedHeroAttackDmg => End?.HeroAttackDamage ?? 0;
        public int UnusedAttackDmg => UnusedMinionAttackDmg + UnusedHeroAttackDmg;
        public bool UnusedHeroPower => End?.HeroPower ?? false;
        public string HeroPowerCardId => End?.PowerId ?? "";
        public int HeroPowerCost => End?.PowerCost ?? 0;
        public int PlayableHandCardsAtEnd => PlayableHandCardIds.Length;
        public int PlayableHandCardsNoCoin => End?.NoCoin ?? 0;
        public int PlayableMinionsAtEnd => End?.Minions ?? 0;
        public string[] PlayableHandCardIds => End?.PlayableCards ?? [];
        public int UnusedLocationsAtEnd => End?.Locations ?? 0;
        public int EndOwnEffHp => End?.OwnHp ?? 0;
        public int EndOppEffHp => End?.OppHp ?? 0;
        public int EndOwnBoardCount => EndOwnBoard.Length;
        public int EndOwnBoardAtk => End?.OwnAttack ?? 0;
        public int EndOppBoardCount => EndOppBoard.Length;
        public int EndOppBoardAtk => End?.OppAttack ?? 0;
        public int EndOwnTauntCount => End?.Taunts ?? 0;
        public int EndOwnTauntHealth => End?.TauntHealth ?? 0;
        public string[] EndOwnBoard => End?.OwnBoard ?? [];
        public string[] EndOppBoard => End?.OppBoard ?? [];

        public bool LethalBoundPlausibleAtStart { get; set; }
        public bool LethalSolverCheckedAtStart { get; set; }
        public string LethalSolverOutcomeAtStart { get; set; } = "Skipped";
        public int LethalSolverNodesAtStart { get; set; }
        public string[] LethalSolverLineAtStart { get; set; } = [];
        public bool MissedLethalAtTurnStart => LethalSolverOutcomeAtStart == "Found";
        public bool MissedLethalAtEndOfTurn { get; set; }
        public string[] LethalSolverLineAtEnd { get; set; } = [];
        public bool MissedLethal => MissedLethalAtTurnStart || MissedLethalAtEndOfTurn;

        public bool DiedNextTurn { get; set; }
        public int EndOppKnownBoardRawDmg { get; set; }
        public bool OppKnownBoardLethal { get; set; }
        public bool OppKnownBoardNoHpLethal { get; set; }
        public string[] OppKnownBoardLethalLine { get; set; } = [];
        public bool OppPlayedCardForKill { get; set; }
        public string[] OppKillActions { get; set; }
        public bool AvoidableBoardLethal { get; set; }
        public bool AvoidableBoardLethalFatal => DiedNextTurn && AvoidableBoardLethal;
        public bool PreventedByOwnLethal => OppKnownBoardLethal && MissedLethalAtTurnStart;
        public string[] PreventingLine { get; set; } = [];
        public int DefenseSearchNodes { get; set; }
        public int TelemetryErrorCount { get; set; }
        public string TelemetryError { get; set; }
    }

    private static int AutopsyHp(Controller player) => (int)Math.Clamp(
        (long)player.Hero.Health + player.Hero.Armor, int.MinValue, int.MaxValue);

    private static int ClampBoardTotal(long total) => (int)Math.Clamp(total, 0, int.MaxValue / 4);

    private static int AutopsyAttack(Controller player) => ClampBoardTotal(player.BoardZone.Sum(m => (long)m.AttackDamage));

    private static string[] AutopsyBoard(Controller player) => player.BoardZone.Slots
        .Select(card => card is Minion m
            ? $"{m.Card.Id} {m.AttackDamage}/{m.Health}" +
                (m.HasTaunt ? " Taunt" : "") + (m.HasDivineShield ? " DS" : "") + (m.IsFrozen ? " Frozen" : "")
            : $"{card.Card.Id} (Location, {((BoardObject)card).Durability} durability)").ToArray();

    private static AutopsyEnd AutopsyReadEnd(Controller own, List<PlayerTask> legal)
    {
        var opp = own.Opponent;
        var tasks = legal.Where(t => t.Controller.PlayerId == own.PlayerId).ToArray();
        var minionAttacks = tasks.Where(t => t.PlayerTaskType == PlayerTaskType.MINION_ATTACK)
            .GroupBy(t => t.Source.Id).ToArray();
        var heroAttacks = tasks.Where(t => t.PlayerTaskType == PlayerTaskType.HERO_ATTACK).ToArray();
        var power = tasks.FirstOrDefault(t => t.PlayerTaskType == PlayerTaskType.HERO_POWER);
        var heroPower = power?.Source ?? own.Hero.HeroPower;
        var cards = tasks.Where(t => t.PlayerTaskType == PlayerTaskType.PLAY_CARD && t.Source?.Zone == own.HandZone)
            .Select(t => t.Source).DistinctBy(c => c.Id).OrderBy(c => c.ZonePosition).ToArray();
        var taunts = own.BoardZone.Where(m => m.HasTaunt && !m.IsDormant && !m.Untouchable).ToArray();
        return new(own.RemainingMana, minionAttacks.Length,
            minionAttacks.Count(g => g.Any(t => t.ActionTarget == opp.Hero)),
            minionAttacks.Sum(g => ((Minion)g.First().Source).AttackDamage),
            heroAttacks.Length != 0, heroAttacks.Any(t => t.ActionTarget == opp.Hero),
            heroAttacks.Length == 0 ? 0 : own.Hero.AttackDamage, power != null, heroPower.Card.Id, heroPower.Cost,
            cards.Count(c => c.Card.Id != "GAME_005"), cards.Count(c => c is Minion),
            cards.Select(c => c.Card.Id).ToArray(),
            tasks.Where(t => t.PlayerTaskType == PlayerTaskType.ACTIVATE_LOCATION).Select(t => t.Source.Id).Distinct().Count(),
            AutopsyHp(own), AutopsyHp(opp), AutopsyAttack(own), AutopsyAttack(opp), taunts.Length,
            taunts.Sum(m => m.Health), AutopsyBoard(own), AutopsyBoard(opp));
    }

    private static int AutopsyRawDamage(Controller attacker)
    {
        int RemainingSwings(Character c)
        {
            int limit = c[GameTag.MEGA_WINDFURY] > 0 ? 4 : c.HasWindfury ? 2 : 1;
            return c.IsExhausted || c.IsFrozen ? 0 : limit - Math.Clamp(c.NumAttacksThisTurn, 0, limit);
        }

        long damage = attacker.BoardZone.Where(m => !m.IsDormant && !m.Untouchable)
            .Sum(m => (long)Math.Max(0, m.AttackDamage) * RemainingSwings(m));
        var hero = attacker.Hero;
        int heroSwings = RemainingSwings(hero);
        damage += (long)Math.Max(0, hero.AttackDamage) * heroSwings;
        if (!attacker.HeroPowerDisabled)
            foreach (var power in attacker.HeroPowers)
                if (!power.IsExhausted && power.Cost <= attacker.RemainingMana)
                    damage += power.Card.Id switch
                    {
                        "CS2_034" or "HERO_08bp" => 1,
                        "DS1h_292" or "HERO_05bp" or "AT_132_MAGE" or "HERO_08bp2" => 2,
                        "AT_132_HUNTER" or "HERO_05bp2" => 3,
                        "CS2_017" or "HERO_10bp" => heroSwings,
                        "AT_132_DRUID" or "HERO_10bp2" => 2 * heroSwings,
                        "CS2_083b" when hero.Weapon == null => Math.Min(2, heroSwings),
                        "AT_132_ROGUE" when hero.Weapon == null => 2 * Math.Min(2, heroSwings),
                        "HERO_11bp" when !attacker.BoardZone.IsFull => 1,
                        "HERO_11bp2" when !attacker.BoardZone.IsFull => 2,
                        _ => 0
                    };
        return ClampBoardTotal(damage);
    }

    private static void AutopsyCheckOutputPaths(string gamePath, string turnPath)
    {
        var comparison = OperatingSystem.IsWindows() ? StringComparison.OrdinalIgnoreCase : StringComparison.Ordinal;
        if (string.Equals(Path.GetFullPath(gamePath), Path.GetFullPath(turnPath), comparison))
            throw new ArgumentException("turn_log and out must refer to distinct files.");
    }

    private static (StreamWriter Game, StreamWriter Turn) AutopsyOpenOutputs(string gamePath, string turnPath)
    {
        AutopsyCheckOutputPaths(gamePath, turnPath);
        Directory.CreateDirectory(Path.GetDirectoryName(Path.GetFullPath(gamePath))!);
        Directory.CreateDirectory(Path.GetDirectoryName(Path.GetFullPath(turnPath))!);
        // Exclusive opens also catch filesystem aliases before either existing file is truncated.
        var gameFile = new FileStream(gamePath, FileMode.OpenOrCreate, FileAccess.Write, FileShare.None);
        FileStream turnFile = null;
        try
        {
            turnFile = new FileStream(turnPath, FileMode.OpenOrCreate, FileAccess.Write, FileShare.None);
            gameFile.SetLength(0);
            turnFile.SetLength(0);
            return (new StreamWriter(gameFile), new StreamWriter(turnFile));
        }
        catch
        {
            turnFile?.Dispose();
            gameFile.Dispose();
            throw;
        }
    }

    private sealed class AutoAutopsyTracker(int seed, int seat, string primary, string opponent,
        AutoMatchTrace trace, AutoStoneSeatPolicy learner, int lethalCap, int defenseCap)
    {
        private sealed class CapturedTurn(AutoAutopsyTurn row)
        {
            internal readonly AutoAutopsyTurn Row = row;
            internal readonly List<string> Actions = [];
            internal Game Start, BeforeEnd;
            // Observe returns a new ledger at each boundary. Keep the observation from this exact snapshot.
            internal OwnDeckLedger StartLedger, EndLedger;
            internal bool PlayedCard;
        }

        private readonly List<CapturedTurn> turns = [];
        private readonly int[] playerTurns = new int[3];
        private readonly SrbRenderCards cards = new();
        private CapturedTurn active;
        private int seenLethalHits, seenBoostHits;

        private CapturedTurn Begin(Game game, bool captureLedger)
        {
            var own = game.CurrentPlayer;
            var opp = own.Opponent;
            int actor = own.PlayerId;
            active = new(new AutoAutopsyTurn
            {
                Seed = seed, Seat = seat, Turn = game.Turn, PlayerTurn = ++playerTurns[actor],
                ActorSeat = actor, Deck = actor == seat ? primary : opponent, OppDeck = actor == seat ? opponent : primary,
                StartMana = own.RemainingMana, StartBaseMana = own.BaseMana, StartOwnEffHp = AutopsyHp(own),
                StartOppEffHp = AutopsyHp(opp), StartOwnHandCardIds = own.HandZone.Select(AutoCardId).ToArray(),
                StartOppHandCount = opp.HandZone.Count, StartOwnBoardAtk = AutopsyAttack(own),
                StartOppBoardAtk = AutopsyAttack(opp), StartOwnBoard = AutopsyBoard(own), StartOppBoard = AutopsyBoard(opp)
            });
            turns.Add(active);
            if (captureLedger)
            {
                active.StartLedger = trace.Ledger(actor);
                active.Start = game;
            }
            return active;
        }

        private static bool IsTurn(CapturedTurn entry, Game game) =>
            entry != null && entry.Row.Turn == game.Turn && entry.Row.ActorSeat == game.CurrentPlayer.PlayerId;

        public void ObserveDecision(Game game, List<PlayerTask> legal, PlayerTask task)
        {
            if (game.Step == Step.BEGIN_MULLIGAN) return;
            try
            {
                // Rendering and reading stats can fill the engine's lazy caches. Read them only on a clone.
                var snapshot = game.CloneExact(history: true);
                if (!IsTurn(active, game)) Begin(snapshot, captureLedger: true);
                int actor = task.Controller.PlayerId;
                bool ownAction = actor == active.Row.ActorSeat;
                var type = task.PlayerTaskType;
                if (type == PlayerTaskType.CHOOSE) active.Row.ChoiceCount++;
                if (ownAction && type == PlayerTaskType.PLAY_CARD) active.PlayedCard = true;
                if (actor == seat && ownAction && learner != null)
                {
                    active.Row.V7LethalHitThisTurn |= learner.LethalHits > seenLethalHits;
                    active.Row.LethalBoostThisTurn |= learner.LethalBoostHits > seenBoostHits;
                }
                if (learner != null)
                {
                    seenLethalHits = learner.LethalHits;
                    seenBoostHits = learner.LethalBoostHits;
                }

                if (ownAction && type == PlayerTaskType.END_TURN)
                {
                    active.Row.End = AutopsyReadEnd(Seat(snapshot, actor), AutopsyCloneTasks(snapshot, legal));
                    active.EndLedger = trace.Ledger(actor);
                    active.BeforeEnd = snapshot;
                }
                var move = BotAction.From(task);
                var cloneTask = Simulation.Legal(snapshot).FirstOrDefault(t => t.Controller.PlayerId == actor &&
                    move.Equals(BotAction.From(t)));
                active.Actions.Add(cloneTask == null ? move.ToString() : AutopsyRender(snapshot, cloneTask, cards));
            }
            catch (Exception error) when (error is not OutOfMemoryException)
            {
                if (IsTurn(active, game)) AutopsyError(active.Row, "capture", error);
            }
        }

        public void AfterTask(Game game)
        {
            if (game.State != State.COMPLETE || active == null) return;
            try
            {
                if (!IsTurn(active, game)) Begin(game.CloneExact(history: true), captureLedger: false);
                active.Row.EndedByTerminal = true;
                active.Row.End = null;
                active.BeforeEnd = null;
            }
            catch (Exception error) when (error is not OutOfMemoryException)
            {
                AutopsyError(active.Row, "terminal capture", error);
            }
        }

        public IEnumerable<AutoAutopsyTurn> OnGameFinished(int winner, int gameTurns)
        {
            foreach (var entry in turns)
            {
                entry.Row.Winner = winner;
                entry.Row.GameTurns = gameTurns;
                entry.Row.Actions = entry.Actions.ToArray();
            }
            for (int i = 0; i < turns.Count; i++)
            {
                var entry = turns[i];
                var row = entry.Row;
                bool wonThisTurn = row.EndedByTerminal && row.ActorWon;
                int actor = row.ActorSeat;
                int fairSeed = Salt(seed, actor, row.Turn);
                if (entry.Start != null)
                    AutopsyGuard(row, "start lethal", () =>
                    {
                        var fair = SrbFair(entry.Start, actor, fairSeed, entry.StartLedger);
                        row.LethalBoundPlausibleAtStart = LethalBound.Plausible(fair.Facts);
                        if (wonThisTurn || !(row.LethalBoundPlausibleAtStart || row.StartOppEffHp <= 18)) return;
                        row.LethalSolverCheckedAtStart = true;
                        row.LethalSolverOutcomeAtStart = "Incomplete";
                        var result = LethalSolver.Find(fair, lethalCap);
                        row.LethalSolverOutcomeAtStart = result.Outcome.ToString();
                        row.LethalSolverNodesAtStart = result.Nodes;
                        row.LethalSolverLineAtStart = AutopsyRenderFair(fair, result.Line);
                    });
                if (entry.BeforeEnd != null)
                    AutopsyGuard(row, "end lethal", () =>
                    {
                        var fair = SrbFair(entry.BeforeEnd, actor, fairSeed, entry.EndLedger);
                        if (!LethalBound.Plausible(fair.Facts)) return;
                        var result = LethalSolver.Find(fair, 1500);
                        row.MissedLethalAtEndOfTurn = result.Outcome == LethalOutcome.Found;
                        row.LethalSolverLineAtEnd = AutopsyRenderFair(fair, result.Line);
                    });

                var next = i + 1 < turns.Count ? turns[i + 1] : null;
                if (next != null && next.Row.ActorSeat == 3 - actor && next.Row.Turn == row.Turn + 1)
                    AnalyzeReply(entry, next);
                entry.Start = entry.BeforeEnd = null;
                entry.StartLedger = entry.EndLedger = null;
                yield return row;
            }
        }

        private void AnalyzeReply(CapturedTurn entry, CapturedTurn next)
        {
            var row = entry.Row;
            int attacker = next.Row.ActorSeat;
            row.DiedNextTurn = next.Row.EndedByTerminal && row.Winner == attacker && next.Row.Turn == row.GameTurns;
            if (row.DiedNextTurn)
            {
                row.OppPlayedCardForKill = next.PlayedCard;
                row.OppKillActions = next.Row.Actions;
            }
            if (next.Start == null) return;
            AutopsyGuard(row, "reply damage", () => row.EndOppKnownBoardRawDmg = AutopsyRawDamage(Seat(next.Start, attacker)));
            if (!row.DiedNextTurn && row.EndOppKnownBoardRawDmg < row.EndOwnEffHp) return;
            AutopsyGuard(row, "board lethal", () =>
            {
                var result = BoardOnlyLethalSearch(next.Start, attacker, seed, next.StartLedger, true, 1500);
                row.OppKnownBoardLethal = result.Found;
                row.OppKnownBoardLethalLine = result.Line;
            });
            AutopsyGuard(row, "board lethal without hero power", () =>
            {
                row.OppKnownBoardNoHpLethal = BoardOnlyLethalSearch(next.Start, attacker, seed, next.StartLedger, false, 1500).Found;
            });
            if (row.OppKnownBoardLethal && entry.Start != null)
                AutopsyGuard(row, "defense", () =>
                {
                    var result = FindPreventingBoardLethalPlan(entry.Start, row.ActorSeat, entry.StartLedger,
                        seed, row.Turn, allowOppHeroPower: true, maxNodes: defenseCap);
                    row.AvoidableBoardLethal = result.Found;
                    row.DefenseSearchNodes = result.Nodes;
                    row.PreventingLine = result.Line;
                });
        }
    }

    private static void AutopsyGuard(AutoAutopsyTurn row, string stage, Action analyze)
    {
        try { analyze(); }
        catch (Exception error) when (error is not OutOfMemoryException) { AutopsyError(row, stage, error); }
    }

    private static List<PlayerTask> AutopsyCloneTasks(Game snapshot, List<PlayerTask> legal)
    {
        var keys = legal.Select(t => (t.Controller.PlayerId, BotAction.From(t))).ToHashSet();
        return Simulation.Legal(snapshot).Where(t => keys.Contains((t.Controller.PlayerId, BotAction.From(t)))).ToList();
    }

    private static void AutopsyError(AutoAutopsyTurn row, string stage, Exception error)
    {
        row.TelemetryErrorCount++;
        row.TelemetryError ??= $"{stage}: {error.GetType().Name}: {error.Message}";
    }

    private static string AutopsyRender(Game game, PlayerTask task, SrbRenderCards cards)
    {
        try { return SrbRenderTask(game, task.Controller.PlayerId, task, cards); }
        catch (InvalidDataException) { return BotAction.From(task).ToString(); }
    }

    private static string[] AutopsyRenderFair(FairBotState root, IReadOnlyList<BotAction> line)
    {
        // A verified line can refer to a sampled entity absent in the display world.
        // If so, retain the BotAction text for the remaining steps.
        var cards = new SrbRenderCards();
        var rendered = line.Select(a => a.ToString()).ToArray();
        var state = root;
        for (int i = 0; i < line.Count; i++)
        {
            var action = line[i];
            try
            {
                var game = state.FingerprintGame;
                var task = Simulation.Legal(game).FirstOrDefault(t => t.Controller.PlayerId == state.Facts.Own.PlayerId &&
                    action.Equals(BotAction.From(t)));
                if (task == null) break;
                rendered[i] = AutopsyRender(game, task, cards);
                if (i + 1 < line.Count) state = state.Apply(action);
            }
            catch (Exception error) when (error is not OutOfMemoryException) { break; }
        }
        return rendered;
    }

    private sealed record AutopsyBoardResult(LethalOutcome Outcome, string[] Line, int Nodes)
    {
        public bool Found => Outcome == LethalOutcome.Found;
    }

    private sealed record AutopsyBoardMove(BotAction Action, string Source, string Target, string Choice)
    {
        public static AutopsyBoardMove From(Game game, PlayerTask task) => new(BotAction.From(task),
            task.Source?.Card.Id, task.ActionTarget?.Card.Id,
            task is ChooseTask pick ? string.Join(",", pick.Choices.Select(id => game.IdEntityDic[id].Card.Id)) : "");
    }

    private static bool AutopsyBoardAllowed(PlayerTaskType type, bool allowHeroPower, bool boardChoice) =>
        type is PlayerTaskType.MINION_ATTACK or PlayerTaskType.HERO_ATTACK or PlayerTaskType.ACTIVATE_LOCATION ||
        (allowHeroPower && type == PlayerTaskType.HERO_POWER) || (boardChoice && type == PlayerTaskType.CHOOSE);

    private static bool AutopsyBoardChoice(Game game, int attacker, PlayerTaskType last) =>
        Seat(game, attacker).Choice != null &&
        last is PlayerTaskType.ACTIVATE_LOCATION or PlayerTaskType.HERO_POWER or PlayerTaskType.CHOOSE;

    private static AutopsyBoardResult BoardOnlyLethalSearch(Game oppTurnStartGame, int oppSeat, int seed,
        OwnDeckLedger oppLedger, bool allowHeroPower, int cap)
    {
        // Board replay requires no own-deck sampling. Preserve the defender's actual (or fair branch's known) Secrets.
        _ = oppLedger;
        const int maxDepth = 14;
        int turn = oppTurnStartGame.Turn, nodes = 0;
        bool incomplete = false;
        var cards = new SrbRenderCards();
        var path = new List<(AutopsyBoardMove Move, string Text)>(maxDepth);
        string[] line = [];

        Game Sample(int sample)
        {
            var game = oppTurnStartGame.CloneExact(history: true);
            game.Reseed(Salt(seed, turn, sample));
            return game;
        }

        bool OnAttackersTurn(Game game) => game.State != State.COMPLETE &&
            game.Turn == turn && game.CurrentPlayer.PlayerId == oppSeat;

        PlayerTask[] Allowed(Game game, bool boardChoice) => Simulation.Legal(game)
            .Where(t => t.Controller.PlayerId == oppSeat && AutopsyBoardAllowed(t.PlayerTaskType, allowHeroPower, boardChoice))
            .ToArray();

        bool Replay()
        {
            for (int sample = 1; sample <= 4; sample++)
            {
                var game = Sample(sample);
                bool boardChoice = false;
                foreach (var (move, _) in path)
                {
                    if (!OnAttackersTurn(game)) break;
                    var task = Allowed(game, boardChoice).FirstOrDefault(t => move == AutopsyBoardMove.From(game, t));
                    if (task == null) break;
                    Apply(game, task);
                    boardChoice = AutopsyBoardChoice(game, oppSeat, move.Action.Type);
                }
                if (Winner(game) != oppSeat) return false;
            }
            return true;
        }

        bool Visit(Game game, bool boardChoice)
        {
            if (nodes >= cap)
            {
                incomplete = true;
                return false;
            }
            nodes++;
            if (Winner(game) == oppSeat)
            {
                if (!Replay())
                {
                    // A sampled win with a refuted replay is inconclusive for a defensive certificate.
                    incomplete = true;
                    return false;
                }
                line = path.Select(p => p.Text).ToArray();
                return true;
            }
            if (!OnAttackersTurn(game))
            {
                if (game.State != State.COMPLETE) incomplete = true;
                return false;
            }

            var attacker = Seat(game, oppSeat);
            if (attacker.Opponent.Choice != null || (attacker.Choice != null &&
                (!boardChoice || attacker.Choice.Choices.Any(id => game.IdEntityDic[id] is Unknown))))
            {
                incomplete = true;
                return false;
            }
            var tasks = Allowed(game, boardChoice);
            if (tasks.Length == 0) return false;
            if (path.Count >= maxDepth)
            {
                incomplete = true;
                return false;
            }
            foreach (var task in tasks.OrderBy(t => t.PlayerTaskType switch
                {
                    PlayerTaskType.CHOOSE => 0,
                    PlayerTaskType.HERO_POWER or PlayerTaskType.ACTIVATE_LOCATION => 3,
                    _ when t.ActionTarget == attacker.Opponent.Hero => 1,
                    _ when t.ActionTarget is Minion { HasTaunt: true } => 2,
                    _ => 4
                }))
            {
                if (nodes >= cap)
                {
                    incomplete = true;
                    break;
                }
                var child = game.CloneExact(history: true);
                var move = AutopsyBoardMove.From(game, task);
                var childTask = move.Action.Resolve(Simulation.Legal(child));
                path.Add((move, AutopsyRender(game, task, cards)));
                Apply(child, childTask);
                if (Visit(child, AutopsyBoardChoice(child, oppSeat, move.Action.Type))) return true;
                path.RemoveAt(path.Count - 1);
            }
            return false;
        }

        bool found = Visit(Sample(1), boardChoice: false);
        return new(found ? LethalOutcome.Found : incomplete ? LethalOutcome.Incomplete : LethalOutcome.None, line, nodes);
    }

    private sealed record AutopsyDefenseNode(FairBotState State, AutopsyDefenseNode Parent, BotAction Action, int Depth);

    private static bool AutopsyUnknownOwnCards(FairFacts facts) =>
        facts.Own.Hand.Concat(facts.Own.Board).Concat(facts.Own.Locations).Any(c => c.Unknown);

    private static int AutopsyDefenseThreat(Controller own) => AutopsyAttack(own.Opponent) +
        (own.Opponent.Hero.Weapon?.AttackDamage ?? 0) - AutopsyHp(own) -
        own.BoardZone.Where(m => m.HasTaunt && !m.IsDormant && !m.Untouchable).Sum(m => m.Health);

    private static string AutopsyDefenseKey(Game game, int actor)
    {
        var own = Seat(game, actor);
        var key = new StringBuilder();
        foreach (Controller ctrl in new[] { own, own.Opponent })
        {
            key.Append('|').Append(ctrl.RemainingMana).Append(':').Append(ctrl.Hero.Health).Append(':').Append(ctrl.Hero.Armor)
                .Append(':').Append(ctrl.Hero.AttackDamage).Append(':').Append(ctrl.Hero.IsFrozen)
                .Append(':').Append(ctrl.Hero.NumAttacksThisTurn).Append(':').Append(ctrl.Hero.Weapon?.Card.Id)
                .Append(':').Append(ctrl.Hero.Weapon?.AttackDamage).Append(':').Append(ctrl.Hero.Weapon?.Durability);
            foreach (var power in ctrl.HeroPowers)
                key.Append('/').Append(power.Card.Id).Append(':').Append(power.Cost).Append(':').Append(power.IsExhausted);
            foreach (var card in ctrl.BoardZone.Slots)
            {
                key.Append('/').Append(card.Card.Id).Append(':').Append(card.Id).Append(':').Append(card.IsExhausted);
                if (card is Minion m)
                    key.Append(':').Append(m.AttackDamage).Append(':').Append(m.Health).Append(':').Append(m.HasTaunt)
                        .Append(':').Append(m.HasDivineShield).Append(':').Append(m.IsFrozen).Append(':').Append(m.NumAttacksThisTurn);
                else if (card is BoardObject location)
                    key.Append(':').Append(location.Durability).Append(':').Append(location.Location.UsesCompleted)
                        .Append(':').Append(location.Location.Stage).Append(':').Append(location.Location.ConditionLocked)
                        .Append(':').Append(location[GameTag.LOCATION_ACTION_COOLDOWN]);
            }
        }
        foreach (var card in own.HandZone.OrderBy(c => c.Card.Id, StringComparer.Ordinal).ThenBy(c => c.Id))
            key.Append('|').Append(card.Card.Id).Append(':').Append(card.Cost).Append(':').Append(card.Id);
        foreach (var secret in own.SecretZone) key.Append('|').Append(secret.Card.Id);
        if (own.Choice != null)
            foreach (int id in own.Choice.Choices) key.Append('?').Append(id).Append(':').Append(game.IdEntityDic[id].Card.Id);
        return key.ToString();
    }

    private static readonly string[] AutopsyDefensiveCardTerms =
        ["restore", "armor", "freeze", "destroy", "damage", "silence", "transform"];

    private static int AutopsyDefenseOrder(Game game, BotAction action)
    {
        switch (action.Type)
        {
            case PlayerTaskType.CHOOSE:
                return 0;
            case PlayerTaskType.PLAY_CARD:
                var source = (IPlayable)game.IdEntityDic[action.Source];
                var description = source.Card.Text ?? "";
                return source[GameTag.TAUNT] > 0 || source.HasLifeSteal ||
                    AutopsyDefensiveCardTerms.Any(word => description.Contains(word, StringComparison.OrdinalIgnoreCase)) ? 1 : 4;
            case PlayerTaskType.HERO_POWER:
            case PlayerTaskType.ACTIVATE_LOCATION:
                return 2;
            case PlayerTaskType.MINION_ATTACK:
            case PlayerTaskType.HERO_ATTACK:
                return game.IdEntityDic[action.Target] is Minion ? 3 :
                    game.IdEntityDic[action.Source] is IPlayable { HasLifeSteal: true } ? 2 : 5;
            default:
                return 4;
        }
    }

    private static (bool Found, string[] Line, int Nodes) FindPreventingBoardLethalPlan(Game turnStartClone,
        int actor, OwnDeckLedger ledger, int seed, int turn, bool allowOppHeroPower, int maxNodes = 2500,
        int boardCap = 1000)
    {
        var (root, line, nodes) = FindPreventingBoardLethalActions(turnStartClone, actor, ledger, seed, turn,
            allowOppHeroPower, maxNodes, boardCap);
        return (line.Length > 0, line.Length == 0 ? [] : AutopsyRenderFair(root, line), nodes);
    }

    private static (FairBotState Root, BotAction[] Line, int Nodes) FindPreventingBoardLethalActions(Game turnStartClone,
        int actor, OwnDeckLedger ledger, int seed, int turn, bool allowOppHeroPower, int maxNodes, int boardCap = 1000)
    {
        var root = SrbFair(turnStartClone, actor, Salt(seed, actor, turn), ledger);
        var frontier = new PriorityQueue<AutopsyDefenseNode, (int Threat, int Depth, long Order)>();
        var seen = new Dictionary<string, int>(StringComparer.Ordinal);
        long order = 0;
        int nodes = 0;
        frontier.Enqueue(new(root, null, null, 0), (0, 0, order++));
        while (nodes < maxNodes && frontier.TryDequeue(out var node, out _))
        {
            var state = node.State;
            var facts = state.Facts;
            if (facts.Turn != turn || !state.CanExpand || AutopsyUnknownOwnCards(facts)) continue;
            var game = state.FingerprintGame;
            if (game.CurrentOpponent.Choice != null) continue;
            string key = AutopsyDefenseKey(game, actor);
            if (seen.TryGetValue(key, out int priorDepth) && priorDepth <= node.Depth) continue;
            seen[key] = node.Depth;
            nodes++;
            var actions = state.Actions;
            var end = actions.FirstOrDefault(a => a.Type == PlayerTaskType.END_TURN);
            if (end != null)
            {
                FairBotState pass = null;
                try { pass = state.Apply(end); }
                catch (Exception error) when (error is not OutOfMemoryException && FairHistory.IsPrivate(error)) { }
                var reply = pass?.Facts;
                if (reply?.Own.PlayState == PlayState.PLAYING && reply.CurrentPlayerId == 3 - actor &&
                    reply.Turn == turn + 1 && !AutopsyUnknownOwnCards(reply) &&
                    BoardOnlyLethalSearch(pass.FingerprintGame, 3 - actor, seed, null, allowOppHeroPower, boardCap)
                        .Outcome == LethalOutcome.None)
                {
                    var line = new List<BotAction> { end };
                    for (var step = node; step.Action != null; step = step.Parent) line.Add(step.Action);
                    line.Reverse();
                    return (root, line.ToArray(), nodes);
                }
            }
            if (node.Depth >= 12) continue;
            foreach (var action in actions.Where(a => a.Type != PlayerTaskType.END_TURN)
                .OrderBy(a => AutopsyDefenseOrder(game, a))
                .ThenByDescending(a => game.IdEntityDic.TryGetValue(a.Target, out var target) && target is Minion m
                    && m.Controller.PlayerId != actor ? m.AttackDamage : 0))
            {
                FairBotState child;
                try { child = state.Apply(action); }
                catch (Exception error) when (error is not OutOfMemoryException && FairHistory.IsPrivate(error)) { continue; }
                if (!child.CanExpand || AutopsyUnknownOwnCards(child.Facts)) continue;
                int depth = node.Depth + 1;
                frontier.Enqueue(new(child, node, action, depth),
                    (AutopsyDefenseThreat(Seat(child.FingerprintGame, actor)), depth, order++));
            }
        }
        return (root, [], nodes);
    }

    public static int AutoStoneAutopsyVerify(string[] args)
    {
        var checks = new Dictionary<string, bool>();
        var errors = new Dictionary<string, string>();
        int matches = 0, recordedTurns = 0;
        try
        {
            var options = V7Options(args);
            const int seed = 6975000;
            var run = new AutoRun(options, seeds: 1);
            var (primary, opponent) = V7DeckPair(run.Decks, seed);

            AutoMatchTrace Trace(int gameSeed, int seat) => seat == 1
                ? new(gameSeed, primary, opponent, run.Brain, false, false)
                : new(gameSeed, opponent, primary, run.Brain, false, false);

            Game Fixture()
            {
                var game = CreateGame(primary, opponent, 1, seed, run.Meta);
                for (int step = 0; game.Step == Step.BEGIN_MULLIGAN; step++)
                    Apply(game, FastMove(game, Legal(game, step)));
                foreach (var player in new[] { game.Player1, game.Player2 })
                {
                    foreach (var card in player.HandZone.ToArray()) player.SetasideZone.Add(player.HandZone.Remove(card));
                    player.HeroPowerDisabled = true;
                }
                return game;
            }

            Minion MinionOn(Controller player, string id, bool exhausted = false)
            {
                var card = (Minion)Entity.FromCard(player, Cards.FromId(id), zone: player.BoardZone);
                card.IsExhausted = exhausted;
                return card;
            }

            void Power(Controller player, string id)
            {
                player.Hero.HeroPower = (HeroPower)Entity.FromCard(player, Cards.FromId(id));
                player.HeroPowerDisabled = false;
            }

            AutoAutopsyTurn[] Script(Game game, params Func<Game, PlayerTask>[] script)
            {
                var trace = Trace(seed, 1);
                var tracker = new AutoAutopsyTracker(seed, 1, primary.Label, opponent.Label, trace, null, 4000, 2500);
                foreach (var select in script)
                {
                    var legal = Simulation.Legal(game);
                    trace.BeforeDecision(game);
                    var task = select(game);
                    trace.BeforeTask(game, legal, task, false);
                    tracker.ObserveDecision(game, legal, task);
                    Apply(game, task);
                    trace.AfterTask(game);
                    tracker.AfterTask(game);
                }
                return tracker.OnGameFinished(Winner(game), game.Turn).ToArray();
            }

            static PlayerTask End(Game game) => Simulation.Legal(game).Single(t => t.PlayerTaskType == PlayerTaskType.END_TURN);
            static PlayerTask Face(Game game) => Simulation.Legal(game).Single(t =>
                t.PlayerTaskType == PlayerTaskType.MINION_ATTACK && t.ActionTarget == game.CurrentOpponent.Hero);

            Verify("zero_perturbation", () =>
            {
                var search = AutoSearch(options, duel: true);
                var model = new SrbMockEvaluator();
                var settings = new MetaPlaySettings(null, 0, 0, "off", false, null, 0,
                    new Budget(256, 64, 8, 3, 1, 8, 2, dedupe: true, turnSearchSeconds: 10,
                        turnWallSeconds: 15, brain: run.Brain), null, null);
                for (int gameSeed = seed; gameSeed <= seed + 1; gameSeed++)
                for (int seat = 1; seat <= 2; seat++)
                {
                    var baseline = Play(false);
                    var logged = Play(true);
                    Require(baseline == logged, $"Duel counters changed at seed {gameSeed}, seat {seat}: {baseline} / {logged}.");
                    matches++;

                    (int, int, int, int, int, int, int) Play(bool log)
                    {
                        var trace = Trace(gameSeed, seat);
                        var policy = new AutoStoneSeatPolicy(model, gameSeed, seat, primary, 0, 0, search, trace, 0, 1);
                        var tracker = log ? new AutoAutopsyTracker(gameSeed, seat, primary.Label, opponent.Label,
                            trace, policy, 4000, 2500) : null;
                        var (winner, turns) = AutoPlayMatch(run, gameSeed, seat, primary, opponent, trace, policy,
                            null, settings, record: false, autopsy: tracker);
                        if (log)
                        {
                            var rows = tracker.OnGameFinished(winner, turns).ToArray();
                            Require(rows.Select(r => r.Side).Distinct().Count() == 2 &&
                                rows.All(r => r.Winner == winner && r.GameTurns == turns && r.ActionCount >= r.ChoiceCount),
                                "Missing turn sides or outcome metadata.");
                            recordedTurns += rows.Length;
                        }
                        return (winner, turns, policy.DecisionCount, policy.LethalHits, policy.PlanReuseHits,
                            policy.PlanReuseMisses, policy.LethalBoostHits);
                    }
                }
            });

            Verify("end_metrics", () =>
            {
                var game = Fixture();
                var actor = game.CurrentPlayer;
                actor.BaseMana = 5;
                Power(actor, "CS2_034");
                var minion = MinionOn(actor, "CS2_182");
                MinionOn(actor.Opponent, "CS2_231", exhausted: true);
                actor.Hero.AddWeapon((Weapon)Entity.FromCard(actor, Cards.FromId("CS2_106")));
                actor.Hero.IsExhausted = false;
                Entity.FromCard(actor, Cards.FromId("GAME_005"), zone: actor.HandZone);
                Entity.FromCard(actor, Cards.FromId("CS2_231"), zone: actor.HandZone);
                Entity.FromCard(actor, Cards.FromId("CS2_029"), zone: actor.HandZone);
                Entity.FromCard(actor, Cards.FromId("JAIL_877"), zone: actor.BoardZone);
                var row = Script(game, End).Single();
                Require(row.TelemetryErrorCount == 0 && row.UnspentMana == 5 && row.UnusedAttacks == 2 &&
                    row.UnusedMinionAttacks == 1 && row.UnusedMinionFaceAttacks == 1 &&
                    row.UnusedMinionAttackDmg == minion.AttackDamage && row.UnusedHeroAttack &&
                    row.UnusedHeroFaceAttack && row.UnusedHeroAttackDmg == 3 && row.UnusedHeroPower &&
                    row.HeroPowerCardId == "CS2_034" && row.HeroPowerCost == 2 &&
                    row.PlayableHandCardsAtEnd == 3 && row.PlayableHandCardsNoCoin == 2 &&
                    row.PlayableMinionsAtEnd == 1 && row.UnusedLocationsAtEnd == 1 &&
                    row.PlayableHandCardIds.SequenceEqual(new[] { "GAME_005", "CS2_231", "CS2_029" }),
                    JsonSerializer.Serialize(row, AutoJson));
            });

            Verify("missed_and_terminal_lethal", () =>
            {
                var game = Fixture();
                MinionOn(game.CurrentPlayer, "CS2_182");
                game.CurrentOpponent.Hero.Health = 4;
                game.CurrentOpponent.Hero.Armor = 0;
                var missed = Script(game.CloneExact(history: true), End).Single();
                Require(missed.TelemetryErrorCount == 0 && missed.MissedLethalAtTurnStart && missed.MissedLethalAtEndOfTurn &&
                    missed.LethalSolverLineAtStart.Length > 0 && missed.LethalSolverLineAtEnd.Length > 0,
                    JsonSerializer.Serialize(missed, AutoJson));
                var won = Script(game, Face).Single();
                Require(won.EndedByTerminal && won.ActorWon && !won.LethalSolverCheckedAtStart && !won.MissedLethal &&
                    won.UnspentMana == 0 && won.UnusedAttacks == 0 && !won.UnusedHeroPower && won.HeroPowerCardId == "" &&
                    won.PlayableHandCardsAtEnd == 0 && won.PlayableMinionsAtEnd == 0 && won.UnusedLocationsAtEnd == 0 &&
                    won.EndOwnBoard.Length == 0, JsonSerializer.Serialize(won, AutoJson));
            });

            Verify("board_lethal_and_defense", () =>
            {
                var game = Fixture();
                var own = game.CurrentPlayer;
                int actor = own.PlayerId;
                own.Hero.Health = 4;
                own.Hero.Armor = 0;
                own.BaseMana = 4;
                var enemy = MinionOn(own.Opponent, "CS2_182", exhausted: true);
                var startLedger = OwnDeckLedger.Observe(game, own, null);
                var fair = SrbFair(game.CloneExact(history: true), actor, seed, startLedger);
                var reply = fair.Apply(fair.Actions.Single(a => a.Type == PlayerTaskType.END_TURN)).FingerprintGame;
                Require(reply.CurrentPlayer.PlayerId == 3 - actor && reply.Turn == game.Turn + 1 &&
                    reply.CurrentPlayer.BaseMana > 0 && reply.CurrentPlayer.RemainingMana == reply.CurrentPlayer.BaseMana &&
                    !Seat(reply, 3 - actor).BoardZone.Single(m => m.Id == enemy.Id).IsExhausted,
                    "Fair END_TURN did not refresh the opponent.");
                Require(BoardOnlyLethalSearch(reply, 3 - actor, seed, null, true, 1000).Found, "Ready board lethal was missed.");
                Require(!FindPreventingBoardLethalPlan(game, actor, startLedger, seed, game.Turn, true).Found,
                    "Found defense with no defensive actions.");
                var taunt = Entity.FromCard(own, Cards.FromId("CS2_179"), zone: own.HandZone);
                var nextLedger = OwnDeckLedger.Observe(game, own, startLedger);
                Require(!startLedger.Observed(taunt.Id) && nextLedger.Observed(taunt.Id), "Ledger snapshots were not isolated.");
                Require(!FindPreventingBoardLethalPlan(game, actor, nextLedger, seed, game.Turn, true, boardCap: 1).Found,
                    "A capped reply search certified a defense.");
                var rows = Script(game, End, Face);
                var fatal = rows.First();
                Require(fatal.TelemetryErrorCount == 0 && fatal.DiedNextTurn && fatal.OppKnownBoardLethal &&
                    fatal.OppKnownBoardNoHpLethal && fatal.OppKnownBoardLethalLine.Length != 0 &&
                    fatal.EndOppKnownBoardRawDmg == 4 && !fatal.OppPlayedCardForKill &&
                    fatal.OppKillActions.SequenceEqual(rows[1].Actions) && fatal.AvoidableBoardLethalFatal &&
                    fatal.PreventingLine.Length == 2, JsonSerializer.Serialize(fatal, AutoJson));
            });

            Verify("hero_power_damage_threshold", () =>
            {
                var game = Fixture();
                var defender = game.CurrentPlayer;
                var attacker = defender.Opponent;
                defender.Hero.Health = 4;
                defender.Hero.Armor = 0;
                attacker.BaseMana = 2;
                attacker.Hero[GameTag.WINDFURY] = 1;
                Power(attacker, "AT_132_DRUID");

                var row = Script(game, End, End).First();
                Require(row.TelemetryErrorCount == 0 && !row.DiedNextTurn &&
                    row.EndOppKnownBoardRawDmg == row.EndOwnEffHp && row.EndOwnEffHp == 4 &&
                    row.OppKnownBoardLethal && !row.OppKnownBoardNoHpLethal, JsonSerializer.Serialize(row, AutoJson));
            });

            Verify("board_allowlist_and_random_replay", () =>
            {
                var game = Fixture();
                var attacker = game.CurrentPlayer;
                int seat = attacker.PlayerId;
                game.CurrentOpponent.Hero.Health = 1;
                game.CurrentOpponent.Hero.Armor = 0;
                attacker.BaseMana = 4;
                Entity.FromCard(attacker, Cards.FromId("CS2_029"), zone: attacker.HandZone);
                Require(BoardOnlyLethalSearch(game, seat, seed, null, true, 1000).Outcome == LethalOutcome.None,
                    "Hand-only Fireball was considered board lethal.");
                Require(BoardOnlyLethalSearch(game, seat, seed, null, true, 0).Outcome == LethalOutcome.Incomplete,
                    "A zero node budget reported a completed search.");
                Require(Enum.GetValues<PlayerTaskType>().Where(t => AutopsyBoardAllowed(t, true, true)).ToHashSet().SetEquals(
                    new[] { PlayerTaskType.MINION_ATTACK, PlayerTaskType.HERO_ATTACK, PlayerTaskType.ACTIVATE_LOCATION,
                        PlayerTaskType.HERO_POWER, PlayerTaskType.CHOOSE }) && !AutopsyBoardAllowed(PlayerTaskType.CHOOSE, true, false),
                    "The board allowlist accepted an unrelated task or root choice.");
                Power(attacker, "CS2_034");
                Require(BoardOnlyLethalSearch(game, seat, seed, null, true, 1000).Found &&
                    BoardOnlyLethalSearch(game, seat, seed, null, false, 1000).Outcome == LethalOutcome.None,
                    "Hero-power-only lethal was not split correctly.");

                Power(attacker, "CS2_101");
                MinionOn(attacker, "NEW1_019", exhausted: true);
                MinionOn(attacker.Opponent, "CS2_182", exhausted: true);
                bool refuted = false;
                for (int candidate = seed; candidate < seed + 32 && !refuted; candidate++)
                    refuted = BoardOnlyLethalSearch(game, seat, candidate, null, true, 1000).Outcome == LethalOutcome.Incomplete;
                Require(refuted, "Knife Juggler did not exercise the replay refutation path.");
                var untouched = game.CloneExact(history: true);
                _ = BoardOnlyLethalSearch(game, seat, seed, null, true, 1000);
                Require(game.CurrentOpponent.Hero.Health == 1 && attacker.BoardZone.Count == 1 &&
                    ResolveJuggler(game.CloneExact(history: true)) == ResolveJuggler(untouched),
                    "Board simulation touched its source.");

                static (int, int) ResolveJuggler(Game branch)
                {
                    Apply(branch, Simulation.Legal(branch).Single(t => t.PlayerTaskType == PlayerTaskType.HERO_POWER));
                    return (branch.CurrentOpponent.Hero.Health, branch.CurrentOpponent.BoardZone.Single().Health);
                }
            });

            Verify("known_secret_and_hand_kill", () =>
            {
                var game = Fixture();
                var defender = game.CurrentPlayer;
                defender.Hero.Health = 4;
                defender.Hero.Armor = 0;
                defender.BaseMana = 3;
                MinionOn(defender.Opponent, "CS2_182", exhausted: true);
                Entity.FromCard(defender, Cards.FromId("EX1_289"), zone: defender.HandZone);
                Apply(game, Simulation.Legal(game).Single(t => t.PlayerTaskType == PlayerTaskType.PLAY_CARD));
                Apply(game, End(game));
                Require(BoardOnlyLethalSearch(game, game.CurrentPlayer.PlayerId, seed, null, true, 1000)
                    .Outcome == LethalOutcome.None && defender.SecretZone.Count == 1,
                    "Board replay ignored or consumed the defending player's Ice Barrier.");

                game = Fixture();
                defender = game.CurrentPlayer;
                defender.Hero.Health = 4;
                defender.Hero.Armor = 0;
                defender.Opponent.BaseMana = 3;
                Entity.FromCard(defender.Opponent, Cards.FromId("CS2_029"), zone: defender.Opponent.HandZone);
                var row = Script(game, End, g => Simulation.Legal(g).Single(t => t.PlayerTaskType == PlayerTaskType.PLAY_CARD &&
                    t.Source.Card.Id == "CS2_029" && t.ActionTarget == g.CurrentOpponent.Hero)).First();
                Require(row.DiedNextTurn && row.OppPlayedCardForKill && row.OppKillActions.Length == 1 &&
                    !row.OppKnownBoardLethal && !row.AvoidableBoardLethalFatal, JsonSerializer.Serialize(row, AutoJson));
            });

            Verify("output_paths", () =>
            {
                string path = Path.Combine(Path.GetTempPath(), "autostone-autopsy-" + Guid.NewGuid() + ".jsonl");
                string alias = Path.Combine(Path.GetDirectoryName(path)!, ".", Path.GetFileName(path));
                try
                {
                    AutopsyCheckOutputPaths(path, alias);
                    throw new InvalidOperationException("Equivalent output paths were accepted.");
                }
                catch (ArgumentException) { }
                AutopsyCheckOutputPaths(path, path + ".turns");
            });
        }
        catch (Exception error) when (error is not OutOfMemoryException)
        {
            errors["setup"] = error.ToString();
        }
        bool passed = errors.Count == 0;
        Console.WriteLine(JsonSerializer.Serialize(new { passed, matches, recordedTurns, checks, errors }, AutoJson));
        return passed ? 0 : 1;

        void Verify(string name, Action check)
        {
            try { check(); checks[name] = true; }
            catch (Exception error) when (error is not OutOfMemoryException)
            {
                checks[name] = false;
                errors[name] = error.Message;
            }
        }

        static void Require(bool condition, string message)
        {
            if (!condition) throw new InvalidOperationException(message);
        }
    }
}
