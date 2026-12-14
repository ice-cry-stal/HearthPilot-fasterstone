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
using System.Collections;
using System.Collections.Generic;
using System.Linq;
using System.Runtime.CompilerServices;
using System.Text;
using SabberStoneCore.Enums;

namespace SabberStoneCore.Model.Entities
{
	/// <summary>
	/// Custom Dictionary class for containing <see cref="GameTag"/>/<see cref="int"/> pairs assigned to an <see cref="Entity"/> instance.
	/// Implements <see cref="IDictionary{TKey, TValue}"/>.
	/// This only contains modified/added tags during runtime, rather than card's original tags.
	/// </summary>
	internal class EntityData : IDictionary<GameTag, int>
	{
		private const int _initSize = 16;

		private int[] _buckets;
		// Copy-on-write: _buckets is shared with a clone (or loaded from a snapshot) unless it is
		// the very array this instance allocated. Writers copy it first; readers never touch this.
		[NonSerialized] private int[] _owned;
		[NonSerialized] private volatile int[] _sortedKeys;
		[NonSerialized] private int[] _sortedValues;
		[NonSerialized] internal object CachedFairTags;
		[NonSerialized] internal object CachedFairCard;
		[NonSerialized] internal Card CachedFairDefinition;
		[NonSerialized] internal Game RuleGame;
		// Each entry holds an 8-bit bucket index and a value in the range -1 through 254.
		[NonSerialized] private long _firstOverride, _secondOverride;

		internal void BindRuleTags(Game game)
		{
			RuleGame = game;
			if (game == null) return;
			if (TryGetValue(Actions.Generic.RetainedSupplier, out int retained)) game.NoteRuleTag(Actions.Generic.RetainedSupplier, retained);
			if (TryGetValue(Actions.CombatRules.IgnoreTauntAura, out int ignore)) game.NoteRuleTag(Actions.CombatRules.IgnoreTauntAura, ignore);
			if (TryGetValue(GameTag.IGNORE_TAUNT, out int display)) game.NoteRuleTag(GameTag.IGNORE_TAUNT, display);
			if (TryGetValue(Actions.SwapRules.PendingSummon, out int pending)) game.NoteRuleTag(Actions.SwapRules.PendingSummon, pending);
			if (TryGetValue(Actions.SwapRules.RefillActive, out int refill)) game.NoteRuleTag(Actions.SwapRules.RefillActive, refill);
		}

		[MethodImpl(MethodImplOptions.AggressiveInlining)]
		private void NoteRuleTag(GameTag key, int value)
		{
			if (key == Actions.Generic.RetainedSupplier || key == Actions.CombatRules.IgnoreTauntAura ||
				key == GameTag.IGNORE_TAUNT || key == Actions.SwapRules.PendingSummon || key == Actions.SwapRules.RefillActive)
				RuleGame?.NoteRuleTag(key, value);
		}
		private int _size = _initSize;
		private int _count;

		public EntityData()
		{
			var buckets = new int[_initSize << 1];
			for (int i = 0; i < buckets.Length; i += 2)
				buckets[i] = -1;
			_buckets = _owned = buckets;
		}

		/// <summary>
		/// Initialise with a given capacity.
		/// </summary>
		public EntityData(int capacity)
		{
			Initialise(capacity);
		}

		/// <summary>
		/// A copy constructor.
		/// </summary>
		/// <param name="entityData">Data to be copeid.</param>
		public EntityData(in EntityData entityData)
		{
			// Share the array until either side writes: the source stops owning it before the clone can see it.
			// Clone only while nothing writes the source (fork on the owner thread); the test keeps repeat clones read-only.
			if (entityData._owned != null) entityData._owned = null;
			_buckets = entityData._buckets;
			_firstOverride = entityData._firstOverride;
			_secondOverride = entityData._secondOverride;
			_size = entityData._size;
			_count = entityData._count;
			_sortedKeys = entityData._sortedKeys;
			_sortedValues = _sortedKeys != null ? entityData._sortedValues : null;
			CachedFairTags = entityData.CachedFairTags;
			CachedFairCard = entityData.CachedFairCard;
			CachedFairDefinition = entityData.CachedFairDefinition;
		}

