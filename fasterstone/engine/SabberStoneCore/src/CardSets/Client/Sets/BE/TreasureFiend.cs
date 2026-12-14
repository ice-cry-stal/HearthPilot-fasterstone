using SabberStoneCore.Actions;
using SabberStoneCore.EffectSystem;
using SabberStoneCore.Enchants;
using SabberStoneCore.Enums;
using SabberStoneCore.Model;
using SabberStoneCore.Model.Entities;
using SabberStoneCore.Tasks.SimpleTasks;
using SabberStoneCore.Triggers;

namespace SabberStoneCore.CardSets.Client.Sets
{
    internal static class TreasureFiend
    {
        private const string Binding = "BE_EVENT_103e";

        [StandardCard("BE_EVENT_103", 129818)]
        internal static void Configure(Card card)
        {
            card.Implemented = true;
            card.ExcludeFromLegacyRandomPools = true;
            card.Power = new Power { PowerTask = new CustomTask((game, controller, source, target, stack) =>
            {
                var context = new EffectContext(game, controller.Id, source.Id);
                var first = context.DrawEntity();
                var second = context.DrawEntity();
                if (first != null && first.Zone == controller.HandZone &&
                    second != null && second.Zone == controller.HandZone && first.Id != second.Id)
                {
                    Generic.AddEnchantmentBlock(game, Cards.FromId(Binding), (IPlayable)source, controller, first.Id, second.Id);
                }
            }) };
        }

        [StandardCard(Binding, 130664)]
        internal static void ConfigureBinding(Card card)
        {
            card.Implemented = true;
            card.ExcludeFromLegacyRandomPools = true;
            card.Power = new Power
            {
                Trigger = new Trigger(TriggerType.AFTER_PLAY_CARD)
                {
                    TriggerSource = TriggerSource.FRIENDLY,
                    SingleTask = new CustomTask((game, controller, source, played, stack) =>
                    {
                        int first = source[GameTag.TAG_SCRIPT_DATA_NUM_1];
                        int second = source[GameTag.TAG_SCRIPT_DATA_NUM_2];
                        if (played == null || (played.Id != first && played.Id != second)) return;

                        ((Enchantment)source).Remove();
                        int partner = played.Id == first ? second : first;
                        if (game.IdEntityDic.TryGetValue(partner, out var entity) &&
                            entity is IPlayable cardInHand && cardInHand.Zone == controller.HandZone)
                        {
                            Generic.DiscardBlock(controller, cardInHand);
                        }
                    })
                }
            };
        }
    }
}
