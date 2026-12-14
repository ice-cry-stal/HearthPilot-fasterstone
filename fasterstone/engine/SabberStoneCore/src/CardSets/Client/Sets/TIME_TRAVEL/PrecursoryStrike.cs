using SabberStoneCore.EffectSystem;
using SabberStoneCore.Enchants;
using SabberStoneCore.Enums;
using SabberStoneCore.Model.Entities;
using SabberStoneCore.Model;
using SabberStoneCore.Tasks.SimpleTasks;
using SabberStoneCore.Tasks;
using System.Collections.Generic;

namespace SabberStoneCore.CardSets.Client.Sets
{
    internal static class PrecursoryStrike
    {
        internal const int DbfId = 120975;
        private static readonly ISimpleTask DrawMinion = ComplexTask.DrawOneFromDeckByLocalState(card => card is Minion);
        internal static void Configure(Card card)
        {
            card.Implemented = true;
            card.ExcludeFromLegacyRandomPools = true;
            card.PoweredUpWhen(HoldingExpensiveMinion);
            card.SetPlayRequirements(new Dictionary<PlayReq, int> { { PlayReq.REQ_TARGET_TO_PLAY, 0 } });
            card.Power = new Power { PowerTask = new CustomTask((g, c, s, t, stack) => {
                var ctx = new EffectContext(g, c.Id, s.Id, t?.Id, stack);
                if (t != null) ctx.Damage(t.Id, 3, spellDamage: true);
                if (HoldingExpensiveMinion((IPlayable)s))
                    ctx.RunLegacy(DrawMinion);
            }) };
        }

        private static bool HoldingExpensiveMinion(IPlayable source)
        {
            var hand = source.Controller.HandZone;
            for (int i = 0; i < hand.Count; i++)
            {
                var card = hand.ReadSlot(i);
                if (card.Id != source.Id && card.Card.Type == CardType.MINION && hand.ReadObservationSlot(i).Cost >= 5)
                    return true;
            }
            return false;
        }
    }
}
