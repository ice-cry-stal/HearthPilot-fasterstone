"""CUDA graph cache and eager input packing for AutoStone sampling."""

from collections import Counter, defaultdict
from copy import copy
from functools import partial
from math import frexp, ldexp, prod
from threading import Lock
from time import perf_counter
from weakref import WeakKeyDictionary

import numpy as np
import torch

from train_autostone import EVENT_FIELDS, AutoStoneNet, mask_eot_dead_features_row, state_fields, strip_global_dead_tags_row

try:
    from autostone_native_validate import try_pack
except ImportError:
    def try_pack(*args):
        return NotImplemented


_MIB = 1024 * 1024
_BATCH_BUCKETS = (4, 16, 32, 64, 128)
_WIDTH_BUCKETS = (32, 64)
_FULL_POLICY_BUCKETS = (1, 4, 16)
_FULL_VALUE_BUCKETS = (4, 16, 32, 64)
_HISTORY_BUCKETS = (32, 96, 256)
_MAX_GRAPH_EVENTS = 8192
_MAX_GRAPHS = 24
_MAX_GRAPH_BYTES = 512 * _MIB  # Per model: private pool and persistent CUDA buffers.
_MAX_PROCESS_RESERVED = 3072 * _MIB
_CAPTURE_HEADROOM = 128 * _MIB
_PRESSURE_CHECK_SECONDS = 1
_MAX_GRAPH_STATES = 4096
_MAX_EMBEDDING_ELEMENTS = 8 * 1024 * 1024
_CACHE = WeakKeyDictionary()
_STABLE_CACHE = WeakKeyDictionary()
_CUDA_LOCK = Lock()


def pack_eager_batch(rows, histories, device, config):
    """Pack an exact-shape eager batch, with histories already sliced by the caller."""
    groups = ((rows, state_fields(config, False)), (histories, EVENT_FIELDS))
    layout = {}
    size = 0

    def add_field(key, shape, dtype):
        nonlocal size
        dtype = np.dtype(dtype)
        offset = size + (-size % dtype.itemsize)
        size = offset + prod(shape) * dtype.itemsize
        layout[key] = (shape, dtype, offset, size)

    for source, fields in groups:
        for key, (dtype, tail) in fields.items():
            width = max((len(row.get(key, ())) for row in source), default=0)
            add_field(key, (len(source), width, *tail), np.int64 if dtype == np.int32 else np.float32)
    dense = np.stack([row["dense"] for row in rows])
    add_field("dense", dense.shape, dense.dtype)
    masks = {"tok_ids": "tok_mask", "act_info": "act_mask", "ev_src": "ev_mask"}
    for key, mask in masks.items():
        add_field(mask, layout[key][0][:2], np.bool_)
    add_field("ev_lengths", (len(histories),), np.int64 if histories else np.float32)

    storage = np.zeros(size, dtype=np.uint8)
    views = {key: np.ndarray(shape, dtype, buffer=storage, offset=offset)
             for key, (shape, dtype, offset, _) in layout.items()}
    views["dense"][...] = dense
    views["ev_lengths"][:] = [len(row["ev_src"]) for row in histories]
    for source, fields in groups:
        for key, (dtype, _) in fields.items():
            target = views[key]
            mask = views[masks[key]] if key in masks else None
            for i, row in enumerate(source):
                values = row.get(key)
                if values is not None and (length := len(values)):
                    if dtype == np.int32:
                        values = np.asarray(values)
                        if not np.can_cast(values.dtype, np.int32):
                            # Match pad_fields' int32 conversion before widening to long.
                            values = values.astype(np.int32)
                    target[i, :length] = values
                    if mask is not None:
                        mask[i, :length] = True

    # A blocking copy keeps the CPU storage lifetime local to this call.
    packed = torch.from_numpy(storage).to(device)
    return {key: packed[offset:end].view(torch.from_numpy(views[key]).dtype).view(shape)
            for key, (shape, _, offset, end) in layout.items()}


