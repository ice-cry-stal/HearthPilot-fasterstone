using System.Linq;
using SabberStoneCore.Actions;
using SabberStoneCore.Conditions;
using SabberStoneCore.EffectSystem;
using SabberStoneCore.Enchants;
using SabberStoneCore.Enums;
using SabberStoneCore.Model;
using SabberStoneCore.Model.Entities;
using SabberStoneCore.Tasks;
using SabberStoneCore.Tasks.SimpleTasks;

namespace SabberStoneCore.CardSets.Client.Sets
{
    internal static class TheFirstCorrupted
    {
        private const int DbfId = 132666;
        private const GameTag Corrupted = (GameTag)1551;
        private const GameTag LivePoweredUp = (GameTag)31164;

        private static bool Ready(IPlayable source)
        {
            if (source[LivePoweredUp] != 0) return true;
            var history = source.Game.HistoryFacts.Query;
            int cost = source.Zone == source.Controller.HandZone ? source.Cost : source[GameTag.TAG_LAST_KNOWN_COST_IN_HAND];
            return history.Plays(history.Residence(source.Id, Zone.HAND)).Any(play =>
                play.ControllerId == source.Controller.Id && play.EntityId != source.Id && play.PaidCost > cost);
        }

        [StandardCard("BE_EVENT_104", DbfId)]
        internal static void Configure(Card card)
        {
            card.Implemented = true;
            card.ExcludeFromLegacyRandomPools = true;
            card.ConsumesHistory = true;
            card.PoweredUpWhen(Ready);
            card.Power = new Power
            {
                PowerTask = new DecisionBattlecryTask("client/BE_EVENT_104/v1",
                    new ConditionTask(EntityType.SOURCE, new SelfCondition(Ready)),
                    new FlagTask(false, EffectContext.Task(_ => TaskState.STOP)),
                    new DiscoverThenContinueTask((game, controller, source, stack) =>
                        OfflineCardPools.SamplePastDependencies(game, DbfId, Corrupted,
                            excludedCardIds: new[] { "DMF_117t2" })),
                    new CustomTask((game, controller, source, target, stack) =>
                    {
                        var chosen = stack.Playables.FirstOrDefault();
                        if (chosen != null) Generic.AddHandPhase(controller, controller.SetasideZone.Remove(chosen));
                    }))
            };
        }
    }
}
