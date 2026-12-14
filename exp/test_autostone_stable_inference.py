import gc
import json
import os
import struct
from collections import Counter, defaultdict
from itertools import islice
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import numpy as np
import pytest
import torch

import autostone_fast_inference as fast
from autostone_gpu_server import Handler, InferenceWorker, SamplingRequest, unpack_slot
from test_autostone_fast_inference import CUDA_BF16, make_model, make_row
from train_autostone import EVENT_FIELDS, encode_events, encode_state, state_fields


RUN_ROOT = (Path(os.environ["AUTOSTONE_R11_ROOT"])
            if os.environ.get("AUTOSTONE_R11_ROOT") else Path("__unset_autostone_root__"))


@pytest.mark.parametrize("option", [
    {"fast_sampling": False}, {"device": "cpu"}, {"bf16": False}, {"compile_model": True},
    {"policy_cache": True}, {"sim_graph": True}, {"bench_graph_ties": True}, {"bench_audit_ties": True},
])
def test_stable_options(option):
    options = dict(device="cuda", bf16=True, compile_model=False, fast_sampling=True, stable_sampling=True)
    with pytest.raises(ValueError, match="--stable-sampling"):
        InferenceWorker(**(options | option))


def output_bytes(result, policy):
    if policy:
        value, logits = result
        return struct.pack("<f", value) + logits.astype("<f4", copy=False).tobytes()
    return struct.pack("<f", result)


def predict(mode, loaded, opcode, rows, stats=None):
    model, vocab, cfg, tag406, global_ids, eot_ids = unpack_slot(loaded)
    worker = SimpleNamespace(device=torch.device("cuda"), bf16=True, fast_sampling=mode != "eager",
                             stable_sampling=mode == "stable")
    with torch.inference_mode():
        return InferenceWorker.predict(worker, model, len(vocab), cfg, opcode, rows, tag406_id=tag406,
                                       global_strip_ids=global_ids, eot_strip_ids=eot_ids, sampling=stats)


@CUDA_BF16
def test_wide_rows_ties_and_capture_failure(monkeypatch):
    model = make_model("cuda")
    loaded = model, dict.fromkeys(range(16)), model.config, 0
    narrow = make_row(4, 1)
    wide = make_row(65, 2)
    tie = make_row(33, 2)
    tie["act_info"][1] = tie["act_info"][0]
    stats = Counter()
    real_tie_check = fast._needs_eager_policy
    monkeypatch.setattr(fast, "_needs_eager_policy",
                        lambda row, *args: row is tie or real_tie_check(row, *args))
    results = predict("stable", loaded, 3, [wide, narrow, tie, narrow], stats)
    assert stats["fallback_shape"] == stats["tie_rows"] == 1
    assert output_bytes(results[1], True) == output_bytes(results[3], True)
    for index, row in ((0, wide), (2, tie)):
        assert output_bytes(results[index], True) == output_bytes(predict("eager", loaded, 1, [row])[0], True)
    for count in (3, 17, 33):
        batch = [narrow] * (count - 1) + [tie]
        outputs = predict("stable", loaded, 3, batch)
        assert all(output_bytes(out, True) == output_bytes(results[1], True) for out in outputs[:-1])
        assert output_bytes(outputs[-1], True) == output_bytes(results[2], True)

    invalid = make_row(3, 1)
    invalid["act_info"][0, 1] = 4
    with pytest.raises(ValueError, match="[Pp]ointer"):
        predict("stable", loaded, 3, [invalid])

    invalid = make_row(3, 1)
    invalid["dense"][0] = np.nan
    with pytest.raises(ValueError, match="Nonfinite inference logit"):
        predict("stable", loaded, 3, [invalid])

    def fail_capture(*args):
        raise RuntimeError("not supported during capture")

    monkeypatch.setattr(fast._Graph, "capture", fail_capture)
    with pytest.raises(RuntimeError, match="Stable sampling CUDA graph unavailable"):
        predict("stable", loaded, 2, [make_row(2)])


