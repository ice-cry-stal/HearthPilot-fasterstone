using System;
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
    internal static class FallenHorusath
    {
        private const int DbfId = 132665;
        private const string Prizes = "DMF_004t1e";
        private const string Consume = "DMF_004t5e";
        private static readonly OfflinePoolFilter Minions = OfflinePoolFilter.Random(type: CardType.MINION);
        private static readonly OfflinePoolFilter Spells = OfflinePoolFilter.Random(type: CardType.SPELL);

        [OfflinePool("BE_EVENT_105", DbfId)]
        internal static PoolRequirement[] Pools() => new[]
        {
            new PoolRequirement("wheel-minions", Minions, new[] { "MAGE" }, destination: PoolDestination.Summon),
            new PoolRequirement("wheel-spells", Spells, new[] { "MAGE" })
        };

        private static bool Ready(IPlayable source) => source.Game.HistoryFacts.Query.Plays().Any(play =>
            play.ControllerId == source.Controller.Id && play.DefinitionKnown &&
            play.Definition.ReadDefinition()[WhispersOfTheOldGods.OldGod] != 0);

        [StandardCard("BE_EVENT_105", DbfId)]
        internal static void Configure(Card card)
        {
            card.Implemented = true;
            card.ExcludeFromLegacyRandomPools = true;
            card.ConsumesHistory = true;
            card.PoweredUpWhen(Ready);
            card.Power = new Power
            {
                PowerTask = new CustomTask((game, controller, source, target, stack) =>
                {
                    if (!Ready((IPlayable)source) || GameOver(game)) return;

                    int roll = game.Random.Next(100);
                    game.OnRandomHappened(true);
                    switch (roll / 19)
                    {
                        case 0: CurseOfFlesh(game, controller, (IPlayable)source); break;
                        case 1: DevouringHunger(game, controller, (IPlayable)source); break;
                        case 2: HandOfFate(game, controller, (IPlayable)source); break;
                        case 3: MindflayerGoggles(game, controller, (IPlayable)source); break;
                        case 4: Mysterybox(game, controller, (IPlayable)source); break;
                        default: RodOfRoasting(game, controller, (IPlayable)source); break;
                    }
                })
            };
        }

        private static bool GameOver(Game game) => game.State == State.COMPLETE ||
            game.Player1.Hero.IsDead || game.Player2.Hero.IsDead;

        private static void CurseOfFlesh(Game game, Controller controller, IPlayable source)
        {
            FillBoard(game, controller, source);
            FillBoard(game, controller.Opponent, source);
            foreach (var minion in controller.BoardZone.Interactable)
                Effects.Rush.ApplyTo(minion);
        }

        private static void FillBoard(Game game, Controller controller, IPlayable source)
        {
            var context = new EffectContext(game, controller.Id, source.Id);
            var pool = OfflineCardPools.Candidates(game, controller.HeroClass, Minions, DbfId, PoolDestination.Summon);
            int slots = controller.BoardZone.FreeSpace;
            for (int i = 0; i < slots && pool.Count != 0 && !GameOver(game) && !controller.BoardZone.IsFull; i++)
                context.Summon(pool[game.Random.Next(pool.Count)].Id);
        }

        private static void DevouringHunger(Game game, Controller controller, IPlayable source)
        {
            var victims = controller.BoardZone.Interactable.Concat(controller.Opponent.BoardZone.Interactable)
                .Where(minion => minion.Id != source.Id).ToArray();
            int attack = 0;
            int health = 0;
            foreach (var minion in victims)
            {
                attack = DamageArithmetic.Add(attack, minion.AttackDamage);
                health = DamageArithmetic.Add(health, minion.Health);
                minion.Destroy();
            }
            if (victims.Length > 0 && source is Minion { IsDead: false } && source.Zone == controller.BoardZone)
                Generic.AddEnchantmentBlock(game, Cards.FromId(Consume), source, source, attack, health);
        }

        private static void HandOfFate(Game game, Controller controller, IPlayable source)
        {
            var pool = OfflineCardPools.Candidates(game, controller.HeroClass, Spells, DbfId);
            int slots = controller.HandZone.FreeSpace;
            for (int i = 0; i < slots && pool.Count != 0 && !GameOver(game) && !controller.HandZone.IsFull; i++)
            {
                var spell = Entity.FromCard(controller, pool[game.Random.Next(pool.Count)], creator: source);
                using (controller.HandZone.BeginCardStateMutation())
                {
                    if (Generic.AddHandPhase(controller, spell))
                        Generic.AddEnchantmentBlock(game, Cards.FromId(Prizes), source, spell);
                }
            }
        }

        private static void MindflayerGoggles(Game game, Controller controller, IPlayable source)
        {
            var transfer = new ControlTask(EntityType.TARGET);
            for (int i = 0; i < 3 && !GameOver(game) && !controller.BoardZone.IsFull; i++)
            {
                var targets = controller.Opponent.BoardZone.Interactable.ToArray();
                if (targets.Length == 0) break;
                transfer.Process(game, controller, source, targets[game.Random.Next(targets.Length)]);
            }
        }

        private static void Mysterybox(Game game, Controller controller, IPlayable source)
        {
            // Fix the count before casting. The spells from this spin must not increase it.
            int count = controller[GameTag.RETAIL_NUM_SPELLS_PLAYED_THIS_GAME] +
                game.HistoryFacts.Query.Casts().Count(cast =>
                cast.ControllerId == controller.Id && cast.CasterKind == HistoryCastKind.Player &&
                cast.Outcome == HistoryCastOutcome.Completed);
            var pool = OfflineCardPools.Candidates(game, controller.HeroClass, Spells, DbfId);
            for (int i = 0; i < count && pool.Count != 0 && !GameOver(game); i++)
                Cast(game, controller, source, pool[game.Random.Next(pool.Count)]);
        }

        private static void RodOfRoasting(Game game, Controller controller, IPlayable source)
        {
            var pyroblast = Cards.FromId("EX1_279");
            // A surviving hero can negate damage indefinitely in some simulated states.
            const int MaxCasts = 512;
            for (int i = 0; i < MaxCasts && !GameOver(game); i++)
                Cast(game, controller, source, pyroblast);
        }

        private static void Cast(Game game, Controller controller, IPlayable source, Card card)
        {
            var spell = (Spell)Entity.FromCard(controller, card, creator: source);
            var context = new EffectContext(game, controller.Id, source.Id);
            int chooseOne = spell.ChooseOne && spell.ChooseOnePlayables?.Length > 0
                ? game.Random.Next(spell.ChooseOnePlayables.Length) + 1 : 0;
            var profile = Generic.SpellTargetingProfile(spell, chooseOne);
            int? target = null;
            if (profile.Card.TargetingType != TargetingType.None)
            {
                var legal = profile.Card.GetValidPlayTargets(controller).Where(profile.IsValidPlayTarget).ToArray();
                if (legal.Length > 0) target = legal[game.Random.Next(legal.Length)].Id;
            }
            int automatic = controller[Generic.AutomaticDecisionTag];
            controller[Generic.AutomaticDecisionTag] = 1;
            try { context.CastSpell(spell.Id, HistoryCastKind.Effect, target, chooseOne); }
            finally { controller[Generic.AutomaticDecisionTag] = automatic; }
            game.DeathProcessingAndAuraUpdate();
        }

        [StandardCard(Prizes, 62082)]
        internal static void ConfigurePrizes(Card card)
        {
            card.Implemented = true;
            card.ExcludeFromLegacyRandomPools = true;
            card.Power = new Power { Enchant = new Enchant(Effects.SetCost(0)) { IsOneTurnEffect = true } };
        }

        [StandardCard(Consume, 63035)]
        internal static void ConfigureConsume(Card card)
        {
            card.Implemented = true;
            card.ExcludeFromLegacyRandomPools = true;
            card.Power = new Power { Enchant = new Enchant(Effects.Attack_N(0), Effects.Health_N(0)) { UseScriptTag = true } };
        }
    }
}
