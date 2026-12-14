"""Length-prefixed AutoStone inference server for AutoStoneGpuClient.cs."""

import argparse
from collections import Counter, OrderedDict, defaultdict, deque
from concurrent.futures import Future
from contextlib import nullcontext
from importlib.util import find_spec
import json
from pathlib import Path
from queue import Empty, Queue, SimpleQueue
import socket
import socketserver
import struct
import sys
from threading import Lock, Thread
from time import perf_counter, sleep
from weakref import ref

import numpy as np
import torch

from autostone_fast_inference import _validate, prepare_policy_rows, prepare_value_rows, validate_results
from train_autostone import (
    clock_metrics_from_logits, eot_mask_tag_ids, load_checkpoint, mask_eot_dead_features_row, pack_history,
    pack_states, strip_global_dead_tags_row,
)


MAX_FRAME = 64 * 1024 * 1024
MAX_BATCH = 256
FAST_BATCH_CHOICES = (32, 64, 128, MAX_BATCH)
POLICY_CACHE_ROWS = 4096
POLICY_CACHE_KEY_BYTES = 96 * 1024 * 1024
COALESCE_SEC = 0.001
FRAME_HEADER = struct.Struct(">I")
REQUEST_HEADER = struct.Struct("<BBH")


class FrameReader:
    def __init__(self, payload, offset=0, *, policy_keys=False):
        self.payload = payload
        self.offset = offset
        self.policy_keys = [] if policy_keys and isinstance(payload, bytes) else None

    def array(self, dtype, count, width=None):
        length = count if width is None else count * width
        values = np.frombuffer(self.payload, dtype=dtype, count=length, offset=self.offset)
        self.offset += values.nbytes
        return values if width is None else values.reshape(count, width)

    def count(self, limit):
        count = int(self.array("<i4", 1)[0])
        if not 0 <= count <= limit:
            raise ValueError(f"Unexpected array length: {count}")
        return count

    def state(self, dense_dim, tok_attr_dim, max_comp):
        start = self.offset
        row = {"dense": self.array("<f4", dense_dim)}
        for name in ("deck", "played"):
            count = self.count(MAX_FRAME // 8)
            row[name] = self.array("<i4", count)
            row[name + "_counts"] = self.array("<f4", count)
        ntok = self.count(32767)
        row["tok_ids"] = self.array("<i4", ntok)
        row["tok_zone"] = self.array("u1", ntok)
        row["tok_slot"] = self.array("u1", ntok)
        row["tok_attrs"] = self.array("<f4", ntok, tok_attr_dim)
        if max_comp:
            row["tok_comp_ids"] = self.array("<i4", ntok, max_comp)
            row["tok_comp_roles"] = self.array("u1", ntok, max_comp)
        if self.policy_keys is not None:
            self.policy_state_span = start, self.offset
        nev = self.count(256)
        row["ev_src"] = self.array("<i4", nev)
        row["ev_tgt"] = self.array("<i4", nev)
        row["ev_meta"] = self.array("u1", nev, 5)
        row["ev_delta"] = self.array("<f4", nev, 6)
        return row

    def actions(self, row):
        start = self.offset
        count = self.count(MAX_FRAME // 34)
        row["act_info"] = self.array("<i2", count, 5)
        row["act_ids"] = self.array("<i4", count, 2)
        row["act_flags"] = self.array("<f4", count, 4)
        if self.policy_keys is not None:
            lo, hi = self.policy_state_span
            # Include the action count and omit the event count and all events.
            self.policy_keys.append((self.payload[lo:hi], self.payload[start:self.offset]))


def read_frame(stream):
    header = stream.read(FRAME_HEADER.size)
    if not header:
        return None
    size, = FRAME_HEADER.unpack(header)
    if not 0 < size <= MAX_FRAME:
        raise ValueError("Invalid AutoStone frame length")
    payload = stream.read(size)
    if len(payload) != size:
        raise ValueError("Incomplete AutoStone frame")
    return payload


def frame(payload):
    return FRAME_HEADER.pack(len(payload)) + payload


def control_rpc(port, op, **fields):
    payload = b"\x00" + json.dumps(dict(op=op, **fields)).encode()
    with socket.create_connection(("127.0.0.1", port), timeout=120) as sock, sock.makefile("rb") as stream:
        sock.sendall(frame(payload))
        response = read_frame(stream)
    if not response or response[0] != 0:
        raise RuntimeError(f"AutoStone control request {op} failed: {response!r}")
    result = json.loads(response[1:])
    if "error" in result:
        raise RuntimeError(f"AutoStone control request {op} failed: {result['error']}")
    return result


def prev_turns_prefix_length(meta):
    if len(meta) == 0:
        return 0
    turns = meta[:, 4]
    opp_or_zero = (turns == 0) | ((meta[:, 1] == 0) & (meta[:, 0] != 13))
    if not np.any(opp_or_zero):
        return 0
    last_opp_turn = int(turns[opp_or_zero].max())
    keep = turns <= last_opp_turn
    return int(np.flatnonzero(keep).max() + 1) if np.any(keep) else 0


class SamplingRequest:
    __slots__ = ("loaded_slot", "opcode", "rows", "policy_keys", "results", "future")

    def __init__(self, loaded_slot, opcode, rows, policy_keys=None):
        self.loaded_slot = loaded_slot
        self.opcode = opcode
        self.rows = rows
        self.policy_keys = policy_keys
        self.results = []
        self.future = Future()


def unpack_slot(loaded_slot):
    if len(loaded_slot) == 4:
        return (*loaded_slot, frozenset(), None)
    return loaded_slot


class PolicyCache:
    def __init__(self):
        self.entries = OrderedDict()
        self.key_bytes = 0

    def remember(self, key, cfg, result):
        wire = key[1]
        size = sys.getsizeof(wire) + sum(map(sys.getsizeof, wire))
        if size > POLICY_CACHE_KEY_BYTES:
            return
        while len(self.entries) >= POLICY_CACHE_ROWS or self.key_bytes + size > POLICY_CACHE_KEY_BYTES:
            _, (_, _, old_size) = self.entries.popitem(last=False)
            self.key_bytes -= old_size
        # Keep the config identity alive, but never retain a model or a frame.
        self.entries[key] = cfg, result, size
        self.key_bytes += size


def cacheable_policy(model, cfg, opcode):
    return (opcode in (1, 3) and cfg.history_mode == "none" and getattr(cfg, "arch_version", None) == 3
            and not getattr(model, "training", True))


def validate_stable_options(device, bf16, compile_model, fast_sampling, policy_cache, sim_graph,
                            bench_graph_ties, bench_audit_ties):
    if not (fast_sampling and bf16 and torch.device(device).type == "cuda"):
        raise ValueError("--stable-sampling requires --fast-sampling --bf16 and a CUDA device")
    if compile_model or policy_cache or sim_graph or bench_graph_ties or bench_audit_ties:
        raise ValueError("--stable-sampling is incompatible with --compile, --policy-cache, --sim-graph "
                         "and bench tie diagnostics")


class InferenceWorker:
    def __init__(self, device, bf16, compile_model, *, fast_sampling=False,
                 bench_graph_ties=False, bench_audit_ties=False, policy_cache=False, sim_graph=False,
                 fast_batch=None, stable_sampling=False):
        if stable_sampling:
            validate_stable_options(device, bf16, compile_model, fast_sampling, policy_cache, sim_graph,
                                    bench_graph_ties, bench_audit_ties)
        if fast_batch is not None:
            if not fast_sampling:
                raise ValueError("fast_batch requires fast_sampling")
            if not isinstance(fast_batch, int) or fast_batch not in FAST_BATCH_CHOICES:
                raise ValueError(f"fast_batch must be one of {FAST_BATCH_CHOICES}")
        if bench_graph_ties and bench_audit_ties:
            raise ValueError("Tie diagnostics are mutually exclusive")
        if (bench_graph_ties or bench_audit_ties) and not fast_sampling:
            raise ValueError("Tie diagnostics require fast_sampling")
        if policy_cache and not fast_sampling:
            raise ValueError("Policy cache requires fast_sampling")
        if sim_graph and not fast_sampling:
            raise ValueError("Sim graph requires fast_sampling")
        if sim_graph and (bench_graph_ties or bench_audit_ties or policy_cache):
            raise ValueError("Sim graph is mutually exclusive with tie diagnostics and policy cache")
        self.device = torch.device(device)
        self.bf16 = bf16
        self.compile_model = compile_model
        self.fast_sampling = fast_sampling
        self.stable_sampling = stable_sampling
        self.fast_batch = MAX_BATCH if fast_batch is None else fast_batch
        self.policy_cache = policy_cache
        self.bench_graph_ties = bench_graph_ties
        self.bench_audit_ties = bench_audit_ties
        self.sim_graph = sim_graph
        self.slots = {}
        self.lock = Lock()
        self.queue = SimpleQueue() if fast_sampling else Queue()
        if fast_sampling:
            self.fast_stats_lock = Lock()
            self.fast_stats = defaultdict(lambda: dict(batches=0, rows=0, mixed_policy_batches=0, errors=0))
            self.fast_details = defaultdict(Counter)
            self.fast_batch_sizes = defaultdict(Counter)
        self.thread = Thread(target=self.run_fast if fast_sampling else self.run,
                             name="autostone-inference", daemon=True)
        self.thread.start()

    def reload(self, slot, path, *, mask_eot_dead_features=None, eot_mask_version=None):
        if not 0 <= slot <= 255:
            raise ValueError("Slot must be in 0..255")
        model, vocab = load_checkpoint(path, self.device, mask_eot_dead_features=mask_eot_dead_features,
                                       eot_mask_version=eot_mask_version)
        model.eval()
        predict = model
        if self.compile_model:
            backend = "inductor" if self.device.type != "cuda" or find_spec("triton") else "aot_eager"
            predict = torch.compile(model, backend=backend, dynamic=True)
        with self.lock:
            if slot in self.slots:
                _, current_vocab, current_cfg, *_ = self.slots[slot]
                if (current_vocab != vocab or (current_cfg.arch_version < 3) != (model.config.arch_version < 3)
                        or current_cfg.use_delta_head != model.config.use_delta_head
                        or current_cfg.use_clock_head != model.config.use_clock_head):
                    raise ValueError("Reload must preserve the slot vocabulary and protocol cached by C# clients")
            self.slots[slot] = (predict, vocab, model.config, vocab.get("TAG_406", 0),
                                *eot_mask_tag_ids(vocab, model.config))
        return vocab

    def submit(self, loaded_slot, opcode, rows, *, policy_keys=None):
        if self.fast_sampling:
            if not rows:
                return []
            request = SamplingRequest(loaded_slot, opcode, rows, policy_keys)
            self.queue.put(request)
            return request.future.result(timeout=120)
        model, vocab, cfg, tag406_id, global_strip_ids, eot_strip_ids = unpack_slot(loaded_slot)
        futures = [Future() for _ in rows]
        batch_key = (model, len(vocab), cfg, tag406_id, global_strip_ids, eot_strip_ids, opcode)
        self.queue.put((batch_key, rows, futures))
        return [future.result(timeout=120) for future in futures]

    def next_until(self, deadline):
        if sys.platform != "win32":
            return self.queue.get(timeout=max(0.0, deadline - perf_counter()))
        # Python 3.10 on Windows rounds timed queue waits up to a system tick.
        while True:
            try:
                return self.queue.get_nowait()
            except Empty:
                if perf_counter() >= deadline:
                    raise
            sleep(0)

    def run(self):
        pending = None
        while True:
            job = pending if pending is not None else self.queue.get()
            pending = None
            if job is None:
                return
            batches = defaultdict(list)
            room = MAX_BATCH
            deadline = perf_counter() + COALESCE_SEC
            stopping = False
            while room:
                key, rows, futures = job
                opcode = key[-1]
                if opcode in (4, 5):
                    # A request contributes one future, but its root and candidates share a forward pass.
                    cost = len(rows[0])
                    take = int(cost <= room or room == MAX_BATCH)
                else:
                    take = min(room, len(rows))
                    cost = take
                if take:
                    batches[key].extend(zip(rows[:take], futures[:take]))
                    room = max(0, room - cost)
                if take < len(rows):
                    pending = (key, rows[take:], futures[take:])
                    break
                if room:
                    try:
                        job = self.next_until(deadline)
                    except Empty:
                        break
                    if job is None:
                        stopping = True
                        break
            for (model, vocab_size, cfg, tag406_id, global_strip_ids, eot_strip_ids, opcode), entries in batches.items():
                rows, futures = zip(*entries)
                try:
                    results = self.predict(model, vocab_size, cfg, opcode, rows, tag406_id=tag406_id,
                                           global_strip_ids=global_strip_ids, eot_strip_ids=eot_strip_ids)
                    for future, result in zip(futures, results):
                        future.set_result(result)
                except Exception as error:
                    for future in futures:
                        future.set_exception(error)
            if stopping:
                return

    def run_fast(self):
        policy_cache = PolicyCache() if self.policy_cache else None
        batch_limit = self.fast_batch
        pending = None
        while True:
            request = pending if pending is not None else self.queue.get()
            pending = None
            if request is None:
                return
            batches = {}
            room = batch_limit
            stopping = False
            while room:
                model, vocab, cfg, tag406_id, global_strip_ids, eot_strip_ids = unpack_slot(request.loaded_slot)
                opcode = request.opcode
                start = len(request.results)
                remaining = len(request.rows) - start
                if opcode in (4, 5):
                    # The root and all candidates must stay together, even if oversized.
                    cost = len(request.rows[start])
                    take = int(cost <= room or room == batch_limit)
                else:
                    take = cost = min(room, remaining)
                if take:
                    merge_policy = self.stable_sampling or cfg.history_mode == "none"
                    batch_op = 3 if opcode == 1 and merge_policy else opcode
                    key = (id(model), len(vocab), id(cfg), tag406_id, global_strip_ids, eot_strip_ids, batch_op)
                    batch_rows, chunks = batches.setdefault(key, ([], []))
                    batch_rows.extend(request.rows[start:start + take])
                    chunks.append((request, take))
                    room = max(0, room - cost)
                if take < remaining:
                    pending = request
                    break
                if room:
                    try:
                        request = self.queue.get_nowait()
                    except Empty:
                        break
                    if request is None:
                        stopping = True
                        break
            for batch_rows, chunks in batches.values():
                first = chunks[0][0]
                model, vocab, cfg, tag406_id, global_strip_ids, eot_strip_ids = unpack_slot(first.loaded_slot)
                mixed = any(request.opcode != first.opcode for request, _ in chunks)
                opcode = 3 if mixed else first.opcode
                error = None
                timings = Counter()
                started = perf_counter()
                try:
                    predict_options = {}
                    if self.sim_graph and mixed:
                        main_policy_indices = set()
                        offset = 0
                        for request, take in chunks:
                            if request.opcode == 1:
                                main_policy_indices.update(range(offset, offset + take))
                            offset += take
                        predict_options["main_policy_indices"] = main_policy_indices
                    if policy_cache is not None and cacheable_policy(model, cfg, opcode) and any(
                        request.policy_keys is not None for request, _ in chunks
                    ):
                        keys = []
                        for request, take in chunks:
                            start = len(request.results)
                            keys.extend([None] * take if request.policy_keys is None
                                        else request.policy_keys[start:start + take])
                        predict_options["policy_cache_input"] = policy_cache, keys
                    results = self.predict(model, len(vocab), cfg, opcode, batch_rows,
                                           tag406_id=tag406_id, global_strip_ids=global_strip_ids,
                                           eot_strip_ids=eot_strip_ids, sampling=timings, **predict_options)
                    if len(results) != len(batch_rows):
                        raise ValueError("Unexpected inference result count")
                    offset = 0
                    for request, take in chunks:
                        request.results.extend(results[offset:offset + take])
                        offset += take
                except Exception as exc:
                    error = exc
                timings["total_ms"] = (perf_counter() - started) * 1000
                peak_cache_bytes = timings.pop("peak_cache_bytes", 0)
                batch_size = sum(map(len, batch_rows)) if opcode in (4, 5) else len(batch_rows)
                with self.fast_stats_lock:
                    stats = self.fast_stats[opcode]
                    stats["batches"] += 1
                    stats["rows"] += len(batch_rows)
                    stats["mixed_policy_batches"] += mixed
                    stats["errors"] += error is not None
                    detail = self.fast_details[opcode]
                    detail.update(timings)
                    detail["peak_cache_bytes"] = max(detail["peak_cache_bytes"], peak_cache_bytes)
                    self.fast_batch_sizes[opcode][batch_size] += 1
                for request, _ in chunks:
                    if error is not None:
                        request.future.set_exception(error)
                        if pending is request:
                            pending = None
                    elif len(request.results) == len(request.rows):
                        request.future.set_result(request.results)
            if stopping:
                return

    def sampling_stats(self, *, reset=False, detailed=False):
        with self.fast_stats_lock:
            stats = {opcode: dict(counts, mean_batch_rows=counts["rows"] / counts["batches"])
                     for opcode, counts in self.fast_stats.items()}
            if detailed:
                for opcode, values in stats.items():
                    detail = self.fast_details[opcode]
                    for key in (
                        "capture_attempts", "captures", "cache_hits", "cache_evictions", "peak_cache_bytes",
                        "graph_batches", "graph_rows", "graph_bucket_rows", "eager_batches", "eager_rows",
                        "fallback_batches", "fallback_rows", "tie_rows", "skipped_tie_rows",
                        "audit_policy_rows", "audit_changed_top1", "fallback_unsupported", "fallback_shape",
                        "fallback_cached_failure", "fallback_cuda_error", "fallback_graph_budget",
                        "fallback_legacy", "validation_ms", "graph_ms", "capture_ms", "replay_ms",
                        "eager_ms", "eager_pack_ms", "total_ms", "native_validated_rows",
                        "policy_cache_hits", "policy_cache_rows", "policy_cache_within", "policy_cache_full_batches",
                    ):
                        values[key] = detail[key]
                    values["mean_ms"] = detail["total_ms"] / values["batches"]
                    values["batch_sizes"] = dict(self.fast_batch_sizes[opcode])
            if reset:
                self.fast_stats.clear()
                self.fast_details.clear()
                self.fast_batch_sizes.clear()
        return stats

    @torch.inference_mode()
    def predict(self, model, vocab_size, cfg, opcode, rows, *, tag406_id=0, global_strip_ids=frozenset(),
                eot_strip_ids=None, sampling=None, policy_cache_input=None, main_policy_indices=frozenset()):
        if getattr(self, "stable_sampling", False) and opcode not in (1, 2, 3):
            raise ValueError("--stable-sampling supports inference opcodes 1, 2 and 3")
        grouped = opcode in (4, 5)
        counts = None
        if grouped:
            counts = [len(group) - 1 for group in rows]
            rows = [group[0] for group in rows] + [state for group in rows for state in group[1:]]
        policy = opcode in (1, 3)
        started = perf_counter() if sampling is not None else 0
        try:
            native_validated = False
            if self.fast_sampling:
                try:
                    from autostone_native_validate import try_validate
                except ImportError:
                    pass
                else:
                    native_validated = try_validate(rows, cfg, vocab_size, policy) is True
            if not native_validated:
                _validate(rows, cfg, vocab_size, policy)
            elif sampling is not None:
                sampling["native_validated_rows"] += len(rows)
        finally:
            if sampling is not None:
                sampling["validation_ms"] += (perf_counter() - started) * 1000

        original_rows = rows
        version = getattr(cfg, "eot_mask_version", 1)
        if policy and (global_strip_ids or version == 3):
            rows = prepare_policy_rows(rows, cfg, global_strip_ids)
        elif opcode == 2:
            rows = prepare_value_rows(rows, cfg, tag406_id, global_strip_ids=global_strip_ids,
                                      eot_strip_ids=eot_strip_ids)
        elif grouped:
            n_roots = len(counts)
            if global_strip_ids or version == 3:
                rows[:n_roots] = [
                    strip_global_dead_tags_row(row, global_strip_ids, version=version)
                    for row in rows[:n_roots]
                ]
            if cfg.mask_eot_dead_features:
                rows[n_roots:] = [
                    mask_eot_dead_features_row(row, tag406_id, version=version, strip_ids=eot_strip_ids,
                                               global_strip_ids=global_strip_ids)
                    for row in rows[n_roots:]
                ]

        if policy_cache_input is not None:
            cache, keys = policy_cache_input
            scope = (id(model), ref(model), id(cfg), vocab_size, version, tag406_id,
                     global_strip_ids, eot_strip_ids)
            return self._predict_cached(cache, scope, keys, model, vocab_size, cfg, opcode, original_rows, rows,
                                        tag406_id, global_strip_ids, eot_strip_ids, sampling)
        return InferenceWorker._predict_prepared(self, model, vocab_size, cfg, opcode, original_rows, rows, counts,
                                                 tag406_id, global_strip_ids, eot_strip_ids, sampling,
                                                 main_policy_indices=main_policy_indices)

    def _predict_cached(self, cache, scope, keys, model, vocab_size, cfg, opcode, original_rows, rows,
                        tag406_id, global_strip_ids, eot_strip_ids, sampling):
        results = [None] * len(rows)
        misses = []
        pending = {}
        hits = {}
        for i, wire in enumerate(keys):
            if wire is None:
                misses.append(i)
                continue
            sampling["policy_cache_rows"] += 1
            key = scope, wire
            entry = cache.entries.get(key)
            if entry is not None:
                results[i] = entry[1]
                hits[key] = None
                sampling["policy_cache_hits"] += 1
            elif key in pending:
                pending[key].append(i)
                sampling["policy_cache_within"] += 1
            else:
                pending[key] = [i]
                misses.append(i)

        if misses:
            predicted = self._predict_prepared(model, vocab_size, cfg, opcode,
                                               [original_rows[i] for i in misses], [rows[i] for i in misses],
                                               None, tag406_id, global_strip_ids, eot_strip_ids, sampling)
            if len(predicted) != len(misses):
                raise ValueError("Unexpected inference result count")
            for i, result in zip(misses, predicted):
                results[i] = result
            # Detach cached logits from graph/eager batch arrays before publishing entries.
            for indices in pending.values():
                value, logits = results[indices[0]]
                result = float(value), np.array(logits, copy=True)
                for i in indices:
                    results[i] = result
        else:
            sampling["policy_cache_full_batches"] += 1
        for key in hits:
            cache.entries.move_to_end(key)
        for key, indices in pending.items():
            cache.remember(key, cfg, results[indices[0]])
        return results

    def _predict_prepared(self, model, vocab_size, cfg, opcode, original_rows, rows, counts,
                          tag406_id, global_strip_ids, eot_strip_ids, sampling, *, main_policy_indices=frozenset()):
        if getattr(self, "stable_sampling", False):
            from autostone_fast_inference import predict_stable_batch

            if sampling is None:
                sampling = Counter()

            def eager_row(row):
                started = perf_counter()
                sampling["eager_batches"] += 1
                sampling["eager_rows"] += 1
                try:
                    return InferenceWorker._predict_eager(self, model, cfg, opcode, [row], None,
                                                          sampling=sampling)[0]
                finally:
                    sampling["eager_ms"] += (perf_counter() - started) * 1000

            return predict_stable_batch(model, vocab_size, cfg, opcode, rows, device=self.device,
                                        bf16=self.bf16, stats=sampling, eager_row=eager_row)
        policy = opcode in (1, 3)
        use_fast = self.fast_sampling and opcode in (1, 2, 3) and cfg.history_mode in ("none", "full")
        graph_results, retry = NotImplemented, []
        if use_fast:
            # Keep the original backend calling convention available.
            import autostone_fast_inference as fast

            if sampling is None:
                sampling = Counter()
            started = perf_counter()
            try:
                if hasattr(fast, "predict_fast_batch"):
                    attempt = fast.predict_fast_batch(model, vocab_size, cfg, opcode, rows,
                                                      device=self.device, bf16=self.bf16, stats=sampling)
                    if attempt is not NotImplemented:
                        graph_results, retry = attempt
                elif cfg.history_mode == "none":
                    mask_options = {}
                    if global_strip_ids:
                        mask_options["global_strip_ids"] = global_strip_ids
                    if not policy and cfg.mask_eot_dead_features and eot_strip_ids is not None:
                        legacy_eot_ids = {tag406_id} if tag406_id > 0 else set()
                        if eot_strip_ids != legacy_eot_ids:
                            mask_options["eot_strip_ids"] = eot_strip_ids
                    graph_results = fast.predict_fast(model, vocab_size, cfg, opcode, original_rows,
                                                      tag406_id=tag406_id, device=self.device, bf16=self.bf16,
                                                      **mask_options)
                    if graph_results is not NotImplemented:
                        validate_results(graph_results, policy)
                    else:
                        sampling["fallback_legacy"] += 1
            finally:
                sampling["graph_ms"] += (perf_counter() - started) * 1000
            if graph_results is not NotImplemented:
                sampling["graph_batches"] += 1
                if retry:
                    sampling["tie_rows"] += len(retry)
                    if policy and getattr(self, "bench_graph_ties", False):
                        sampling["skipped_tie_rows"] += len(retry)
                        retry = []
                    elif opcode == 3 and cfg.history_mode == "none" and getattr(self, "sim_graph", False):
                        # A mixed batch uses opcode 3 but must still retry its opcode 1 ties.
                        original_tie_count = len(retry)
                        retry = [i for i in retry if i in main_policy_indices]
                        sampling["skipped_tie_rows"] += original_tie_count - len(retry)
                if not retry:
                    sampling["graph_rows"] += len(rows)
                    return graph_results
                if cfg.history_mode == "full":
                    # Preserve the eager batch shape. Retrying only the tied
                    # rows can itself change BF16 rounding and the winning action.
                    retry = []
                else:
                    sampling["graph_rows"] += len(rows) - len(retry)
                    rows = [rows[i] for i in retry]
            sampling["fallback_batches"] += 1
            sampling["fallback_rows"] += len(rows)

        # Invoke the common eager path on already validated rows.
        if sampling is not None:
            sampling["eager_batches"] += 1
            sampling["eager_rows"] += len(rows)
            started = perf_counter()
        try:
            results = InferenceWorker._predict_eager(self, model, cfg, opcode, rows, counts, sampling=sampling)
        finally:
            if sampling is not None:
                sampling["eager_ms"] += (perf_counter() - started) * 1000
        if policy and getattr(self, "bench_audit_ties", False) and graph_results is not NotImplemented:
            graph_recomputed = (graph_results[i] for i in retry) if retry else graph_results
            for (_, graph_logits), (_, eager_logits) in zip(graph_recomputed, results):
                if len(graph_logits) and len(eager_logits):
                    sampling["audit_policy_rows"] += 1
                    sampling["audit_changed_top1"] += int(np.argmax(graph_logits) != np.argmax(eager_logits))
        if retry:
            for i, result in zip(retry, results):
                graph_results[i] = result
            return graph_results
        return results

    def _predict_eager(self, model, cfg, opcode, rows, counts, *, sampling=None):
        grouped = counts is not None
        started = perf_counter() if sampling is not None else 0
        histories = []
        for row in rows:
            if cfg.history_mode == "none":
                histories.append({k: row[k][:0] for k in ("ev_src", "ev_tgt", "ev_meta", "ev_delta")})
            else:
                end = (prev_turns_prefix_length(row["ev_meta"])
                       if cfg.history_mode == "prev_turns" else len(row["ev_meta"]))
                histories.append({k: row[k][:end][-cfg.max_events:]
                                  for k in ("ev_src", "ev_tgt", "ev_meta", "ev_delta")})
        pack = None
        if self.fast_sampling and self.device.type == "cuda" and self.bf16 and not grouped:
            import autostone_fast_inference as fast

            pack = getattr(fast, "pack_eager_batch", None)
        if pack is None:
            batch = pack_states(rows, self.device, config=cfg) | pack_history(histories, self.device)
        else:
            batch = pack(rows, histories, self.device, cfg)
        if sampling is not None:
            sampling["eager_pack_ms"] += (perf_counter() - started) * 1000
        with (torch.autocast(self.device.type, dtype=torch.bfloat16) if self.bf16 else nullcontext()):
            output = model(batch, return_aux=False, return_rep=grouped)
            if grouped:
                rep = output["state_rep"]
                n_roots = len(counts)
                root_indices = [i for i, count in enumerate(counts) for _ in range(count)]
                tokens = ()
                if model.delta_xattn is not None:
                    tok, mask = output["tok_rep"], output["tok_mask"]
                    tokens = (tok[root_indices], mask[root_indices], tok[n_roots:], mask[n_roots:])
                adv = model.predict_delta_adv(rep[root_indices], rep[n_roots:], *tokens).cpu().numpy()
                values = output["value_logit"][n_roots:].cpu().numpy()
                if not np.isfinite(adv).all() or not np.isfinite(values).all():
                    raise ValueError("Nonfinite delta inference logit")
                offsets = np.cumsum([0, *counts])
                if opcode == 4:
                    return [(adv[start:end], values[start:end]) for start, end in zip(offsets, offsets[1:])]
                clock = model.predict_clock(rep)
                metrics = clock_metrics_from_logits(clock["goldfish_logits"], clock["survival_logits"])
                clock_arrays = [tensor.cpu().numpy() for tensor in
                                (metrics.goldfish_expected, metrics.survival_expected, metrics.pwin_race)]
                if any(not np.isfinite(array).all() for array in clock_arrays):
                    raise ValueError("Nonfinite clock prediction")
                results = []
                for i, (start, end) in enumerate(zip(offsets, offsets[1:])):
                    group_clock = [np.concatenate((array[i:i + 1], array[n_roots + start:n_roots + end]))
                                   for array in clock_arrays]
                    results.append((adv[start:end], values[start:end], *group_clock))
                return results
        values = output["value_logit"].cpu().numpy()
        if len(values) != len(rows):
            raise ValueError("Unexpected inference result count")
        if opcode == 2:
            validate_results(values, False)
            return values
        policies = output["policy_logits"].cpu().numpy()
        if len(policies) != len(rows):
            raise ValueError("Unexpected inference result count")
        results = [(value, logits[:len(row["act_info"])]) for row, value, logits in zip(rows, values, policies)]
        validate_results(results, True)
        return results

    def close(self):
        self.queue.put(None)
        self.thread.join()


class AutoServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128

    def __init__(self, address, worker, *, static_weights=False):
        super().__init__(address, Handler)
        self.worker = worker
        self.static_weights = static_weights
        self.stats_lock = Lock()
        self.latencies = defaultdict(lambda: deque(maxlen=10000))
        self.counts = defaultdict(int)

    def track(self, opcode, started):
        with self.stats_lock:
            self.counts[opcode] += 1
            self.latencies[opcode].append((perf_counter() - started) * 1000)

    def control(self, request):
        op = request["op"]
        slot = int(request.get("slot", 0))
        if op == "vocab":
            with self.worker.lock:
                _, vocab, cfg, *_ = self.worker.slots[slot]
            result = {"vocab": vocab, "arch_version": cfg.arch_version, "dense_dim": cfg.dense_dim,
                      "tok_attr_dim": cfg.tok_attr_dim, "max_comp": cfg.max_comp,
                      "has_delta_head": cfg.use_delta_head, "has_clock_head": cfg.use_clock_head}
            if self.static_weights:
                result.update(static_weights=True, history_mode=cfg.history_mode)
            return result
        if op == "reload":
            if self.static_weights:
                raise ValueError("Reload is disabled with --static-weights")
            self.worker.reload(slot, request["path"] if "path" in request else request["ckpt"],
                               mask_eot_dead_features=request.get("mask_eot_dead_features"),
                               eot_mask_version=request.get("eot_mask_version"))
            return {"ok": True}
        if op == "shutdown":
            return {"ok": True}
        if op == "stats":
            with self.stats_lock:
                stats = {opcode: {"calls": self.counts[opcode], "mean_ms": float(np.mean(times)),
                                  "p95_ms": float(np.quantile(times, 0.95))}
                         for opcode, times in self.latencies.items()}
                if request.get("reset"):
                    self.latencies.clear()
                    self.counts.clear()
                return stats
        if op == "fast_sampling_stats" and self.worker.fast_sampling:
            return self.worker.sampling_stats(reset=request.get("reset", False), detailed=True)
        raise ValueError(f"Unknown control operation: {op}")


class Handler(socketserver.StreamRequestHandler):
    disable_nagle_algorithm = True
    timeout = 120

    def handle(self):
        while True:
            try:
                payload = read_frame(self.rfile)
            except (OSError, ValueError, struct.error):
                return
            if payload is None:
                return
            opcode = payload[0]
            stop = False
            started = perf_counter()
            try:
                if opcode == 0:
                    request = json.loads(payload[1:])
                    response = b"\x00" + json.dumps(self.server.control(request)).encode()
                    stop = request["op"] == "shutdown"
                else:
                    response = self.infer(payload)
                    self.server.track(opcode, started)
            except Exception as error:
                if opcode == 0:
                    response = b"\x00" + json.dumps({"error": str(error)}).encode()
                else:
                    response = b"\x01" + str(error).encode("utf-8", errors="replace")
            try:
                self.wfile.write(frame(response))
            except OSError:
                return
            if stop:
                self.server.shutdown()
                return

    def infer(self, payload):
        op, slot, count = REQUEST_HEADER.unpack_from(payload)
        worker = self.server.worker
        with worker.lock:
            loaded_slot = worker.slots[slot]
        model, _, cfg, *_ = loaded_slot
        reader = FrameReader(payload, REQUEST_HEADER.size,
                             policy_keys=worker.policy_cache and cacheable_policy(model, cfg, op))
        widths = cfg.dense_dim, cfg.tok_attr_dim, cfg.max_comp
        if op == 1 and count == 0:
            rows = [reader.state(*widths)]
            reader.actions(rows[0])
        elif op == 2 and count:
            rows = [reader.state(*widths) for _ in range(count)]
        elif op == 3 and count:
            rows = []
            for _ in range(count):
                row = reader.state(*widths)
                reader.actions(row)
                rows.append(row)
        elif op in (4, 5) and count:
            if not cfg.use_delta_head:
                raise ValueError("Checkpoint has no delta advantage head")
            if op == 5 and not cfg.use_clock_head:
                raise ValueError("Checkpoint has no clock head")
            rows = [[reader.state(*widths) for _ in range(count + 1)]]
        else:
            raise ValueError("Invalid inference opcode or count")
        if reader.offset != len(payload):
            raise ValueError("Trailing bytes in AutoStone request")
        if reader.policy_keys is None:
            results = worker.submit(loaded_slot, op, rows)
        else:
            results = worker.submit(loaded_slot, op, rows, policy_keys=reader.policy_keys)
        if op in (4, 5):
            return bytes([op]) + b"".join(array.astype("<f4", copy=False).tobytes() for array in results[0])
        if op == 1:
            value, logits = results[0]
            return struct.pack("<Bfi", 0, value, len(logits)) + logits.astype("<f4", copy=False).tobytes()
        if op == 3:
            response = bytearray(struct.pack("<Bi", 0, count))
            for value, logits in results:
                response.extend(struct.pack("<fi", value, len(logits)))
                response.extend(logits.astype("<f4", copy=False).tobytes())
            return response
        return struct.pack("<Bi", 0, count) + np.asarray(results, dtype="<f4").tobytes()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--ckpt0", type=Path, required=True)
    parser.add_argument("--ckpt1", type=Path)
    parser.add_argument("--device", default="cuda")
    parser.add_argument("--bf16", action="store_true")
    parser.add_argument("--compile", action="store_true")
    parser.add_argument("--fast-sampling", action="store_true",
                        help="Enable opportunistic batching and CUDA graphs for supported BF16 sampling inference.")
    parser.add_argument("--stable-sampling", action="store_true",
                        help="Use per-row deterministic CUDA BF16 inference shapes for opcodes 1, 2 and 3.")
    parser.add_argument("--fast-batch", type=int, choices=FAST_BATCH_CHOICES,
                        help=f"Batch row limit with --fast-sampling (default: {MAX_BATCH}).")
    parser.add_argument("--policy-cache", action="store_true",
                        help="Reuse exact no-history policy rows with --fast-sampling.")
    parser.add_argument("--static-weights", action="store_true",
                        help="Benchmark only: disallow reload and advertise the fixed history mode per slot.")
    tie_mode = parser.add_mutually_exclusive_group()
    tie_mode.add_argument("--bench-graph-ties", action="store_true",
                          help="Diagnostics only: skip eager tie retries with --fast-sampling. May change actions.")
    tie_mode.add_argument("--bench-audit-ties", action="store_true",
                          help="Compare graph and eager top-1 on tie fallback with --fast-sampling.")
    tie_mode.add_argument("--sim-graph", action="store_true",
                          help="Skip graph BF16 tie retries for no-history opcode 3 with --fast-sampling. "
                               "May change simulation choices.")
    parser.add_argument("--mask-eot-dead-features", action="store_true", default=None,
                        help="Enable end-of-turn masking on the initial slot 0 checkpoint.")
    parser.add_argument("--eot-mask-version", type=int, choices=(1, 2, 3), default=None,
                        help="Override the initial slot 0 end-of-turn mask version. Versions 2 and 3 enable masking.")
    args = parser.parse_args()
    if args.stable_sampling:
        try:
            validate_stable_options(args.device, args.bf16, args.compile, args.fast_sampling, args.policy_cache,
                                    args.sim_graph, args.bench_graph_ties, args.bench_audit_ties)
        except (ValueError, RuntimeError) as error:
            parser.error(str(error))
    if args.fast_batch is not None and not args.fast_sampling:
        parser.error("--fast-batch requires --fast-sampling")
    if (args.bench_graph_ties or args.bench_audit_ties) and not args.fast_sampling:
        parser.error("tie diagnostics require --fast-sampling")
    if args.policy_cache and not args.fast_sampling:
        parser.error("--policy-cache requires --fast-sampling")
    if args.sim_graph and not args.fast_sampling:
        parser.error("--sim-graph requires --fast-sampling")
    if args.sim_graph and args.policy_cache:
        parser.error("--sim-graph is mutually exclusive with --policy-cache")
    if args.bench_graph_ties:
        print("WARNING: --bench-graph-ties is for diagnostics only and may change actions.", file=sys.stderr)
    if args.sim_graph:
        print("WARNING: --sim-graph may change no-history simulation choices.", file=sys.stderr)
    torch.set_num_threads(1)
    worker = InferenceWorker(args.device, args.bf16, args.compile, fast_sampling=args.fast_sampling,
                             bench_graph_ties=args.bench_graph_ties, bench_audit_ties=args.bench_audit_ties,
                             policy_cache=args.policy_cache, sim_graph=args.sim_graph, fast_batch=args.fast_batch,
                             stable_sampling=args.stable_sampling)
    try:
        mask_override = True if args.eot_mask_version in (2, 3) else args.mask_eot_dead_features
        worker.reload(0, args.ckpt0, mask_eot_dead_features=mask_override,
                      eot_mask_version=args.eot_mask_version)
        if args.ckpt1:
            worker.reload(1, args.ckpt1)
        with AutoServer(("127.0.0.1", args.port), worker, static_weights=args.static_weights) as server:
            print(f"READY {server.server_address[1]}", flush=True)
            server.serve_forever()
    finally:
        worker.close()


if __name__ == "__main__":
    main()