def _validate(rows, cfg, vocab_size, policy, slot_count=256):
    metadata_limits = (cfg.ev_type_vocab, 2, 7, 16, 64)
    for row in rows:
        cards = [row[key] for key in ("deck", "played", "tok_ids", "ev_src", "ev_tgt")]
        if cfg.max_comp:
            cards.append(row["tok_comp_ids"])
            roles = row["tok_comp_roles"]
            if roles.max(initial=0) >= 8 or roles.min(initial=0) < 0:
                raise ValueError("Invalid token component role")
        if policy:
            cards.append(row["act_ids"])
            info = row["act_info"]
            kind = info[:, 0]
            if kind.min(initial=0) < 0 or kind.max(initial=0) >= 12 or (
                info[:, 1:3].max(initial=0) > len(row["tok_ids"])
            ):
                raise ValueError("Invalid action type or entity pointer")
        if any(ids.min(initial=0) < 0 or ids.max(initial=0) > vocab_size for ids in cards):
            raise ValueError("Card ID outside the checkpoint vocabulary")
        zones = row["tok_zone"]
        if zones.min(initial=0) < 0 or zones.max(initial=0) >= 9:
            raise ValueError("Invalid entity zone")
        meta = row["ev_meta"]
        if meta.min(initial=0) < 0 or (meta.max(axis=0, initial=0) >= metadata_limits).any():
            raise ValueError("Invalid event metadata")
        # Reject unsafe embedding indices before submitting them to CUDA.
        if row["tok_slot"].min(initial=0) < 0 or row["tok_slot"].max(initial=0) >= slot_count:
            raise ValueError("Invalid entity slot")


def prepare_policy_rows(rows, cfg, global_strip_ids=frozenset()):
    version = getattr(cfg, "eot_mask_version", 1)
    if not global_strip_ids and version != 3:
        return rows
    prepared = []
    for row in rows:
        row = strip_global_dead_tags_row(row, global_strip_ids, version=version)
        if np.asarray(row["tok_slot"]).min(initial=0) < 0:
            raise ValueError("Invalid entity slot after global tag stripping")
        info = np.asarray(row["act_info"])
        if info.size and info[:, 1:3].max(initial=0) > len(row["tok_ids"]):
            raise ValueError("Invalid action entity pointer after global tag stripping")
        prepared.append(row)
    return prepared


def strict_value_history(cfg):
    return (cfg.history_mode == "none" and cfg.mask_hand_age and cfg.mask_eot_dead_features
            and cfg.eot_mask_version == 3)


def prepare_value_rows(rows, cfg, tag406_id=0, *, global_strip_ids=frozenset(), eot_strip_ids=None):
    version = getattr(cfg, "eot_mask_version", 1)
    strip_global = bool(global_strip_ids) or version == 3
    if not cfg.mask_eot_dead_features and not strip_global:
        return rows
    prepared = []
    skip_burns = strict_value_history(cfg)
    for row in rows:
        meta = row["ev_meta"]
        n = len(meta)
        if skip_burns:
            while n and meta[n - 1][0] == 13:
                n -= 1
        mask_eot = cfg.mask_eot_dead_features and n and meta[n - 1][0] == 6 and meta[n - 1][1] == 1
        if mask_eot:
            row = mask_eot_dead_features_row(row, tag406_id, version=version, strip_ids=eot_strip_ids,
                                             global_strip_ids=global_strip_ids)
        elif strip_global:
            row = strip_global_dead_tags_row(row, global_strip_ids, version=version)
        if (mask_eot or strip_global) and np.asarray(row["tok_slot"]).min(initial=0) < 0:
            raise ValueError("Invalid entity slot after value preprocessing")
        prepared.append(row)
    return prepared


def validate_results(results, policy):
    if not policy:
        if not np.isfinite(results).all():
            raise ValueError("Nonfinite value logit")
    elif any(not np.isfinite(value) or not np.isfinite(logits).all() for value, logits in results):
        raise ValueError("Nonfinite inference logit")