def wire_row(row, *, omit_history=False):
    def field(name, dtype):
        return np.asarray(row[name], dtype=dtype).tobytes()

    def group(count, *fields):
        return struct.pack("<i", len(row[count])) + b"".join(field(*spec) for spec in fields)

    history = (struct.pack("<i", 0) if omit_history else
               group("ev_src", ("ev_src", "<i4"), ("ev_tgt", "<i4"), ("ev_meta", "u1"), ("ev_delta", "<f4")))
    return (field("dense", "<f4")
             + group("deck", ("deck", "<i4"), ("deck_counts", "<f4"))
             + group("played", ("played", "<i4"), ("played_counts", "<f4"))
             + group("tok_ids", ("tok_ids", "<i4"), ("tok_zone", "u1"), ("tok_slot", "u1"),
                     ("tok_attrs", "<f4"), ("tok_comp_ids", "<i4"), ("tok_comp_roles", "u1"))
             + history
             + group("act_info", ("act_info", "<i2"), ("act_ids", "<i4"), ("act_flags", "<f4")))


def policy_wire_results(payload):
    status, count = struct.unpack_from("<Bi", payload)
    assert status == 0
    offset = 5
    results = []
    for _ in range(count):
        actions, = struct.unpack_from("<i", payload, offset + 4)
        end = offset + 8 + 4 * actions
        results.append(payload[offset:end])
        offset = end
    assert offset == len(payload)
    return results


def real_rows(path, vocab, cfg):
    rows_by_opcode = {3: [], 2: []}
    fields = state_fields(cfg, False) | EVENT_FIELDS
    with path.open(encoding="utf-8-sig") as stream:
        for line in islice(stream, 12):
            game = json.loads(line)
            history = {seat: encode_events(game[f"EventsSeat{seat}"], vocab) for seat in (1, 2)}
            for opcode, name in ((3, "Steps"), (2, "EotSamples")):
                samples = game.get(name) or []
                if not samples:
                    continue
                for index in np.linspace(0, len(samples) - 1, min(len(samples), 16), dtype=int):
                    sample = samples[index]
                    row = encode_state(sample, vocab, actions=opcode == 3, config=cfg)
                    cursor = sample["EventCursor"]
                    start = max(0, cursor - 256)
                    events = history[sample["Seat"]]
                    assert 0 <= cursor <= len(events["ev_src"])
                    row.update({key: values[start:cursor] for key, values in events.items()})
                    for key, (dtype, tail) in fields.items():
                        if key in row:
                            row[key] = np.asarray(row[key], dtype=dtype).reshape(-1, *tail)
                    rows_by_opcode[opcode].append(row)
    return rows_by_opcode


def difference(reference, other, policy):
    assert len(reference) == len(other)
    max_value = max_policy = changed_top1 = changed_bits = scores = 0
    for left, right in zip(reference, other):
        changed_bits += output_bytes(left, policy) != output_bytes(right, policy)
        if policy:
            lv, lp = left
            rv, rp = right
            if len(lp):
                changed_top1 += np.argmax(lp) != np.argmax(rp)
                max_policy = max(max_policy, float(np.max(np.abs(lp - rp))))
                scores += len(lp)
        else:
            lv, rv = left, right
        max_value = max(max_value, abs(float(lv) - float(rv)))
    return dict(rows=len(reference), logits=scores, changed_bits=int(changed_bits), max_value=max_value,
                max_policy=max_policy, changed_top1=int(changed_top1))


class GatedStableWorker(InferenceWorker):
    def __init__(self):
        self.start_queue = Event()
        super().__init__("cuda", True, False, fast_sampling=True, fast_batch=32, stable_sampling=True)

    def run_fast(self):
        self.start_queue.wait(timeout=120)
        super().run_fast()


