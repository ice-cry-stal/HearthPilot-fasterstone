#region copyright
// SabberStone, Hearthstone Simulator in C# .NET Core
// Copyright (C) 2017-2019 SabberStone Team, darkfriend77 & rnilva
//
// SabberStone is free software: you can redistribute it and/or modify
// it under the terms of the GNU Affero General Public License as
// published by the Free Software Foundation, either version 3 of the
// License.
// SabberStone is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
// GNU Affero General Public License for more details.
#endregion
using System;
using System.Linq;
using SabberStoneCore.Enums;
using SabberStoneCore.Model.Entities;
using System.Collections.Generic;
using SabberStoneCore.Exceptions;


namespace SabberStoneCore.Model.Zones
{
	public class DeckZone : LimitedZone<IPlayable>
	{
		public const int StartingCards = 30;
		public const int DeckMaximumCapcity = 99;

        public override int FreeSpace => DeckMaximumCapcity - _count;

        // Historical snapshots can have a smaller MaxSize.
        protected override int StorageLimit => DeckMaximumCapcity;

        /// <summary>Capacity is checked before allocation; generated deck identities stay hidden.</summary>
        public IPlayable AddGenerated(Card card, IEntity creator, int position = -1, bool shuffle = false,
            bool reveal = false, Action<IPlayable> prepare = null)
        {
            if (IsFull) return null;
            using var presentation = Game.History ? Game.PowerHistory.GeneratedShuffleSource(creator) : null;
            var entity = Entity.FromCard(Controller, card, new EntityData {
                [GameTag.ZONE] = (int)Zone.DECK, [GameTag.DISPLAYED_CREATOR] = creator.Id });
            prepare?.Invoke(entity);
            if (shuffle) Actions.Generic.ShuffleIntoDeck(Controller, creator, entity, reveal);
            else Actions.Generic.InsertIntoDeck(Controller, entity, position, reveal);
            return entity;
        }

		public bool DrawWithRandom { get; set; }

		// TODO: Barnabus the Stomper
		public bool NoEvenCostCards { get; private set; } = true;
		public bool NoOddCostCards { get; private set; } = true;

		public DeckZone(Controller controller) : base(Zone.DECK, DeckMaximumCapcity)
		{
			Game = controller.Game;
			Controller = controller;
		}

		private DeckZone(Controller c, DeckZone zone) : base(c, zone)
		{
			NoEvenCostCards = zone.NoEvenCostCards;
			NoOddCostCards = zone.NoOddCostCards;
			DrawWithRandom = zone.DrawWithRandom;
		}

		public IPlayable Draw(IPlayable cardToDraw = null)
		{
			if (cardToDraw != null)
				return Remove(cardToDraw);

			if (DrawWithRandom)
				return Remove(Game.Random.Next(Count));

			return Remove(Count - 1);
		}

		public override IPlayable Remove(int index)
		{
			if (_sharedSlots && index >= 0 && index == _count - 1 && ReadSlot(index) is Entity original &&
				original.Game != Game && !Game.EmitPowerHistory)
			{
				// The drawn actor becomes local. The shared backing array still serves
				// the untouched prefix without changing the parent's deck.
				var drawn = ((IPlayable)original).Clone(Controller);
				DropSharedLastSlot();
				((Entity)drawn).SetZoneOnClone(this);
				Game.Facts.Residence(drawn, Type, false);
				drawn.Zone = null;
				return drawn;
			}
			return base.Remove(index);
		}

		public override bool IsFull => _count >= DeckMaximumCapcity;

		public override void Add(IPlayable entity, int zonePosition = -1)
		{
            if (entity[GameTag.PREPARED] != 0) ((Playable)entity).ResetCost();
			base.Add(entity, zonePosition);
			AdmitDeckCard(entity);
		}

		private void AdmitDeckCard(IPlayable entity)
		{
            Actions.LifecycleRules.AdmitRecruit(entity);

			entity.Power?.Trigger?.Activate(entity, TriggerActivation.DECK);

			CheckParity(entity.Cost);
		}

		// Sampling replaces a masked actor with the same id. Publish the exit and
		// entry separately, as Add/Remove do, to retain projected residence history.
		internal void ReplaceSampledCard(int position, IPlayable old, IPlayable replacement)
		{
			if (!ReferenceEquals(_entities[position], old))
				throw new ZoneException("The sampled deck slot no longer contains its masked card.");
			OwnSlots();
			Game.Facts.Residence(old, Type, false);
			if (ReferenceEquals(old.Zone, this))
			{
				old.Zone = null;
				old.ActivatedTrigger?.Remove();
			}
			if (replacement[GameTag.PREPARED] != 0) ((Playable)replacement).ResetCost();
			_entities[position] = replacement;
			replacement.Zone = this;
			Game.Facts.Residence(replacement, Type, true);
			if (Game.History) replacement[GameTag.ZONE] = (int)Type;
			AdmitDeckCard(replacement);
		}