def _bucket(size, buckets):
    return next((bucket for bucket in buckets if size <= bucket), None)


def _shape(rows, policy, max_events=None):
    decks = max((max(len(r.get("deck", ())), len(r.get("played", ()))) for r in rows), default=0)
    tokens = max((len(r["tok_ids"]) for r in rows), default=0)
    actions = max((len(r.get("act_info", ())) for r in rows), default=0) if policy else 0
    if max_events is None:
        count = _bucket(len(rows), _BATCH_BUCKETS)
        widths = _WIDTH_BUCKETS
    else:
        # Fixed state widths leave the graph slots for batch and history variation.
        count = _bucket(len(rows), _FULL_POLICY_BUCKETS if policy else _FULL_VALUE_BUCKETS)
        widths = _WIDTH_BUCKETS[-1:]
    tokens = _bucket(tokens, widths)
    actions = _bucket(actions, widths) if policy else 0
    if count is None or decks > 32 or tokens is None or actions is None:
        return None
    if count * max(tokens, actions) > _MAX_GRAPH_STATES:
        return None
    # Reserve more of the fixed shape set for policy than for value-only batches.
    if max_events is None and not policy and (count == 128 or (count == 4 and tokens == 64)):
        return None
    shape = count, 32, tokens, actions
    if max_events is None:
        return shape
    longest = min(max_events, max(len(row["ev_meta"]) for row in rows))
    history = min(max_events, _bucket(longest, _HISTORY_BUCKETS))
    # Longer policy batches tend to pay for both replay and a full eager tie retry.
    if count * history > _MAX_GRAPH_EVENTS or (policy and count > 4 and history > 96):
        return None
    return (*shape, history)


def _embed_card(table, unknown_start, ids):
    if unknown_start is not None:
        ids = ids.masked_fill(ids >= unknown_start, 0)
    return torch.nn.functional.embedding(ids, table)


def _serving_model(model, device):
    count, width = model.card_delta.weight.shape
    if count * width > _MAX_EMBEDDING_ELEMENTS:
        return None, 0
    # Keep the lookup in the original output dtype, including the FP32 residual.
    ids = torch.arange(count, device=device)
    with torch.autocast("cuda", dtype=torch.bfloat16):
        table = model.embed_card(ids)
    serving = copy(model)
    serving.embed_card = partial(_embed_card, table, model.unknown_card_id_start)
    return serving, table.nbytes


def _tie_margin(best, full_history=False):
    # Shape-dependent BF16 rounding can split a tie.
    ulp = ldexp(1.0, frexp(float(best))[1] - 7)
    # History adds BF16 attention and another padded axis before the policy head.
    return max(.03125, 2 * ulp) if full_history else max(.01, ulp)


def _near_policy_tie(logits, full_history=False):
    if len(logits) < 2:
        return False
    second, best = np.partition(logits, -2)[-2:]
    return float(best) - float(second) <= _tie_margin(best, full_history)


def _needs_eager_policy(row, logits, full_history=False):
    if not _near_policy_tie(logits, full_history):
        return False
    best = logits.max()
    contenders = np.flatnonzero(logits.astype(np.float64) >= float(best) - _tie_margin(best, full_history))
    if (logits[contenders] != best).any():
        return True
    # Equal BF16 scores alone do not prove a true tie. Identical action
    # inputs do, since the policy head scores each action independently.
    return any((row[key][contenders] != row[key][contenders[0]]).any()
               for key in ("act_info", "act_ids", "act_flags"))


