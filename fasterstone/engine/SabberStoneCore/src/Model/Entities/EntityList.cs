using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;

namespace SabberStoneCore.Model.Entities
{
	/// <summary>
	/// A collection of <see cref="IPlayable"/>/<see cref="int"/> id pairs of a <see cref="Game"/> instance.
	/// Implements <see cref="IDictionary"/>.
	/// </summary>
	[DebuggerDisplay("Count = {_count}")]
	public class EntityList : IDictionary<int, IPlayable>
	{
		private IPlayable[] _list;
		private int _count;
		[NonSerialized] private Game _lazyGame;
		[NonSerialized] private ulong _cloneCandidatesLow, _cloneCandidatesHigh;
		[NonSerialized] private bool _cloneCandidatesReady;

		public IPlayable this[int id]
		{
			get
			{
				if (id >= _list.Length)
					throw new ArgumentOutOfRangeException();
				IPlayable value = At(id);
				if (value == null)
					throw new KeyNotFoundException();

				return value;
			}
			set
			{
				IPlayable[] list = _list;
				if (id >= list.Length)
				{
					list = Grow(id);
				}

				if (list[id] == null)
					_count++;
				else if (list[id] is Entity previous && !ReferenceEquals(previous, value) &&
					ReferenceEquals(previous.Game?.IdEntityDic, this))
					previous.InvalidateZoneDormancy();

				list[id] = value;
				UpdateCloneCandidate(id, value);
			}
		}

		internal EntityList(int length)
		{
			_list = length == 0 ? Array.Empty<IPlayable>() : new IPlayable[length];
			_cloneCandidatesReady = true;
		}

		internal void BorrowAll(EntityList source, Game game, int nextId)
		{
			int used = Math.Min(nextId, source._list.Length);
			for (int id = source._list.Length - 1; id >= used; id--)
				if (source._list[id] != null) { used = id + 1; break; }
			_list = new IPlayable[Math.Max(used + 4, source._count + 4)];
			Array.Copy(source._list, _list, used);
			_count = source._count;
			_lazyGame = game;
			_cloneCandidatesReady = source._cloneCandidatesReady;
			_cloneCandidatesLow = source._cloneCandidatesLow;
			_cloneCandidatesHigh = source._cloneCandidatesHigh;
		}

		private IPlayable[] Grow(int id)
		{
			int length = _list.Length;
			int capacity;
			if (_lazyGame != null)
				capacity = Math.Max(id + 5, length + Math.Max(16, length / 4));
			else
			{
				capacity = Math.Max(4, length * 2);
				while (id >= capacity) capacity <<= 1;
			}
			Array.Resize(ref _list, capacity);
			return _list;
		}

		internal void GetCloneCandidates(out ulong low, out ulong high)
		{
			if (!_cloneCandidatesReady)
			{
				_cloneCandidatesReady = true;
				for (int i = 0; i < Math.Min(128, _list.Length); i++) UpdateCloneCandidate(i, _list[i]);
			}
			low = _cloneCandidatesLow;
			high = _cloneCandidatesHigh;
		}

		internal void NoteZoneChanged(IPlayable entity)
		{
			int id = entity.Id;
			if ((uint)id < (uint)Math.Min(128, _list.Length) && ReferenceEquals(_list[id], entity))
				UpdateCloneCandidate(id, entity);
		}

		private void UpdateCloneCandidate(int id, IPlayable entity)
		{
			if ((uint)id >= 128 || !_cloneCandidatesReady) return;
			ref ulong candidates = ref (id < 64 ? ref _cloneCandidatesLow : ref _cloneCandidatesHigh);
			ulong bit = 1UL << (id & 63);
			if (entity == null || entity.Zone?.Type is Enums.Zone.DECK or Enums.Zone.HAND or Enums.Zone.GRAVEYARD or Enums.Zone.SETASIDE)
				candidates &= ~bit;
			else candidates |= bit;
		}

