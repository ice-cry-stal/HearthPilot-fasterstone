using SabberStoneCore.Actions;
using SabberStoneCore.Conditions;
using SabberStoneCore.EffectSystem;
using SabberStoneCore.Enchants;
using SabberStoneCore.Model;
using SabberStoneCore.Tasks;
using SabberStoneCore.Tasks.SimpleTasks;

namespace SabberStoneCore.CardSets.Client.Sets
{
    internal static class ArcaneSeal
    {
        [StandardCard("BE_EVENT_106", 132663)]
        internal static void Configure(Card card)
        {
            card.Implemented = true;
            card.ExcludeFromLegacyRandomPools = true;
            card.PoweredUpWhen(SpawnOfCthun.Ready);
            card.Power = new Power
            {
                PowerTask = new DecisionSpellTask("client/BE_EVENT_106/v1",
                    new ManaCrystalEmptyTask(1),
                    new ConditionTask(EntityType.SOURCE, new SelfCondition(SpawnOfCthun.Ready)),
                    new FlagTask(false, EffectContext.Task(_ => TaskState.STOP)),
                    CthunRules.ExternalAbility("client/BE_EVENT_106/ability"))
            };
        }
    }
}