class _Graph:
    def __init__(self, cfg, shape, device):
        count, cards, tokens, actions = shape[:4]
        schema = []
        for key, (dtype, tail) in state_fields(cfg, False).items():
            width = actions if key.startswith("act_") else tokens if key.startswith("tok_") else cards
            dtype = torch.int64 if dtype == np.int32 else torch.float32
            schema.append((key, dtype, (count, width, *tail)))
        schema.extend((
            ("dense", torch.float32, (count, cfg.dense_dim)),
            ("tok_mask", torch.bool, (count, tokens)),
            ("act_mask", torch.bool, (count, actions)),
        ))
        if len(shape) == 5:
            history = shape[4]
            for key, (dtype, tail) in EVENT_FIELDS.items():
                dtype = torch.int64 if dtype == np.int32 else torch.float32
                schema.append((key, dtype, (count, history, *tail)))
            schema.append(("ev_lengths", torch.int64, (count,)))
        layout = []
        end = 0
        for key, dtype, dims in schema:
            offset = (end + 7) & ~7
            end = offset + int(np.prod(dims)) * dtype.itemsize
            layout.append((key, dtype, dims, offset, end))
        self.host = torch.empty(end, dtype=torch.uint8, pin_memory=True)
        self.host_bytes = self.host.numpy()
        self.device = torch.empty(end, dtype=torch.uint8, device=device)
        self.views = {
            key: self.host[start:end].view(dtype).view(dims).numpy()
            for key, dtype, dims, start, end in layout
        }
        self.batch = {
            key: self.device[start:end].view(dtype).view(dims)
            for key, dtype, dims, start, end in layout
        }
        self.host_output = torch.empty((count, 1 + actions), dtype=torch.float32, pin_memory=True)
        self.output = torch.empty_like(self.host_output, device=device)
        self.cuda_bytes = end + self.output.nbytes
        self.output_view = self.host_output.numpy()
        self.fields = [(key, view) for key, view in self.views.items()
                       if key not in ("dense", "tok_mask", "act_mask", "ev_lengths")
                       and key not in EVENT_FIELDS and view.shape[1]]
        self.event_fields = [(key, self.views[key]) for key in EVENT_FIELDS if key in self.views]
        self.event_lengths = self.views.get("ev_lengths")
        self.max_events = cfg.max_events
        self.actions = actions
        self.native_pack = (cfg, shape) if cfg.history_mode == "none" and len(shape) == 4 else None

    def pack(self, rows):
        if self.native_pack is not None:
            cfg, shape = self.native_pack
            if try_pack(rows, cfg, shape, self.host_bytes, self.views) is True:
                return
        self.host_bytes.fill(0)
        dense = self.views["dense"]
        tok_mask = self.views["tok_mask"]
        act_mask = self.views["act_mask"]
        for i, row in enumerate(rows):
            dense[i] = row["dense"]
            tok_mask[i, :len(row["tok_ids"])] = True
            if self.actions:
                act_mask[i, :len(row.get("act_info", ()))] = True
            for key, view in self.fields:
                values = row.get(key)
                if values is not None and len(values):
                    view[i, :len(values)] = values
            if self.event_lengths is not None:
                length = min(len(row["ev_meta"]), self.max_events)
                # Right padding stays invisible to causal attention. The model
                # masks cross-attention and selects the last event by this length.
                self.event_lengths[i] = length
                if length:
                    for key, view in self.event_fields:
                        view[i, :length] = row[key][-length:]

    def capture(self, model, stream, pool):
        def forward():
            with torch.autocast("cuda", dtype=torch.bfloat16, cache_enabled=False):
                output = model(self.batch, return_aux=False, return_rep=False)
                torch.cat((output["value_logit"][:, None], output["policy_logits"]), dim=1, out=self.output)

        # Warm the same stream and kernels before capturing the fixed addresses.
        self.device.copy_(self.host, non_blocking=True)
        forward()
        stream.synchronize()
        graph = torch.cuda.CUDAGraph()
        graph.capture_begin(pool=pool, capture_error_mode="thread_local")
        try:
            forward()
        finally:
            graph.capture_end()
        self.graph = graph

    def replay(self, stream):
        self.device.copy_(self.host, non_blocking=True)
        self.graph.replay()
        self.host_output.copy_(self.output, non_blocking=True)
        stream.synchronize()

    def results(self, rows, policy):
        data = self.output_view[:len(rows)]
        return ([(out[0], out[1:1 + len(row["act_info"])].copy()) for row, out in zip(rows, data)]
                if policy else data[:, 0].copy())


