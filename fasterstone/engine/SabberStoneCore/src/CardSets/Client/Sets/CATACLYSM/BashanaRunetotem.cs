using System;
using SabberStoneCore.Actions;
using SabberStoneCore.Enchants;
using SabberStoneCore.Enums;
using SabberStoneCore.Model;
using SabberStoneCore.Model.Entities;
using SabberStoneCore.Tasks;
using SabberStoneCore.Tasks.SimpleTasks;
namespace SabberStoneCore.CardSets.Client.Sets
{
    internal static class BashanaRunetotem
    {
        internal const int DbfId = 123493;
        internal static void Configure(Card card)
        {
            card.Implemented = true; card.ExcludeFromLegacyRandomPools = true;
            card.Power = new Power { PowerTask = new CustomTask((g, c, s, t, stack) => {
                int count = Math.Min(3, c.HandZone.FreeSpace);
                if (count == 0) return;
                var pool = OfflineCardPools.Candidates(g, c.BaseClass, CataclysmPools.NatureSpell(), DbfId);
                const int budget = 12;
                var ways = new int[count + 1, budget + 1];
                ways[0, 0] = 1;
                for (int slots = 1; slots <= count; slots++)
                    foreach (var spell in pool)
                        for (int cost = spell.Cost; cost <= budget; cost++)
                            ways[slots, cost] += ways[slots - 1, cost - spell.Cost];

                int remaining = budget;
                while (remaining >= 0 && ways[count, remaining] == 0) remaining--;
                if (remaining < 0) return;

                // Sample an ordered tuple uniformly without building every possible tuple.
                int rank = g.Random.Next(ways[count, remaining]);
                g.OnRandomHappened(true);
                for (int slots = count; slots > 0; slots--)
                {
                    foreach (var spell in pool)
                    {
                        if (spell.Cost > remaining) continue;
                        int next = remaining - spell.Cost;
                        int completions = ways[slots - 1, next];
                        if (rank >= completions)
                        {
                            rank -= completions;
                            continue;
                        }

                        remaining = next;
                        var treant = Entity.FromCard(c, Cards.FromId("MEND_046t"),
                            new EntityData { [GameTag.DISPLAYED_CREATOR] = s.Id });
                        // The client reads tag 2 as an entity ID when the Treant enters the hand.
                        var carved = PayloadRules.StoreCard(treant, 1, spell,
                            PayloadPolicy.Copy | PayloadPolicy.Silence | PayloadPolicy.ShowOwner);
                        treant[GameTag.TAG_SCRIPT_DATA_NUM_1] = carved.Id;
                        Generic.AddHandPhase(c, treant);
                        break;
                    }
                }
            }) };
        }
        internal static void ConfigureTreant(Card card)
        {
            card.Implemented = true; card.HistoryDisplay(GameTag.TAG_SCRIPT_DATA_NUM_1, PayloadRules.FirstReference);
            TaughtSpellRules.ConfigureBattlecry(card);
        }
    }
}