		/// <summary>
		/// A copy constructor for non-<see cref="EntityData"/> dictionaries.
		/// </summary>
		/// <param name="dictionary"></param>
		public EntityData(in IDictionary<GameTag, int> dictionary)
		{
			Initialise(dictionary.Count);
			foreach (KeyValuePair<GameTag, int> kvp in dictionary)
			{
				Add(kvp);
			}
		}

		public void Clear()
		{
			if (_count == 0)
				return;

			int[] buckets = Writable();
			for (int i = 0; i < buckets.Length; ++i)
				buckets[i] = -1;
			_count = 0;
		}

		public int Count => _count;

		internal bool TryReadFrozenIdentity(out int[] buckets, out long first, out long second)
		{
			buckets = _buckets;
			first = _firstOverride;
			second = _secondOverride;
			return !ReferenceEquals(buckets, _owned);
		}

		internal int GetSortedTagPairs(out int[] keys, out int[] values)
		{
			keys = _sortedKeys;
			if (keys != null)
			{
				values = _sortedValues;
				if (values == null)
				{
					values = new int[keys.Length];
					for (int i = 0; i < keys.Length; i++) values[i] = this[(GameTag)keys[i]];
					_sortedValues = values;
				}
				return keys.Length;
			}
			keys = _count == 0 ? Array.Empty<int>() : new int[_count];
			values = _count == 0 ? Array.Empty<int>() : new int[_count];
			int count = CopyTagPairs(keys, values);
			if (count != keys.Length)
			{
				Array.Resize(ref keys, count);
				Array.Resize(ref values, count);
			}
			Array.Sort(keys, values);
			_sortedValues = values;
			_sortedKeys = keys;
			return count;
		}
		internal int CopyTagPairs(int[] keys, int[] values)
		{
			int count = 0;
			var buckets = _buckets;
			for (int i = 0; i < buckets.Length; i += 2)
			{
				if (buckets[i] <= 0) continue;
				keys[count] = buckets[i];
				values[count++] = ReadValue(i + 1);
			}
			return count;
		}
		public bool IsReadOnly => false;

		public int this[GameTag key]
		{
			get
			{
				if (Search((int)key, out int i))
					return ReadValue(i + 1);
				throw new KeyNotFoundException();
			}
			[MethodImpl(MethodImplOptions.AggressiveInlining)]
			set
			{
				InsertOrOverwrite(key, value);
				NoteRuleTag(key, value);
			}
		}

		public void Add(GameTag key, int value)
		{
			if (_count == _size)
				Resize();
			Insert(key, value);
			NoteRuleTag(key, value);
		}

		public void Add(KeyValuePair<GameTag, int> item)
		{
			Add(item.Key, item.Value);
		}

		public bool ContainsKey(GameTag key)
		{
			return SearchIndex(key) >= 0;
		}

		public bool Contains(GameTag key, int value)
		{
			int index = SearchIndex(key);
			return index >= 0 && ReadValue(index + 1) == value;
		}

		public bool TryGetValue(GameTag key, out int value)
		{
			if (Search((int)key, out int i))
			{
				value = ReadValue(i + 1);
				return true;
			}

			value = 0;
			return false;
		}

		public bool Remove(GameTag key)
		{
			int index = SearchIndex(key);
			if (index < 0)
				return false;
			Writable()[index] = 0;
			--_count;
			return true;
		}

		[MethodImpl(MethodImplOptions.AggressiveInlining)]
		private void Initialise(int capacity)
		{
			int pow = 8;
			while (pow < capacity)
				pow *= 2;

			int[] buckets = new int[pow << 1];
			for (int i = 0; i < buckets.Length; i +=2)
				buckets[i] = -1;
			_buckets = _owned = buckets;

			_size = pow;
		}

