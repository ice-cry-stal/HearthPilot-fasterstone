using SabberStoneCore.Actions;
using SabberStoneCore.Enums;
using SabberStoneCore.Model;
using SabberStoneCore.Model.Entities;
using SabberStoneCore.Tasks.PlayerTasks;

internal static class LazyCloneProof
{
    private static void Check(bool condition, string message) => Core2026Proof.Check(condition, message);

    [GroupProof("lazy-clone")]
    internal static void Run()
    {
        var root = HistoryFactsProof.Fixture();
        var owner = root.CurrentPlayer;
        var dead = Entity.FromCard(owner, Cards.FromId("CS2_182"), zone: owner.GraveyardZone);
        var detached = Entity.FromCard(owner, Cards.FromId("CS2_231"));
        var expectedRoot = Eager(root);
        var a = Lazy(root);
        var b = Lazy(a);
        var c = Lazy(b);
        var d = Lazy(a);
        var expected = Eager(expectedRoot);

        CheckHiddenResidence(root);
        CheckHiddenResidence(c);
        Check(c.CurrentPlayer.DeckZone.SharesSlots(root.CurrentPlayer.DeckZone), "three forks share original deck storage");
        var deck = c.CurrentPlayer.DeckZone;
        int topId = root.CurrentPlayer.DeckZone.TopCard.Id;
        Check(c.IdEntityDic.ContainsKey(topId) && c.IdEntityDic.LocalAt(topId) == null, "ContainsKey keeps a lazy id dormant");
        Check(ReferenceEquals(c.IdEntityDic[topId], deck.TopCard), "id lookup installs the same entity as deck lookup");
        Check(c.IdEntityDic.LocalAt(root.CurrentPlayer.DeckZone[0].Id) == null, "top card lookup leaves other slots dormant");
        Check(ReferenceEquals(c.IdEntityDic[detached.Id].Game, c), "detached entities materialize in their branch");
        Check(c.IdEntityDic.LocalAt(dead.Id) == null, "graveyard lookup is still dormant");
        Check(ReferenceEquals(c.IdEntityDic[dead.Id], c.CurrentPlayer.GraveyardZone[0]), "graveyard registry and zone agree");
        CheckOwnHand();
        CheckPendingChoice();

        try
        {
            a.Process(EndTurnTask.Any(a.CurrentPlayer));
            throw new Exception("lazy parent accepted END_TURN");
        }
        catch (InvalidOperationException) { }

        Continue(expected);
        Continue(c);
        Same(expected, c, "shuffle, draw, tutor and resurrect");
        Pass(expected);
        Pass(c);
        Same(expected, c, "END_TURN");
        var restored = Game.LoadSnapshot(c.SaveSnapshot());
        Same(expected, restored, "snapshot round trip");
        Pass(expected);
        Pass(restored);
        Same(expected, restored, "snapshot continuation");
        Same(expectedRoot, d, "sibling");
        Same(expectedRoot, a, "parent");
        Same(expectedRoot, b, "intermediate");
        Same(expectedRoot, root, "root");
        Console.WriteLine("PASS lazy clone chain, sibling isolation, draw, shuffle, tutor, resurrection, END_TURN, snapshot");
    }

    private static Game Eager(Game game) => game.CloneExact(history: true, suppressPowerHistory: false);
    private static Game Lazy(Game game) => game.CloneExact(history: true, suppressPowerHistory: false, lazyDormant: true);

    private static void CheckPendingChoice()
    {
        var parent = HistoryFactsProof.Fixture();
        var owner = parent.CurrentPlayer;
        Check(Generic.CreateChoiceCards(owner, owner.Hero, null, ChoiceType.GENERAL, ChoiceAction.HAND,
            new[] { Cards.FromId("CS2_231") }, null), "open choice before forking");
        var expected = Eager(parent);
        var child = parent.CloneExact(history: false, suppressPowerHistory: true, lazyDormant: true);
        Check(child.CurrentPlayer.DeckZone.SharesSlots(owner.DeckZone), "pending simulation choice still borrows dormant slots");
        foreach (var game in new[] { expected, child })
            Check(game.Process(game.CurrentPlayer.Options().Single()), "answer forked choice");
        Same(expected, child, "forked choice");
        Check(owner.Choice != null, "answer leaves parent choice pending");
    }

    private static void CheckOwnHand()
    {
        var parent = HistoryFactsProof.Fixture();
        var owner = parent.CurrentPlayer;
        var heavy = Entity.FromCard(owner, Cards.FromId("CS2_182"), zone: owner.HandZone);
        heavy.Cost = 50;
        var child = Lazy(parent);
        int slot = child.CurrentPlayer.HandZone.Count - 1;
        Check(ReferenceEquals(child.CurrentPlayer.HandZone.ReadObservationSlot(slot), heavy), "read-only hand observation borrows the dormant card");
        Check(child.CurrentPlayer.Options().All(task => task.Source?.Id != heavy.Id), "unaffordable borrowed card stays out of options");
        Check(child.IdEntityDic.LocalAt(heavy.Id) == null, "options leave the unaffordable card dormant");
        var local = child.IdEntityDic[heavy.Id];
        local.Cost = 1;
        Check(ReferenceEquals(child.CurrentPlayer.HandZone[slot], local) && heavy.Cost == 50,
            "hand lookup installs a branch-local card before mutation");
    }

    private static void Continue(Game game)
    {
        var owner = game.CurrentPlayer;
        owner.DeckZone.Shuffle();
        owner.HandZone.Add(owner.DeckZone.Draw());
        owner.HandZone.Add(owner.DeckZone.Draw(owner.DeckZone[3]));
        var resurrected = owner.GraveyardZone[0];
        owner.GraveyardZone.Remove(resurrected);
        owner.BoardZone.Add((Minion)resurrected);
        Check(Generic.CreateChoiceCards(owner, owner.Hero, null, ChoiceType.GENERAL, ChoiceAction.HAND,
            new[] { Cards.FromId("CS2_231") }, null), "open discover");
        var display = game.IdEntityDic[owner.Choice.Choices[0]];
        display[DiscoverRealRules.BoundEntity] = owner.DeckZone.TopCard.Id;
        CheckHiddenResidence(game);
        Check(game.Process(owner.Options().First(task => task is ChooseTask)), "answer discover");
    }

    private static void CheckHiddenResidence(Game game)
    {
        var hidden = new HashSet<int>();
        foreach (var owner in new[] { game.Player1, game.Player2 })
        {
            HistoryFacts.CollectHiddenForFairView(game, owner, hidden);
            for (int id = 0; id < game.IdEntityDic.Capacity; id++)
                Check(hidden.Contains(id) == HistoryFacts.IsHiddenInFairView(game, owner, id), "fair visibility matches zone scan");
        }
    }

    private static void Pass(Game game) =>
        Check(game.Process(EndTurnTask.Any(game.CurrentPlayer)), "process END_TURN");

    private static void Same(Game expected, Game actual, string phase)
    {
        actual.MaterializeLazyState();
        Check(expected.Hash() == actual.Hash(), phase + " hash");
        Check(expected.HistoryFacts.CanonicalText() == actual.HistoryFacts.CanonicalText(), phase + " history");
        Check(expected.Random.CaptureState().Equals(actual.Random.CaptureState()), phase + " random state");
    }
}
