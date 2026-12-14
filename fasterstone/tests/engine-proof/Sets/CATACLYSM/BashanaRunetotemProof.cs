using SabberStoneCore.Actions;
using SabberStoneCore.Enums;
using SabberStoneCore.Model;
using SabberStoneCore.Model.Entities;
using static Core2026Proof;
internal static class BashanaRunetotemProof
{
    internal static void Run() => Unpinned_BestCostBySlots();
    private static void Unpinned_BestCostBySlots() => StandardSetsProof.Case("MEND_046", (g, p, id) => {
        for (int slots = 3; slots >= 1; slots--)
        {
            PoolPilotProof.EmptyHand(p); StandardSetsProof.ClearBoard(g, p);
            for (int i = 0; i < 10 - slots; i++) Add(p, "CS2_120");
            Play(g, p, id);
            var treants = p.HandZone.Where(c => c.Card.Id == "MEND_046t").ToArray();
            var nature = OfflineCardPools.Candidates(g.OfflinePools, p.BaseClass,
                OfflinePoolFilter.Random(type: CardType.SPELL, spellSchool: 4), Cards.FromId(id).AssetId);
            var costs = nature.Select(c => c.Cost).Distinct().ToArray();
            var totals = slots == 1 ? costs : slots == 2
                ? (from a in costs from b in costs select a + b).ToArray()
                : (from a in costs from b in costs from c in costs select a + b + c).ToArray();
            int best = totals.Where(total => total <= 12).DefaultIfEmpty(-1).Max();
            Core2026Proof.Check(treants.Length == (best >= 0 ? slots : 0), "capacity-bound tuple or no-valid-tuple fizzle");
            if (best < 0) continue;
            Core2026Proof.Check(treants.SelectMany(t => PayloadRules.Entries(t, 1)).Sum(c => c.Card.Cost) == best
                && treants.All(t => t.Card.Cost == 1 && ((Minion)t).AttackDamage == 2 && ((Minion)t).Health == 2),
                "one Nature spell per 2/2 Treant, closest to twelve without exceeding it");
            var original = treants[0]; p.SetasideZone.Add(p.HandZone.Remove(p.HandZone.First(c => c.Card.Id != "MEND_046t")));
            var copy = Generic.Copy(p, p.Hero, original, Zone.HAND); g.AuraUpdate();
            Core2026Proof.Check(PayloadRules.Entries(copy, 1).Single().Id != PayloadRules.Entries(original, 1).Single().Id
                && copy[GameTag.TAG_SCRIPT_DATA_NUM_1] == PayloadRules.Entries(copy, 1).Single().Id
                && original[GameTag.TAG_SCRIPT_DATA_NUM_1] == PayloadRules.Entries(original, 1).Single().Id,
                "carved spell copy independent; each Treant references its own carved entity (tag 2 is an entity id)");
        }
        PoolPilotProof.EmptyHand(p);
        for (int i = 0; i < 10; i++) Add(p, "CS2_120");
        int entities = g.IdEntityDic.Count; var rng = g.Random.CaptureState();
        g.TaskQueue.Execute(Cards.FromId(id).Power.PowerTask, p, p.BoardZone.Single(m => m.Card.Id == id), null); g.ProcessTasks();
        Core2026Proof.Check(g.IdEntityDic.Count == entities && rng.Equals(g.Random.CaptureState()), "zero slots creates nothing and consumes no RNG");
        PoolPilotProof.EmptyHand(p);
        var token = Add(p, "MEND_046t"); PayloadRules.StoreCard(token, 1, Cards.FromId("CS2_005"));
        int armor = p.Hero.Armor; PlayEntity(g, p, token);
        Core2026Proof.Check(p.Hero.Armor == armor + 2, "carved token actually casts its stored Claw");
    });
}