		/// <summary>The bucket array, privately owned so it can be written.</summary>
		[MethodImpl(MethodImplOptions.AggressiveInlining)]
		private int[] Writable(bool sameKeys = false)
		{
			RuleGame?.NoteMutation();
			if (!sameKeys) _sortedKeys = null;
			_sortedValues = null;
			CachedFairTags = null;
			CachedFairCard = null;
			CachedFairDefinition = null;
			int[] buckets = _buckets;
			return ReferenceEquals(buckets, _owned) ? buckets : Own();
		}

		private int[] Own()
		{
			int[] buckets = new int[_buckets.Length];
			Array.Copy(_buckets, buckets, buckets.Length);
			ApplyOverrides((ulong)_firstOverride);
			ApplyOverrides((ulong)_secondOverride);
			_firstOverride = _secondOverride = 0;
			_buckets = _owned = buckets;
			return buckets;

			void ApplyOverrides(ulong entries)
			{
				for (; entries != 0; entries >>= 16)
				{
					ushort entry = (ushort)entries;
					if (entry != 0) buckets[(entry >> 8) * 2 + 1] = (byte)entry - 1;
				}
			}
		}

		internal void MaterializeOverrides()
		{
			if (_firstOverride != 0) Own();
		}

		[MethodImpl(MethodImplOptions.AggressiveInlining)]
		private int ReadValue(int index) => ReadValue(_buckets, index, _firstOverride, _secondOverride);

		[MethodImpl(MethodImplOptions.AggressiveInlining)]
		internal static int ReadValue(int[] buckets, int index, long first, long second)
		{
			if (first != 0 && index < 512)
			{
				int key = index >> 1;
				int found = FindEntry((ulong)first, key);
				if (found == -2 && second != 0) found = FindEntry((ulong)second, key);
				if (found != -2) return found;
			}
			return buckets[index];
		}

		private static int FindEntry(ulong entries, int key)
		{
			for (; entries != 0; entries >>= 16)
			{
				ushort entry = (ushort)entries;
				if (entry != 0 && entry >> 8 == key) return (byte)entry - 1;
			}
			return -2;
		}

		private bool TryWriteOverride(int index, int value)
		{
			if (index >= 512 || value < -1 || value > 254 || index == 1 && value == -1 ||
				ReferenceEquals(_buckets, _owned) || RuleGame?.EmitPowerHistory != false ||
				RuleGame.HistoryFacts?.IsProjected != true) return false;
			int key = index >> 1;
			ulong entry = (uint)((key << 8) | (value + 1));
			if (!SetEntry(ref _firstOverride, key, entry) && !SetEntry(ref _secondOverride, key, entry))
				return false;
			RuleGame.NoteMutation();
			_sortedValues = null;
			CachedFairTags = null;
			CachedFairCard = null;
			CachedFairDefinition = null;
			return true;

			static bool SetEntry(ref long entries, int key, ulong value)
			{
				for (int shift = 0; shift < 64; shift += 16)
				{
					ushort entry = (ushort)((ulong)entries >> shift);
					if (entry != 0 && entry >> 8 != key) continue;
					entries = (long)(((ulong)entries & ~(0xFFFFUL << shift)) | (value << shift));
					return true;
				}
				return false;
			}
		}

		// TODO: check duplicate
		private void Insert(GameTag t, int value)
		{
			int k = (int)t;
			int h = (k & (_size - 1)) << 1;
			int[] buckets = Writable();
			for (int i = h; i < buckets.Length; i += 2)
			{
				if (buckets[i] > 0)
				{
					if (buckets[i] == k)
						throw new Exceptions.EntityException($"Tag {t} has already been added.");
					continue;
				}
				buckets[i] = k;
				buckets[i + 1] = value;
				++_count;
				return;
			}

			for (int i = 0; i < h; i += 2)
			{
				if (buckets[i] > 0)
				{
					if (buckets[i] == k)
						throw new Exceptions.EntityException($"Tag {t} has already been added.");
					continue;
				}
				buckets[i] = k;
				buckets[i + 1] = value;
				++_count;
				return;
			}

			throw new ArgumentOutOfRangeException();
		}