		public override void ChangeEntity(IPlayable oldEntity, IPlayable newEntity)
		{
			OwnSlots();
			Span<IPlayable> span = new Span<IPlayable>(_entities, 0, _count);
			bool flag = false;
			for (int i = 0; i < span.Length; i++)
				if (span[i] == oldEntity)
				{
					span[i] = newEntity;
					flag = true;
					break;
				}
			if (!flag) throw new ZoneException($"ChangeEntity: Can't find {oldEntity} in {this}.");
			Game.Facts.ResidenceReplaced(oldEntity,newEntity,Type);
			newEntity.Zone = this;
		}

		public IPlayable TopCard => this[_count - 1];

		public void Fill(IReadOnlyCollection<string> excludeIds = null)
		{
			IReadOnlyList<Card> cards = Cards.RandomPool(Game, PoolDestination.Deck).ClassAndNeutral(Controller.HeroClass);
			int cardsToAdd = StartingCards - _count;

			Game.Log(LogLevel.INFO, BlockType.PLAY, "Deck", !Game.Logging ? "" :
				$"Deck[{Game.FormatType}] from {Controller.Name} filling up with {cardsToAdd} random cards.");

			Util.DeepCloneableRandom rnd = Game.Random;
			while (cardsToAdd > 0)
			{
				Card card = cards.Choose(rnd);

				// don't add cards that have to be excluded here.
				if (excludeIds != null && excludeIds.Contains(card.Id))
					continue;

				// don't add cards that have already reached max occurence in deck.
				if (this.Count(c => c.Card.IsSameCardAs(card)) >= card.MaxAllowedInDeck)
					continue;

				Controller.AddDeckCard(card);

				IPlayable entity = Entity.FromCard(Controller, card);
				Add(entity, 0);

				cardsToAdd--;
			}
		}

        /// <summary>Erase private order on an already projected simulation root; this is not a zone move.</summary>
        public void MaskOrderForFairView()
        {
            if(!Game.HistoryFacts.IsProjected) throw new InvalidOperationException("Deck masking requires a projected history root.");
            OwnSlots();
            Game.NoteMutation();
            Array.Sort(_entities,0,_count,Comparer<IPlayable>.Create((left,right)=>left.Id.CompareTo(right.Id)));
        }

        internal void SetSimulationOrder(IPlayable[] order)
        {
            if (order.Length != _count || order.Distinct().Count() != _count ||
                order.Any(card => !ReferenceEquals(card.Zone, this)))
                throw new InvalidOperationException("Simulation order must permute the existing deck.");
            OwnSlots();
            Game.NoteMutation();
            Array.Copy(order, _entities, _count);
        }

		public void Shuffle()
		{
			OwnSlots();
			Game.NoteMutation();
			int n = _count;

			Util.DeepCloneableRandom rnd = Game.Random;

			Game.Log(LogLevel.INFO, BlockType.PLAY, "Deck", !Game.Logging ? "" : $"{Controller.Name} shuffles its deck.");

			var entities = _entities;
			for (int i = 0; i < n; i++)
			{
				int r = rnd.Next(i, n);
				IPlayable temp = entities[i];
				entities[i] = entities[r];
				entities[r] = temp;
			}
		}

		/// <summary>Move a card to the next deterministic draw position, without shuffling.</summary>
        public void PutOnTop(IPlayable entity)
        {
            if (entity.Controller != Controller) throw new ZoneException("Can't add an opponent's entity to own Zones");
            if (entity.Zone != this && IsFull) throw new ZoneException("The deck is full.");
            entity.Zone?.Remove(entity);
            Add(entity);
        }

        public void AddAtRandomPosition(IPlayable entity)
		{
			Game.Facts.RequireShuffle();
			Add(entity, _count == 0 ? - 1 : Game.Random.Next(_count + 1));
			Game.Facts.Shuffled(entity);
		}

		public DeckZone Clone(Controller c)
		{
			return new DeckZone(c, this);
		}

		internal void SetEntity(int index, IPlayable newEntity)
		{
			OwnSlots();
			_entities[index] = newEntity;
			newEntity.Zone = this;
			CheckParity(newEntity.Cost);
		}

		private void CheckParity(int cost)
		{
			if (!NoEvenCostCards && !NoOddCostCards) return;

			if ((cost & 1) == 0)
				NoEvenCostCards = false;
			else if (NoOddCostCards)
				NoOddCostCards = false;
		}
	}
}
