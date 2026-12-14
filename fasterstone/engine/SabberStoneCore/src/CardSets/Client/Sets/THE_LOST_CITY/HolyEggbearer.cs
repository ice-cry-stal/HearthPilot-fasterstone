using SabberStoneCore.EffectSystem;
using SabberStoneCore.Enchants;
using SabberStoneCore.Model;
using SabberStoneCore.Model.Entities;
using SabberStoneCore.Tasks;
using SabberStoneCore.Tasks.SimpleTasks;

namespace SabberStoneCore.CardSets.Client.Sets
{
    internal static class HolyEggbearer
    {
        internal const int DbfId = 118496;
        private static readonly ISimpleTask DrawEgg = ComplexTask.DrawOneFromDeckByLocalState(card =>
        {
            if (card is not Minion minion) return false;
            minion.PeekStats(out int attack, out _, out _);
            return attack == 0;
        });
        internal static void Configure(Card card)
        {
            card.Implemented = true;
            card.ExcludeFromLegacyRandomPools = true;
            card.Power = new Power { PowerTask = EffectContext.Task(ctx => ctx.RunLegacy(DrawEgg)) };
        }
    }
}