		[MethodImpl(MethodImplOptions.AggressiveInlining)]
		private void InsertOrOverwrite(GameTag t, int value)
		{
			if (Search((int)t, out int i))
			{
				//_buckets[i] = (int)t;
				if (ReadValue(i + 1) != value && !TryWriteOverride(i + 1, value))
					Writable(sameKeys: true)[i + 1] = value;
				return;
			}

			if (i >= 0)
			{
				_count++;
				int[] buckets = Writable();
				buckets[i] = (int)t;
				buckets[i + 1] = value;
				return;
			}

			Resize();
			Insert(t, value);
		}

		[MethodImpl(MethodImplOptions.AggressiveInlining)]
		private int SearchIndex(GameTag t)
		{
			int k = (int)t;
			int h = (k & (_size - 1)) << 1;
			int[] buckets = _buckets;
			//ReadOnlySpan<int> buckets = _buckets;
			for (int i = h; i < buckets.Length; i += 2)
			{
				if (buckets[i] == k)
					return i;
				if (buckets[i] < 0)
					return -1;
			}
			for (int i = 0; i < h; i += 2)
			{
				if (buckets[i] < 0)
					return -1;
				if (buckets[i] == k)
					return i;
			}

			return -1;
		}

		[MethodImpl(MethodImplOptions.AggressiveInlining)]
		private bool Search(int k, out int index)
		{
			int h = (k & (_size - 1)) << 1;
			int[] buckets = _buckets;

			if (buckets[h] == k)
			{
				index = h;
				return true;
			}

			if (buckets[h] < 0)
			{
				index = h;
				return false;
			}
			int i = h + 2;
			if (i < buckets.Length)
			{
				if (buckets[i] < 0)
				{
					index = i;
					return false;
				}
				if (buckets[i] == k)
				{
					index = i;
					return true;
				}

				for (i += 2; i < buckets.Length; i += 2)
				{
					if (buckets[i] < 0)
					{
						index = i;
						return false;
					}

					if (buckets[i] == k)
					{
						index = i;
						return true;
					}
				}
			}

			if (buckets[0] < 0)
			{
				index = 0;
				return false;
			}
			if (buckets[0] == k)
			{
				index = 0;
				return true;
			}

			for (i = 2; i < h; i += 2)
			{
				if (buckets[i] < 0)
				{
					index = i;
					return false;
				}

				if (buckets[i] == k)
				{
					index = i;
					return true;
				}
			}
			index = -1;
			return false;
		}

		private void Resize()
		{
			_sortedKeys = _sortedValues = null;
			CachedFairTags = null;
			CachedFairCard = null;
			CachedFairDefinition = null;
			int newSize = _size << 1;
			_size = newSize;
			int[] newbuckets = new int[newSize << 1];
			for (int i = 0; i < newbuckets.Length; i += 2)
				newbuckets[i] = -1;

			int[] buckets = _buckets;
			//ReadOnlySpan<int> buckets = _buckets;
			for (int i = 0; i < buckets.Length; i += 2)
			{
				bool flag = false;
				int newHash = (buckets[i] & (newSize - 1)) << 1;

				for (int j = newHash; j < newbuckets.Length; j += 2)
				{
					if (newbuckets[j] > 0) continue;
					newbuckets[j] = buckets[i];
					newbuckets[j + 1] = ReadValue(i + 1);
					flag = true;
					break;
				}

				if (flag)
					continue;

				for (int j = 0; j < newHash; j += 2)
				{
					if (newbuckets[j] > 0) continue;
					newbuckets[j] = buckets[i];
					newbuckets[j + 1] = ReadValue(i + 1);
					flag = true;
					break;
				}

				if (!flag)
					throw new ArgumentOutOfRangeException();
			}

			_firstOverride = _secondOverride = 0;
			_buckets = _owned = newbuckets;
		}

		#region IDictionary
		public ICollection<GameTag> Keys
		{
			get
			{
				var tags = new GameTag[_count];
				int[] buckets = _buckets;
				for (int i = 0, j = 0; i < buckets.Length; i += 2)
				{
					if (buckets[i] <= 0) continue;
					tags[j] = (GameTag)buckets[i];
					++j;
				}

				return tags;
			}
		}

