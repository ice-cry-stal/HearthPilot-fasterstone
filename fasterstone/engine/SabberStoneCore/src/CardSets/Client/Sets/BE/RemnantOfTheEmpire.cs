using SabberStoneCore.Actions;
using SabberStoneCore.Conditions;
using SabberStoneCore.EffectSystem;
using SabberStoneCore.Enchants;
using SabberStoneCore.Model;
using SabberStoneCore.Model.Entities;
using SabberStoneCore.Tasks;
using SabberStoneCore.Tasks.SimpleTasks;

namespace SabberStoneCore.CardSets.Client.Sets
{
    internal static class RemnantOfTheEmpire
    {
        private static bool Ready(IPlayable source) => source.Controller.Hero.Armor >= 3;

        [StandardCard("BE_EVENT_107", 132533)]
        internal static void Configure(Card card)
        {
            card.Implemented = true;
            card.ExcludeFromLegacyRandomPools = true;
            card.PoweredUpWhen(Ready);
            card.Power = new Power
            {
                PowerTask = new DecisionBattlecryTask("client/BE_EVENT_107/v1",
                    new ConditionTask(EntityType.SOURCE, new SelfCondition(Ready)),
                    new FlagTask(false, EffectContext.Task(_ => TaskState.STOP)),
                    new CustomTask((game, controller, source, target, stack) => controller.Hero.Armor -= 3),
                    CthunRules.ExternalAbility("client/BE_EVENT_107/ability"))
            };
        }
    }
}
