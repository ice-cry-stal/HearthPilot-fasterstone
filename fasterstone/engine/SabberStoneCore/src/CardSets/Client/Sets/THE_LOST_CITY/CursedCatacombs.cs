using System;
using System.Linq;
using System.Collections.Generic;
using SabberStoneCore.Actions;
using SabberStoneCore.Enchants;
using SabberStoneCore.Enums;
using SabberStoneCore.Kettle;
using SabberStoneCore.Model;
using SabberStoneCore.Model.Entities;
using SabberStoneCore.Tasks.SimpleTasks;

namespace SabberStoneCore.CardSets.Client.Sets
{
    internal static class CursedCatacombs
    {
        internal const int DbfId = 117892;
        [StandardCard("TLC_451", DbfId)]
        internal static void Configure(Card card)
        {
            card.Implemented = true; card.ExcludeFromLegacyRandomPools = true;
            card.Power = new Power { PowerTask = new DecisionSpellTask("client/TLC_451/v1",
                new DiscoverThenContinueTask((g,c,s,stack) => {
                    using var scope = g.Facts.ChoiceOffers();
                    var selected = SampleSlots(c);
                    if (selected.Length > 0)
                    {
                        var offers = new List<int>(selected.Length);
                        foreach (int slot in selected) offers.Add(CreateOffer(c, s, c.DeckZone[slot]).Id);
                        Generic.CreateChoice(c,s,ChoiceType.GENERAL,ChoiceAction.STACK,offers);
                        g.Facts.MarkDiscover(c.Choice);
                    }
                    return Array.Empty<Card>();
                }), new CustomTask((g,c,s,t,stack)=> {
                    var offer = stack.Playables?.LastOrDefault();
                    if (offer == null || !g.IdEntityDic.TryGetValue(offer[DiscoverRealRules.BoundEntity],out var real) || real.Zone != c.DeckZone) return;
                    using var entry = c.HandZone.DeferCardStateEntry();
                    if (g.EmitPowerHistory) g.PowerHistory.Add(new PowerHistoryMetaData { Type=MetaDataType.TARGET, Info=new List<int>{s.Id} });
                    Generic.Draw(c,real);
                    if (real.Zone == c.HandZone) TemporaryRules.Make(real);
                })) };
        }
        private static int[] SampleSlots(Controller controller)
        {
            var deck = controller.DeckZone;
            Span<int> identities = stackalloc int[deck.Count];
            Span<int> counts = stackalloc int[deck.Count];
            Span<int> slotGroups = stackalloc int[deck.Count];
            int groupCount = 0;
            for (int i = 0; i < deck.Count; i++)
            {
                var card = deck.ReadSlot(i).Card;
                if (card.Id == "TLC_451") { slotGroups[i] = -1; continue; }
                int group = identities.Slice(0, groupCount).IndexOf(card.Identity);
                if (group < 0)
                {
                    group = groupCount++;
                    identities[group] = card.Identity;
                    counts[group] = 0;
                }
                slotGroups[i] = group;
                counts[group]++;
            }
            if (groupCount == 0) return Array.Empty<int>();
            var random = controller.Game.Random;
            Span<int> available = stackalloc int[groupCount];
            for (int i = 0; i < groupCount; i++) available[i] = i;
            Span<int> selected = stackalloc int[Math.Min(groupCount, 3)];
            for (int i = 0; i < selected.Length; i++)
            {
                if (groupCount <= 3) { selected[i] = i; continue; }
                int remaining = groupCount - i;
                int index = random.Next(remaining);
                selected[i] = available[index];
                available.Slice(index + 1, remaining - index - 1).CopyTo(available.Slice(index));
            }
            // Draw all group indices first, then draw a member from each chosen group.
            var slots = new int[selected.Length];
            for (int i = 0; i < selected.Length; i++)
            {
                int group = selected[i];
                int member = counts[group] == 1 ? 0 : random.Next(counts[group]);
                for (int j = 0; j < slotGroups.Length; j++)
                    if (slotGroups[j] == group && member-- == 0)
                    {
                        slots[i] = j;
                        break;
                    }
            }
            return slots;
        }
        internal static IPlayable CreateOffer(Controller controller, IEntity source, IPlayable real)
        {
            var offer = Entity.FromCard(controller, real.Card, new EntityData {
                [Generic.PrivateDecisionOfferTag] = controller.PlayerId, [DiscoverRealRules.BoundEntity] = real.Id,
                [GameTag.CREATOR] = source.Id, [GameTag.DISPLAYED_CREATOR] = source.Id
            }, controller.SetasideZone);
            offer.Cost = real.Cost;
            if (offer is Minion shown && real is Minion original)
            { shown.AttackDamage = original.AttackDamage; shown.BaseHealth = original.BaseHealth; }
            foreach (var tag in new[] { GameTag.TAUNT, GameTag.CHARGE, GameTag.RUSH, GameTag.WINDFURY,
                GameTag.DIVINE_SHIELD, GameTag.POISONOUS, GameTag.LIFESTEAL, GameTag.STEALTH, GameTag.DEATHRATTLE,
                GameTag.SPELLPOWER, GameTag.CANT_BE_TARGETED_BY_SPELLS, GameTag.CANT_BE_TARGETED_BY_HERO_POWERS,
                GameTag.TAG_SCRIPT_DATA_NUM_1, GameTag.TAG_SCRIPT_DATA_NUM_2 })
                if (real[tag] != real.Card[tag]) offer[tag] = real[tag];
            return offer;
        }
    }
}