		public ICollection<int> Values
		{
			get
			{
				var values = new int[_count];
				int[] buckets = _buckets;
				for (int i = 0, j = 0; i < buckets.Length; i += 2)
				{
					if (buckets[i] <= 0) continue;
					values[j] = ReadValue(i + 1);
					++j;
				}

				return values;
			}
		}

		public Iteration.EntityDataEnumerator GetEnumerator()
		{
			return new Iteration.EntityDataEnumerator(_buckets, _firstOverride, _secondOverride);
		}

		IEnumerator<KeyValuePair<GameTag, int>> IEnumerable<KeyValuePair<GameTag, int>>.GetEnumerator()
		{
			return GetEnumerator();
		}

		IEnumerator IEnumerable.GetEnumerator()
		{
			return GetEnumerator();
		}

		public bool Contains(KeyValuePair<GameTag, int> item)
		{
			int index = SearchIndex(item.Key);
			return index >= 0 && ReadValue(index + 1) == item.Value;
		}

		public void CopyTo(KeyValuePair<GameTag, int>[] array, int arrayIndex)
		{
			if (array == null)
				throw new ArgumentNullException();
			if (arrayIndex < 0 || arrayIndex > array.Length)
				throw new ArgumentOutOfRangeException();
			if (array.Length - arrayIndex < _count)
				throw new ArgumentException();
			int j = arrayIndex;
			int[] buckets = _buckets;
			for (int i = 0; i < buckets.Length; i += 2)
			{
				if (buckets[i] > 0)
				{
					array[j] = new KeyValuePair<GameTag, int>((GameTag)buckets[i], ReadValue(i + 1));
					j++;
				}
			}
		}

		public bool Remove(KeyValuePair<GameTag, int> item)
		{
			return Remove(item.Key);
		}
		#endregion

		/// <summary>Resets all tags from the container.</summary>
		public void Reset()
		{
			// Remove except entity_id, zone and controller
			int[] buckets = Writable();
			int k = 0;
			Span<int> buffer = stackalloc int[6];
			for (int i = 0; i < buckets.Length; i += 2)
			{
				GameTag key = (GameTag) buckets[i];
				if (key == GameTag.ENTITY_ID ||
				    key == GameTag.CONTROLLER ||
				    key == GameTag.ZONE)
				{
					buffer[k++] = (int)key;
					buffer[k++] = buckets[i + 1];
				}


				buckets[i] = -1;
			}

			_count = 0;

			for (int i = 0; i < k; i += 2)
				Insert((GameTag) buffer[i], buffer[i + 1]);
		}

		/// <summary>
		/// Replace all elements in this dictionary with
		/// the elements of another EntityData.
		/// </summary>
		/// <param name="other"></param>
		public void CopyFrom(in EntityData other)
		{
			RuleGame?.NoteMutation();
			if (other._owned != null) other._owned = null;
			_buckets = other._buckets;
			_firstOverride = other._firstOverride;
			_secondOverride = other._secondOverride;
			_owned = null;
			_size = other._size;
			_count = other._count;
			_sortedKeys = other._sortedKeys;
			_sortedValues = _sortedKeys != null ? other._sortedValues : null;
			CachedFairTags = other.CachedFairTags;
			CachedFairCard = other.CachedFairCard;
			CachedFairDefinition = other.CachedFairDefinition;
			if (RuleGame != null) BindRuleTags(RuleGame);
		}

		/// <summary>
		/// Returns a string uniquely identifying this object.
		/// </summary>
		/// <param name="ignore">The tags to ignore during hashing.</param>
		/// <returns>The hash string.</returns>
		public string Hash(params GameTag[] ignore)
		{
			var hash = new StringBuilder();
			hash.Append("[Tags:");
			foreach (KeyValuePair<GameTag, int> kvp in this.OrderBy(p => p.Key))
			{
				if (!ignore.Contains(kvp.Key))
				{
					hash.Append($"{{{kvp.Key},{kvp.Value}}}");
				}
			}
			hash.Append("]");
			return hash.ToString();
		}

		public override string ToString()
		{
			return Hash();
		}
	}
}