		public void Add(int key, IPlayable value)
		{
			IPlayable[] list = _list;
			if (list.Length <= key) list = Grow(key);

			if (list[key] != null)
				throw new ArgumentException();
			list[key] = value;
			_count++;
			UpdateCloneCandidate(key, value);
		}

        internal ReadOnlySpan<IPlayable> Entries { get { Materialize(); return _list; } }

        // Raw slot access (null = absent) for scans that would otherwise copy Values.
        internal int Capacity => _list.Length;
        internal IPlayable RawAt(int id) => _list[id];
        internal IPlayable LocalAt(int id)
        {
            var entity = (uint)id < (uint)_list.Length ? _list[id] : null;
            return _lazyGame == null || entity?.Game == _lazyGame ? entity : null;
        }

        internal IPlayable At(int id)
        {
            var entity = _list[id];
            return _lazyGame == null || entity == null || entity.Game == _lazyGame
                ? entity : _lazyGame.MaterializeLazyEntity(entity);
        }

        internal void Borrow(Game game, IPlayable entity)
        {
            _lazyGame = game;
            this[entity.Id] = entity;
        }

        internal void Materialize()
        {
            if (_lazyGame == null) return;
            for (int id = 0; id < _list.Length; id++) At(id);
            _lazyGame = null;
        }

		public ReadOnlySpan<IPlayable> GetSpan()
		{
			Materialize();
			return new ReadOnlySpan<IPlayable>(_list, 0, Count + 4);
		}

		#region IDictionary
		public bool ContainsKey(int key)
		{
			return _list.Length > key && _list[key] != null;
		}

		public bool Remove(int key)
		{
			if (_list[key] == null) return false;
			_list[key] = null;
			UpdateCloneCandidate(key, null);
			return true;
		}

		public bool TryGetValue(int key, out IPlayable value)
		{
			// Like the indexer: an id outside the list (a client-only display actor) is absent, not an error.
			if ((uint)key >= (uint)_list.Length) { value = null; return false; }
			value = At(key);
			return value != null;
		}

		[DebuggerBrowsable(DebuggerBrowsableState.Never)]
		public ICollection<int> Keys { get; }

		[DebuggerBrowsable(DebuggerBrowsableState.RootHidden)]
		public ICollection<IPlayable> Values
		{
			get
			{
				Materialize();
				var values = new IPlayable[_count];
				int i = 0;
				foreach (IPlayable item in _list)
				{
					if (item == null) continue;

					values[i++] = item;
				}
				return values;
			}
		}

		public IEnumerator<KeyValuePair<int, IPlayable>> GetEnumerator()
		{
			Materialize();
			var list = _list;
			for (int i = 0; i < list.Length; i++)
				if (list[i] != null)
					yield return new KeyValuePair<int, IPlayable>(i, list[i]);
		}

		IEnumerator IEnumerable.GetEnumerator()
		{
			return GetEnumerator();
		}

		public void Add(KeyValuePair<int, IPlayable> item)
		{
			Add(item.Key, item.Value);
		}

		public void Clear()
		{
			var list = _list;
			for (int i = 0; i < list.Length; i++)
				list[i] = null;
			_cloneCandidatesLow = _cloneCandidatesHigh = 0;
		}

		public bool Contains(KeyValuePair<int, IPlayable> item)
		{
			return _list[item.Key] != null;
		}

		public void CopyTo(KeyValuePair<int, IPlayable>[] array, int arrayIndex)
		{
			throw new NotImplementedException();
		}

		public bool Remove(KeyValuePair<int, IPlayable> item)
		{
			if (_list[item.Key] == null)
				return false;
			_list[item.Key] = null;
			UpdateCloneCandidate(item.Key, null);
			return true;
		}

		[DebuggerBrowsable(DebuggerBrowsableState.Never)]
		public int Count => _count;
		[DebuggerBrowsable(DebuggerBrowsableState.Never)]
		public bool IsReadOnly => false;
		#endregion
	}
}