class _ModelCache:
    def __init__(self, *, stable=False):
        self.stable = stable
        self.graphs = {}
        self.failed = set()
        self.disabled = False
        self.graph_bytes = 0
        self.serving_bytes = 0
        self.next_pressure_check = 0
        self.stream = None
        self.pool = None
        self.serving = None
        self.serving_ready = False

    def _under_pressure(self, device, headroom=0):
        self.next_pressure_check = perf_counter() + _PRESSURE_CHECK_SECONDS
        free, total = torch.cuda.mem_get_info(device)
        reserved = torch.cuda.memory_reserved(device)
        return (free < max(1024 * _MIB, total // 8) + headroom
                or reserved + headroom > min(_MAX_PROCESS_RESERVED, total // 4))

    def _measure_bytes(self, device, extra=None):
        segments = torch.cuda.memory_snapshot()
        if segments and "segment_pool_id" not in segments[0]:
            # Older allocators only report process-wide reserved memory.
            return torch.cuda.memory_reserved(device)
        pool_bytes = sum(segment["total_size"] for segment in segments
                         if segment["device"] == device.index and segment["segment_pool_id"] == self.pool)
        return (pool_bytes + self.serving_bytes + sum(graph.cuda_bytes for graph in self.graphs.values())
                + (0 if extra is None else extra.cuda_bytes))

    def _disable(self, device, stats):
        # The allocator retains shared segments until the last graph is released.
        # Release the whole pool once under pressure and never recapture it.
        if self.stream is not None:
            self.stream.synchronize()
        stats["cache_evictions"] += len(self.graphs)
        self.graphs.clear()
        self.serving = None
        self.pool = None
        self.graph_bytes = 0
        self.disabled = True
        with torch.cuda.device(device):
            torch.cuda.empty_cache()

    def predict(self, model, cfg, shape, rows, policy, device, stats):
        if self.disabled:
            stats["fallback_graph_budget"] += 1
            return NotImplemented
        if shape in self.failed:
            stats["fallback_cached_failure"] += 1
            return NotImplemented
        graph = self.graphs.get(shape)
        missing = graph is None
        if perf_counter() >= self.next_pressure_check and self._under_pressure(device):
            del graph
            self._disable(device, stats)
            stats["fallback_graph_budget"] += 1
            return NotImplemented
        if missing and (len(self.graphs) >= _MAX_GRAPHS or self._under_pressure(device, _CAPTURE_HEADROOM)):
            stats["fallback_graph_budget"] += 1
            return NotImplemented

        if self.stream is None:
            self.stream = torch.cuda.Stream(device=device)
            self.stream.wait_stream(torch.cuda.current_stream(device))
            self.pool = torch.cuda.graph_pool_handle()
        try:
            with torch.cuda.device(device), torch.cuda.stream(self.stream):
                if missing:
                    graph = _Graph(cfg, shape, device)
                if missing and self.stable:
                    # Priming is independent of the first request's contents.
                    graph.host_bytes.fill(0)
                else:
                    graph.pack(rows)
                if missing:
                    stats["capture_attempts"] += 1
                    started = perf_counter()
                    try:
                        if not self.serving_ready:
                            self.serving, self.serving_bytes = _serving_model(model, device)
                            self.serving_ready = True
                        graph.capture(self.serving if self.serving is not None else model, self.stream, self.pool)
                    finally:
                        stats["capture_ms"] += (perf_counter() - started) * 1000
                    stats["captures"] += 1
                    self.graph_bytes = self._measure_bytes(device, graph)
                    stats["peak_cache_bytes"] = max(stats["peak_cache_bytes"], self.graph_bytes)
                    if self.graph_bytes <= _MAX_GRAPH_BYTES and not self._under_pressure(device):
                        self.graphs[shape] = graph
                if shape in self.graphs:
                    if missing and self.stable:
                        graph.pack(rows)
                    if not missing:
                        stats["cache_hits"] += 1
                    stats["graph_bucket_rows"] += shape[0]
                    started = perf_counter()
                    try:
                        graph.replay(self.stream)
                    finally:
                        stats["replay_ms"] += (perf_counter() - started) * 1000
        except RuntimeError as error:
            # A device assert or a lost CUDA context cannot safely fall back.
            message = str(error).lower()
            if any(word in message for word in ("device-side assert", "illegal memory access", "launch failure")):
                raise
            oom = isinstance(error, torch.OutOfMemoryError) or "out of memory" in message
            if not oom and not any(word in message for word in ("capture", "cuda graph", "not supported")):
                raise
        else:
            if shape in self.graphs:
                return graph.results(rows, policy)
            del graph
            self._disable(device, stats)
            stats["fallback_graph_budget"] += 1
            return NotImplemented

        self.stream.synchronize()
        del graph
        stats["fallback_cuda_error"] += 1
        self.failed.add(shape)
        self.graph_bytes = self._measure_bytes(device)
        if (oom or shape in self.graphs or self.graph_bytes > _MAX_GRAPH_BYTES
                or self._under_pressure(device)):
            self._disable(device, stats)
        return NotImplemented


def _graph_device(model, vocab_size, cfg, opcode, rows, device, bf16):
    device = torch.device(device)
    if (device.type != "cuda" or not bf16 or opcode not in (1, 2, 3) or not rows
            or cfg.history_mode not in ("none", "full") or cfg.arch_version != 3
            or (cfg.history_mode == "full" and not 0 < cfg.max_events <= _HISTORY_BUCKETS[-1])
            or type(model) is not AutoStoneNet or model.training or cfg != model.config):
        return None
    device = torch.device("cuda", torch.cuda.current_device() if device.index is None else device.index)
    if (model.card_delta.weight.device != device or model.card_delta.weight.dtype != torch.float32
            or model.card_delta.num_embeddings != vocab_size + 1
            or torch.cuda.get_device_capability(device)[0] < 8
            or torch.cuda.get_allocator_backend() != "native"):
        return None
    if opcode == 2 and any(len(row.get("act_info", ())) for row in rows):
        return None
    return device


def _run_graph(model, cfg, shape, rows, policy, device, stats, *, stable=False):
    caches = _STABLE_CACHE if stable else _CACHE
    # Graphs share scratch space. Static inputs and outputs are private,
    # and each replay is synchronized before another graph can use the pool.
    with _CUDA_LOCK:
        cache = caches.get(model)
        if cache is None:
            cache = caches[model] = _ModelCache(stable=stable)
        try:
            return cache.predict(model, cfg, shape, rows, policy, device, stats)
        finally:
            stats["peak_cache_bytes"] = max(stats["peak_cache_bytes"], cache.graph_bytes)


def _predict_graph(model, cfg, rows, policy, device, stats):
    shape = _shape(rows, policy, cfg.max_events if cfg.history_mode == "full" else None)
    if shape is None:
        stats["fallback_shape"] += 1
        return NotImplemented

    results = _run_graph(model, cfg, shape, rows, policy, device, stats)
    if results is not NotImplemented:
        validate_results(results, policy)
    return results


def _stable_shape(row, policy, cfg):
    # Use one state-width bucket per row to bound the number of graphs.
    # Cards have a separate fixed width, including both deck and played.
    width = _bucket(max(len(row["tok_ids"]), len(row["act_info"]) if policy else 0), _WIDTH_BUCKETS)
    if width is None or max(len(row["deck"]), len(row["played"])) > 64:
        return None
    state_shape = (64, width, width if policy else 0)
    if cfg.history_mode == "none":
        return (16, *state_shape)
    events = min(len(row["ev_meta"]), cfg.max_events)
    history = min(cfg.max_events, _bucket(events, _HISTORY_BUCKETS))
    return (8 if history <= 32 else 4, *state_shape, history)


def predict_stable_batch(model, vocab_size, cfg, opcode, rows, *, device, bf16, stats, eager_row):
    """Predict preprocessed rows with a backend and shape determined per row."""
    if not rows:
        return []
    device = _graph_device(model, vocab_size, cfg, opcode, rows, device, bf16)
    if device is None:
        raise ValueError("Stable sampling requires an eval-mode v3 none/full model on supported CUDA BF16")
    policy = opcode in (1, 3)
    full_history = cfg.history_mode == "full"
    buckets = defaultdict(list)
    for index, row in enumerate(rows):
        buckets[_stable_shape(row, policy, cfg)].append(index)

    results = [None] * len(rows)
    for shape, indices in buckets.items():
        if shape is None:
            stats["fallback_shape"] += len(indices)
            stats["fallback_batches"] += len(indices)
            stats["fallback_rows"] += len(indices)
            for index in indices:
                results[index] = eager_row(rows[index])
            continue
        capacity = shape[0]
        for start in range(0, len(indices), capacity):
            chunk = indices[start:start + capacity]
            batch = [rows[index] for index in chunk]
            started = perf_counter()
            try:
                predicted = _run_graph(model, cfg, shape, batch, policy, device, stats, stable=True)
            finally:
                stats["graph_ms"] += (perf_counter() - started) * 1000
            if predicted is NotImplemented:
                # Memory pressure or capture failure must not change this
                # bucket's arithmetic after a client has cached its results.
                raise RuntimeError(f"Stable sampling CUDA graph unavailable for shape {shape}")
            validate_results(predicted, policy)
            stats["graph_batches"] += 1
            for index, result in zip(chunk, predicted):
                if policy and _needs_eager_policy(rows[index], result[1], full_history):
                    stats["tie_rows"] += 1
                    stats["fallback_batches"] += 1
                    stats["fallback_rows"] += 1
                    result = eager_row(rows[index])
                else:
                    stats["graph_rows"] += 1
                results[index] = result
    return results


def predict_fast_batch(model, vocab_size, cfg, opcode, rows, *, device, bf16, stats):
    """Run the graph on validated, preprocessed rows and identify rows to retry."""
    device = _graph_device(model, vocab_size, cfg, opcode, rows, device, bf16)
    if device is None:
        stats["fallback_unsupported"] += 1
        return NotImplemented
    policy = opcode in (1, 3)
    results = _predict_graph(model, cfg, rows, policy, device, stats)
    if results is NotImplemented:
        return results
    full_history = cfg.history_mode == "full"
    retry = ([i for i, (row, (_, logits)) in enumerate(zip(rows, results))
              if _needs_eager_policy(row, logits, full_history)] if policy else [])
    return results, retry


@torch.inference_mode()
def predict_fast(model, vocab_size, cfg, opcode, rows, tag406_id=0, *, device, bf16,
                 global_strip_ids=frozenset(), eot_strip_ids=None):
    """Standalone graph API. A policy tie signals that the caller must use eager."""
    device = _graph_device(model, vocab_size, cfg, opcode, rows, device, bf16)
    if device is None:
        return NotImplemented
    policy = opcode in (1, 3)
    _validate(rows, cfg, vocab_size, policy, model.slot_emb.num_embeddings)
    if policy:
        rows = prepare_policy_rows(rows, cfg, global_strip_ids)
    else:
        rows = prepare_value_rows(rows, cfg, tag406_id, global_strip_ids=global_strip_ids, eot_strip_ids=eot_strip_ids)
    results = _predict_graph(model, cfg, rows, policy, device, Counter())
    if (results is not NotImplemented and policy
            and any(_near_policy_tie(logits, cfg.history_mode == "full") for _, logits in results)):
        return NotImplemented
    return results
