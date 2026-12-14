using System.Linq;
using SabberStoneCore.Actions;
using SabberStoneCore.EffectSystem;
using SabberStoneCore.Enchants;
using SabberStoneCore.Enums;
using SabberStoneCore.Model;
using SabberStoneCore.Model.Entities;
using SabberStoneCore.Tasks.SimpleTasks;

namespace SabberStoneCore.CardSets.Client.Sets
{
    internal static class FerociousFelbat
    {
        internal const int DbfId = 114498;
        internal static void Configure(Card card)
        {
            card.Implemented = true;
            card.ConsumesHistory = true;
            card.ExcludeFromLegacyRandomPools = true;
            card.Power = new Power { DeathrattleTask = new CustomTask((g, c, s, t, stack) => {
                if (c.BoardZone.IsFull) return;
                var history = g.HistoryFacts.Query;
                var pool = history.Deaths().Where(death =>
                {
                    if (death.ControllerId != c.Id || !death.DefinitionKnown) return false;
                    var definition = death.Definition.ReadDefinition();
                    return definition.Deathrattle && definition.Cost >= 5 && !definition.IsSameCardAs(s.Card);
                }).ToArray();
                if (pool.Length == 0) return;
                var selected = pool.Length == 1 ? pool[0] : pool[g.Random.Next(pool.Length)];
                if (pool.Length > 1) g.OnRandomHappened(true);
                int position = EffectContext.DeathrattlePosition(c, s);
                var revived = (Minion)Entity.FromCard(c, selected.Definition.ReadDefinition(),
                    new EntityData { [GameTag.DISPLAYED_CREATOR] = s.Id });
                PayloadRules.MarkCopy(c, revived);
                if (g.IdEntityDic.TryGetValue(selected.EntityId, out var entity)
                    && entity is Minion body && body.Zone == c.GraveyardZone && selected.Definition.Matches(body.Card)
                    && !history.Deaths(new HistoryWindow(selected.Sequence + 1, long.MaxValue))
                        .Any(death => death.EntityId == selected.EntityId))
                    PayloadRules.CopyState(body, revived, resummon: true);
                Generic.SummonBlock(g, revived, position, s);
                new SummonCopyTask(EntityType.TARGET, side: SummonSide.NUMBER)
                    .Process(g, c, s, revived, new TaskStack { Number = position + 2 });
            }) };
        }
    }
}