@CUDA_BF16
@pytest.mark.parametrize(("name", "history_mode"), [("r10b-reg-mono-18k", "none"), ("r5-3722", "full")])
def test_real_cuda_stability(name, history_mode):
    checkpoint = RUN_ROOT / "r2-train" / name / "best.pt"
    games = RUN_ROOT / "r11-speed" / "clientbaseline" / "games.jsonl"
    if not checkpoint.is_file() or not games.is_file():
        pytest.skip("Set AUTOSTONE_R11_ROOT to the optional R11 fixture directory")
    worker = GatedStableWorker()
    try:
        vocab = worker.reload(0, checkpoint)
        loaded = worker.slots[0]
        model, _, cfg, *_ = loaded
        assert cfg.history_mode == history_mode
        jobs = real_rows(games, vocab, cfg)
        # Start with a queued mix. A 32-row worker limit splits the value
        # request and leaves a tail for the following requests to fill.
        requests = [SamplingRequest(loaded, 2, jobs[2]),
                    SamplingRequest(loaded, 1, jobs[3][:1]),
                    SamplingRequest(loaded, 3, jobs[3][1:])]
        for request in requests:
            worker.queue.put(request)
        worker.start_queue.set()
        queued = {2: requests[0].future.result(timeout=120),
                  3: requests[1].future.result(timeout=120) + requests[2].future.result(timeout=120)}
        assert worker.sampling_stats()[3]["mixed_policy_batches"] == 1

        handler = object.__new__(Handler)
        handler.server = SimpleNamespace(worker=worker)
        for opcode, rows in jobs.items():
            assert len(rows) >= 32
            policy = opcode == 3
            single_op = 1 if policy else 2
            stable_single = [worker.submit(loaded, single_op, [row])[0] for row in rows]
            stable_reversed = worker.submit(loaded, opcode, rows[::-1])[::-1]
            buckets = defaultdict(list)
            for index, row in enumerate(rows):
                buckets[fast._stable_shape(row, policy, cfg)].append(index)
            assert len(buckets) >= 2
            for result in (queued[opcode], stable_reversed):
                assert difference(stable_single, result, policy)["changed_bits"] == 0
            lanes = 0
            for shape, indices in buckets.items():
                if shape is None or len(indices) < 2:
                    continue
                target, *peers = indices
                capacity = shape[0]
                batch = [rows[peers[i % len(peers)]] for i in range(capacity - 1)]
                expected = output_bytes(stable_single[target], policy)
                for lane in range(capacity):
                    outputs = worker.submit(loaded, opcode, batch[:lane] + [rows[target]] + batch[lane:])
                    assert output_bytes(outputs[lane], policy) == expected
                    lanes += 1
            assert lanes

            comparisons = {
                "stable_queue": difference(stable_single, queued[opcode], policy),
                "stable_reverse": difference(stable_single, stable_reversed, policy),
            }
            for mode in ("eager", "fast"):
                single = [predict(mode, loaded, single_op, [row])[0] for row in rows]
                batch = predict(mode, loaded, opcode, rows[::-1])[::-1]
                comparisons[f"{mode}_grouping"] = difference(single, batch, policy)
                comparisons[f"stable_vs_{mode}_single"] = difference(single, stable_single, policy)
                comparisons[f"stable_vs_{mode}_batch"] = difference(batch, stable_reversed, policy)
                shaped_stats = Counter()
                shaped = []
                reversed_rows = rows[::-1]
                for start in range(0, len(rows), 4):
                    shaped.extend(predict(mode, loaded, opcode, reversed_rows[start:start + 4], shaped_stats))
                shaped.reverse()
                comparisons[f"{mode}_small_batches"] = difference(single, shaped, policy)
                comparisons[f"{mode}_small_batches"]["graph_rows"] = shaped_stats["graph_rows"]
            print(name, opcode, "buckets", {shape: len(indices) for shape, indices in buckets.items()},
                  "lanes_checked", lanes, json.dumps(comparisons, sort_keys=True))

            if policy:
                encoded = [wire_row(row, omit_history=history_mode == "none") for row in rows]
                # Seed a client-side response cache with opcode 3. Make a
                # partially cached/reordered call, then compare exact wire bytes.
                response = handler.infer(struct.pack("<BBH", 3, 0, len(rows)) + b"".join(encoded))
                wire = policy_wire_results(response)
                cache = {encoded[i]: wire[i] for i in range(0, len(rows), 2)}
                misses = [data for data in encoded[::-1] if data not in cache]
                response = handler.infer(struct.pack("<BBH", 3, 0, len(misses)) + b"".join(misses))
                cache.update(zip(misses, policy_wire_results(response)))
                for i, (data, row) in enumerate(zip(encoded, rows)):
                    response = handler.infer(struct.pack("<BBH", 1, 0, 0) + wire_row(row))
                    assert response[1:] == cache[data] == wire[i]

        with fast._CUDA_LOCK:
            cache = fast._STABLE_CACHE.pop(model)
            assert len(cache.graphs) >= 4
            assert {graph.graph.pool() for graph in cache.graphs.values()} == {cache.pool}
            del cache
        gc.collect()
        # Change the first serving opcode, capture order, peer rows and positions.
        for opcode, rows in reversed(tuple(jobs.items())):
            cold = worker.submit(loaded, opcode, rows[::-1])[::-1]
            assert difference(queued[opcode], cold, opcode == 3)["changed_bits"] == 0
    finally:
        worker.start_queue.set()
        worker.close()
