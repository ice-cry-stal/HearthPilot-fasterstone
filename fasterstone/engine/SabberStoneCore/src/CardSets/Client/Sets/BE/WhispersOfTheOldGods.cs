using SabberStoneCore.Actions;
using SabberStoneCore.Auras;
using SabberStoneCore.Conditions;
using SabberStoneCore.Enchants;
using SabberStoneCore.Enums;
using SabberStoneCore.Model;
using SabberStoneCore.Model.Entities;
using SabberStoneCore.Tasks;
using SabberStoneCore.Tasks.SimpleTasks;

namespace SabberStoneCore.CardSets.Client.Sets
{
    internal static class WhispersOfTheOldGods
    {
        internal const GameTag OldGod = (GameTag)4754;
        private const string LoyalServant = "BE_EVENT_108e";

        [StandardCard("BE_EVENT_108", 132536)]
        internal static void Configure(Card card)
        {
            card.Implemented = true;
            card.ExcludeFromLegacyRandomPools = true;
            card.Power = new Power
            {
                PowerTask = ComplexTask.Create(
                    new CustomTask((game, controller, source, target, stack) =>
                        Generic.AddEnchantmentBlock(game, Cards.FromId(LoyalServant), (IPlayable)source, controller)),
                    new DrawTask(2))
            };
        }

        [StandardCard(LoyalServant, 134972)]
        internal static void ConfigureLoyalServant(Card card)
        {
            card.Implemented = true;
            card.ExcludeFromLegacyRandomPools = true;
            card.Power = new Power
            {
                Aura = new Aura(AuraType.HAND, Effects.ReduceCost(2))
                {
                    Condition = new SelfCondition(p => p.Card[OldGod] != 0)
                }
            };
        }
    }
}
