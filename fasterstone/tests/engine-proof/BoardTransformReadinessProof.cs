using System.Text.Json;
using HsSim;
using SabberStoneCore.Actions;
using SabberStoneCore.Enums;
using SabberStoneCore.Model;
using SabberStoneCore.Model.Entities;
using SabberStoneCore.Tasks.PlayerTasks;

internal static class BoardTransformReadinessProof
{
    internal static void Run()
    {
        var record = new GameRecord { Player = "mage", Opponent = "warrior", Seed = 31 };
        var fresh = Simulation.Create(record);
        Check(record.BoardTransformAgeVersion == 1, "new records stamp transform age policy");
        Verify(fresh, 0);
        Verify(Replay(record), 0);

        record.BoardTransformAgeVersion = null;
        Verify(Replay(record), 4);

        record.BoardTransformAgeVersion = 2;
        try
        {
            Replay(record);
            throw new InvalidOperationException("Unsupported board transform age version was accepted.");
        }
        catch (InvariantException error) when (error.Invariant == "replay.board-transform-age")
        {
            Console.WriteLine("PASS board transform readiness policy: fresh records, current and legacy replays, clone, snapshot and Rewind baseline");
        }

        Game Replay(GameRecord saved) =>
            Simulation.Create(JsonSerializer.Deserialize<GameRecord>(JsonSerializer.Serialize(saved)),
                replay: true, pools: fresh.OfflinePools);
    }

    private static void Verify(Game game, int expectedAge)
    {
        foreach (var player in new[] { game.Player2, game.Player1 })
            Check(Simulation.Process(game, ChooseTask.Mulligan(player, new List<int>())), "keep opening hand");
        var original = Core2026Proof.Summon(game.CurrentPlayer, "TLC_106");
        original[GameTag.NUM_TURNS_IN_PLAY] = 4;
        original.IsExhausted = false;
        int id = original.Id;

        var snapshot = game.SaveSnapshot();
        foreach (var state in new[] { game, game.CloneExact(), Game.LoadSnapshot(snapshot),
            Game.LoadRewindBaseline(snapshot, game.OfflinePools) })
        {
            var minion = (Minion)state.IdEntityDic[id];
            var sheep = (Minion)Generic.ChangeEntityBlock(minion.Controller, minion, Cards.FromId("CS2_tk1"), true);
            Check(sheep.Id == id && sheep.Card.Id == "CS2_tk1", "transform changes card on the same entity");
            Check(sheep[GameTag.NUM_TURNS_IN_PLAY] == expectedAge, $"transform age is {expectedAge}");
            Check(sheep.IsExhausted, "transformed Sheep is exhausted");
        }
    }

    private static void Check(bool condition, string message)
    {
        if (!condition)
            throw new InvalidOperationException(message);
    }
}
