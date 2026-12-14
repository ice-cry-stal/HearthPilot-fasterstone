from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import gc
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import weakref

import numpy as np
import pytest
import torch

import autostone_fast_inference as fast
from autostone_gpu_server import InferenceWorker
from train_autostone import AutoConfig, AutoStoneNet, eot_mask_tag_ids, pack_history, pack_states, save_checkpoint


CFG = AutoConfig(
    sem_dim=32, emb_dim=32, d_model=32, n_heads=4, ffn_dim=64,
    history_layers=1, state_layers=1, policy_hidden=32, value_hidden=32,
    history_mode="none", mask_eot_dead_features=True,
)
VOCAB_SIZE = 16
CUDA_BF16 = pytest.mark.skipif(
    not torch.cuda.is_available() or torch.cuda.get_device_capability()[0] < 8,
    reason="CUDA BF16 device required",
)


def make_row(tokens, actions=None, *, eot=False):
    dense = np.linspace(-1, 1, CFG.dense_dim, dtype=np.float32)
    ids = np.arange(tokens, dtype=np.int32) % VOCAB_SIZE + 1
    zones = np.resize(np.array([6, 6, 1], dtype=np.uint8), tokens)
    row = dict(
        dense=dense, deck=np.array([2, 3], dtype=np.int32),
        deck_counts=np.array([1, 2], dtype=np.float32),
        played=np.array([4], dtype=np.int32), played_counts=np.array([2], dtype=np.float32),
        tok_ids=ids, tok_zone=zones, tok_slot=np.arange(tokens, dtype=np.uint8),
        tok_attrs=np.full((tokens, CFG.tok_attr_dim), .75, dtype=np.float32),
        tok_comp_ids=np.tile([4, 0, 0, 0, 0, 0], (tokens, 1)).astype(np.int32),
        tok_comp_roles=np.zeros((tokens, CFG.max_comp), dtype=np.uint8),
        ev_src=np.array([3], dtype=np.int32), ev_tgt=np.array([4], dtype=np.int32),
        ev_meta=np.array([[6 if eot else 3, 1, 0, 3, 2]], dtype=np.uint8),
        ev_delta=np.zeros((1, 6), dtype=np.float32),
    )
    if actions is not None:
        info = np.zeros((actions, 5), dtype=np.int16)
        info[:, 0] = np.arange(actions) % 12
        info[:, 1] = min(tokens, 2)
        info[:, 2] = -1
        row.update(act_info=info, act_ids=np.full((actions, 2), 5, dtype=np.int32),
                   act_flags=np.full((actions, 4), .25, dtype=np.float32))
    return row


def make_model(device, config=CFG):
    gen = torch.Generator().manual_seed(123)
    semantic = torch.randn((VOCAB_SIZE + 1, CFG.sem_dim), generator=gen)
    semantic[0].zero_()
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(123)
        return AutoStoneNet(VOCAB_SIZE + 1, config, semantic.numpy()).eval().to(device)


def predict(model, opcode, rows, *, device="cuda", bf16=True):
    return fast.predict_fast(model, VOCAB_SIZE, model.config, opcode, rows, 1, device=device, bf16=bf16)


def eager(model, opcode, rows):
    worker = SimpleNamespace(device=torch.device("cuda"), bf16=True, fast_sampling=False)
    with torch.inference_mode():
        return InferenceWorker.predict(worker, model, VOCAB_SIZE, model.config, opcode, rows, tag406_id=1)


def assert_outputs(actual, expected, opcode):
    assert actual is not NotImplemented
    if opcode == 2:
        assert actual.dtype == np.float32
        np.testing.assert_allclose(actual, expected, rtol=.025, atol=.008)
    else:
        assert isinstance(actual, list)
        assert len(actual) == len(expected)
        for (value, policy), (expected_value, expected_policy) in zip(actual, expected):
            assert policy.dtype == np.float32
            np.testing.assert_allclose(value, expected_value, rtol=.025, atol=.008)
            np.testing.assert_allclose(policy, expected_policy, rtol=.025, atol=.008)


V2_CFG = replace(CFG, eot_mask_version=2, use_delta_head=True, delta_arch=2)
V2_TAGS = dict(tag406_id=3, global_strip_ids=frozenset({1, 2}), eot_strip_ids=frozenset({1, 2, 3, 4}))
V3_CFG = replace(V2_CFG, eot_mask_version=3, use_clock_head=True)
V3_TAGS = dict(tag406_id=3, global_strip_ids=frozenset({1, 2, 5, 6}), eot_strip_ids=frozenset(range(1, 7)))
NO_TAGS = dict(tag406_id=0, global_strip_ids=frozenset(), eot_strip_ids=frozenset())


def v2_rows():
    policy = make_row(8, 3)
    policy["tok_zone"][:] = [6, 7, 6, 7, 1, 3, 6, 8]
    policy["tok_slot"][:] = [0, 0, 1, 1, 0, 0, 2, 0]
    policy["act_info"][:, 1:3] = [[1, 8], [8, 2], [7, -1]]
    mid, opp, eot = (make_row(8, eot=own_eot) for own_eot in (False, True, True))
    opp["ev_meta"][-1, 1] = 0
    for row in (mid, opp, eot):
        for key in ("tok_zone", "tok_slot"):
            row[key][:] = policy[key]
    return policy, mid, opp, eot


def expected_v2(row, *, eot=False, policy=False):
    keep = [4, 5, 6, 7] if eot else [2, 3, 4, 5, 6, 7]
    result = row.copy()
    for key in ("tok_ids", "tok_slot", "tok_zone", "tok_attrs", "tok_comp_ids", "tok_comp_roles"):
        result[key] = row[key][keep]
    result["tok_slot"][:] = [0, 0, 0, 0] if eot else [0, 0, 0, 0, 1, 0]
    if eot:
        result["dense"] = row["dense"].copy()
        result["dense"][[76, 107]] = 0
        result["tok_attrs"][0, 11] = result["tok_attrs"][1, 2] = result["tok_attrs"][2, 9] = 0
    if policy:
        result["act_info"] = row["act_info"].copy()
        result["act_info"][:, 1:3] = [[-1, 6], [6, -1], [5, -1]]
    return result


def v3_rows():
    policy = make_row(13, 3)
    mid, opp, eot = (make_row(13, eot=own_eot) for own_eot in (False, True, True))
    opp["ev_meta"][-1, 1] = 0
    for row in (policy, mid, opp, eot):
        row["tok_zone"][:] = [6, 7, 6, 7, 6, 7, 1, 3, 6, 6, 8, 4, 7]
        row["tok_attrs"][9, 3] = 1  # Location.
    policy["act_info"][:, 1:3] = [[1, 13], [13, 6], [8, -1]]
    return policy, mid, opp, eot


def expected_v3(row, *, eot=False, policy=False, has_ids=True):
    if not has_ids:
        keep = list(range(13))
    elif eot:
        keep = list(range(6, 13))
    else:
        keep = [2, 3, *range(6, 13)]
    result = row.copy()
    for key in ("tok_ids", "tok_slot", "tok_zone", "tok_attrs", "tok_comp_ids", "tok_comp_roles"):
        result[key] = row[key][keep]
    zones = result["tok_zone"]
    result["tok_slot"][np.isin(zones, (3, 6, 7))] = 0
    result["tok_attrs"][keep.index(7), 9] = 0
    if eot:
        result["dense"] = row["dense"].copy()
        result["dense"][[76, 107]] = 0
        result["tok_attrs"][keep.index(6), 11] = result["tok_attrs"][keep.index(7), 2] = 0
        own_effects = np.isin(keep, (0, 2, 4, 8))
        result["tok_attrs"][own_effects, 9] = 0
    if policy and has_ids:
        result["act_info"] = row["act_info"].copy()
        result["act_info"][:, 1:3] = [[-1, 9], [9, -1], [4, -1]]
    return result


class VersionedFastInferenceTests(unittest.TestCase):
    def test_v1_value_slot_validation_only_runs_after_masking(self):
        row = make_row(3)
        row["tok_slot"] = np.array([0, 1, -1], dtype=np.int16)
        self.assertIs(fast.prepare_value_rows([row], CFG, 1)[0], row)
        row["ev_meta"][-1, 0] = 6
        with self.assertRaisesRegex(ValueError, "entity slot"):
            fast.prepare_value_rows([row], CFG, 1)

    def test_prepare_rows_and_post_strip_validation(self):
        policy, mid, opp, eot = v2_rows()
        rows = [policy]
        self.assertIs(fast.prepare_policy_rows(rows, V2_CFG), rows)
        clean_policy = fast.prepare_policy_rows(rows, V2_CFG, V2_TAGS["global_strip_ids"])[0]
        actual = [clean_policy, *fast.prepare_value_rows([mid, opp, eot], V2_CFG, **V2_TAGS)]
        expected = [expected_v2(policy, policy=True), expected_v2(mid), expected_v2(opp), expected_v2(eot, eot=True)]
        for a, b in zip(actual, expected):
            for key in b:
                np.testing.assert_array_equal(a[key], b[key], err_msg=key)

        invalid = dict(policy, act_info=policy["act_info"].copy())
        invalid["act_info"][0, 2] = 9
        with self.assertRaisesRegex(ValueError, "action entity pointer"):
            fast.prepare_policy_rows([invalid], V2_CFG, V2_TAGS["global_strip_ids"])
        invalid = dict(mid, tok_slot=mid["tok_slot"].astype(np.int16))
        invalid["tok_slot"][-1] = -1
        with self.assertRaisesRegex(ValueError, "entity slot"):
            fast.prepare_value_rows([invalid], V2_CFG, **V2_TAGS)
        invalid.update(act_info=policy["act_info"])
        with self.assertRaisesRegex(ValueError, "entity slot"):
            fast.prepare_policy_rows([invalid], V2_CFG, V2_TAGS["global_strip_ids"])

    def test_eager_and_fast_worker_preprocess_all_opcodes(self):
        model = make_model("cpu", V2_CFG)
        policy, mid, opp, eot = v2_rows()
        queries = [(1, [policy], [expected_v2(policy, policy=True)]),
                   (2, [mid, opp, eot], [expected_v2(mid), expected_v2(opp), expected_v2(eot, eot=True)]),
                   (3, [policy, policy], [expected_v2(policy, policy=True)] * 2),
                   (4, [[mid, eot, opp]], [[expected_v2(mid), expected_v2(eot, eot=True),
                                           expected_v2(opp, eot=True)]])]
        eager_worker = InferenceWorker("cpu", False, False)
        fast_worker = InferenceWorker("cpu", False, False, fast_sampling=True)
        self.addCleanup(eager_worker.close)
        self.addCleanup(fast_worker.close)
        vocab = {str(i): i for i in range(1, VOCAB_SIZE + 1)}
        slot = (model, vocab, V2_CFG, *V2_TAGS.values())
        no_mask = replace(V2_CFG, eot_mask_version=1, mask_eot_dead_features=False)
        with patch.object(fast, "predict_fast_batch", wraps=fast.predict_fast_batch) as graph:
            for opcode, raw, clean in queries:
                expected = eager_worker.predict(model, VOCAB_SIZE, no_mask, opcode, clean)
                for worker in (eager_worker, fast_worker):
                    with self.subTest(opcode=opcode, fast=worker.fast_sampling):
                        actual = worker.submit(slot, opcode, raw)
                        if opcode == 2:
                            np.testing.assert_array_equal(actual, expected)
                        else:
                            for actual_pair, expected_pair in zip(actual, expected):
                                for a, b in zip(actual_pair, expected_pair):
                                    np.testing.assert_array_equal(a, b)
        self.assertEqual([call.args[3] for call in graph.call_args_list], [1, 2, 3])


@pytest.mark.parametrize("has_ids", [True, False])
def test_v3_eager_and_fast_workers_match_canonical_rows(has_ids):
    model = make_model("cpu", V3_CFG)
    policy, mid, opp, eot = v3_rows()
    rows = (policy, mid, opp, eot)
    snapshots = [{key: values.copy() for key, values in row.items()} for row in rows]
    for row in rows:
        for values in row.values():
            values.setflags(write=False)
    tags = V3_TAGS if has_ids else NO_TAGS
    clean_policy, clean_mid, clean_opp, clean_eot = (
        expected_v3(row, policy=i == 0, eot=i == 3, has_ids=has_ids) for i, row in enumerate(rows))
    actual = [*fast.prepare_policy_rows([policy], V3_CFG, tags["global_strip_ids"]),
              *fast.prepare_value_rows([mid, opp, eot], V3_CFG, **tags)]
    for row, reference in zip(actual, (clean_policy, clean_mid, clean_opp, clean_eot)):
        for key in row:
            np.testing.assert_array_equal(row[key], reference[key], err_msg=key)

    group = [mid, eot, opp]
    clean_group = [clean_mid, clean_eot, expected_v3(opp, eot=True, has_ids=has_ids)]
    eager_worker = InferenceWorker("cpu", False, False)
    fast_worker = InferenceWorker("cpu", False, False, fast_sampling=True)
    vocab = {str(i): i for i in range(1, VOCAB_SIZE + 1)}
    slot = (model, vocab, V3_CFG, *tags.values())
    unmasked = replace(V3_CFG, eot_mask_version=1, mask_eot_dead_features=False)
    try:
        for opcode, raw, clean in ((1, [policy], [clean_policy]), (2, [mid, opp, eot],
                                                                 [clean_mid, clean_opp, clean_eot]),
                                   (3, [policy, clean_policy], [clean_policy] * 2),
                                   (4, [group], [clean_group]), (5, [group], [clean_group])):
            expected = eager_worker.predict(model, VOCAB_SIZE, unmasked, opcode, clean)
            for worker in (eager_worker, fast_worker):
                result = worker.submit(slot, opcode, raw)
                if opcode == 2:
                    np.testing.assert_array_equal(result, expected)
                    np.testing.assert_array_equal(result, worker.submit(slot, opcode, [mid, opp, clean_eot]))
                else:
                    for actual_group, expected_group in zip(result, expected):
                        for a, b in zip(actual_group, expected_group):
                            np.testing.assert_array_equal(a, b)
    finally:
        eager_worker.close()
        fast_worker.close()
    for row, before in zip(rows, snapshots):
        for key in row:
            np.testing.assert_array_equal(row[key], before[key], err_msg=key)


def test_v3_eager_value_ignores_hand_aura_and_spell_counter_changes():
    model = make_model("cpu", V3_CFG)
    spell_tags = {"GLOBAL_SPELLS_PLAYED": 5, "GLOBAL_SPELL_SCHOOLS": 6}
    global_ids, eot_ids = eot_mask_tag_ids(spell_tags, V3_CFG)
    worker = InferenceWorker("cpu", False, False)
    try:
        for context, own_eot in (("mid-turn", False), ("own EOT", True)):
            base = make_row(4, eot=own_eot)
            base["tok_zone"][:] = [3, 3, 6, 6]
            base["tok_attrs"][2:, 0] = 0
            base["tok_attrs"][:2, 9] = [.2, .4]

            hand_slots = base["tok_slot"].copy()
            hand_slots[[0, 1]] = hand_slots[[1, 0]]
            hand_attrs = base["tok_attrs"].copy()
            hand_attrs[[0, 1], 9] = hand_attrs[[1, 0], 9]
            aura_slots = base["tok_slot"].copy()
            aura_slots[[2, 3]] = aura_slots[[3, 2]]
            variants = {
                "hand slots": dict(base, tok_slot=hand_slots),
                "hand attrs[9]": dict(base, tok_attrs=hand_attrs),
                "aura slots": dict(base, tok_slot=aura_slots),
            }
            for tag, tag_id in spell_tags.items():
                variant = base.copy()
                for key, values in base.items():
                    if key.startswith("tok_"):
                        variant[key] = np.concatenate((values, values[-1:]))
                variant["tok_ids"][-1] = tag_id
                variants[tag] = variant

            with torch.inference_mode():
                logits = worker.predict(model, VOCAB_SIZE, V3_CFG, 2, [base, *variants.values()],
                                        global_strip_ids=global_ids, eot_strip_ids=eot_ids)
            for name, logit in zip(variants, logits[1:]):
                np.testing.assert_array_equal(logit, logits[0], err_msg=f"{context}: {name}")
    finally:
        worker.close()


def test_v3_policy_cache_scopes_results_to_encoding():
    model = make_model("cpu", V3_CFG)
    policy, *_ = v3_rows()
    configs = [replace(V3_CFG, eot_mask_version=2), V3_CFG]
    vocab = {str(i): i for i in range(1, VOCAB_SIZE + 1)}
    worker = InferenceWorker("cpu", False, False, fast_sampling=True, policy_cache=True)
    try:
        results = []
        for cfg in configs:
            slot = (model, vocab, cfg, *NO_TAGS.values())
            expected = worker.submit(slot, 3, [policy])
            for _ in range(2):
                actual = worker.submit(slot, 3, [policy], policy_keys=[(b"same row",)])
                np.testing.assert_array_equal(actual[0][0], expected[0][0])
                np.testing.assert_array_equal(actual[0][1], expected[0][1])
            results.append(expected[0][0])
        assert results[0] != results[1]
        assert worker.sampling_stats(detailed=True)[3]["policy_cache_hits"] == 2
    finally:
        worker.close()


def test_v3_eot_uses_global_ids_without_explicit_eot_ids():
    _, _, _, eot = v3_rows()
    global_ids = V3_TAGS["global_strip_ids"]
    expected = [4, *range(7, 14)]
    row = fast.prepare_value_rows([eot], V3_CFG, V3_TAGS["tag406_id"], global_strip_ids=global_ids)[0]
    np.testing.assert_array_equal(row["tok_ids"], expected)
    row = fast.prepare_value_rows([eot], V3_CFG, global_strip_ids=global_ids, eot_strip_ids=frozenset())[0]
    np.testing.assert_array_equal(row["tok_ids"], [3, *expected])


def test_legacy_backend_accepts_loaded_v1_slot(tmp_path):
    path = tmp_path / "v1.pt"
    vocab = {"TAG_406": 1, **{str(i): i for i in range(2, VOCAB_SIZE + 1)}}
    save_checkpoint(path, make_model("cpu"), vocab)
    row = make_row(3, eot=True)

    def legacy_predict(model, vocab_size, cfg, opcode, rows, tag406_id=0, *, device, bf16):
        assert opcode == 2 and tag406_id == 1
        assert rows[0] is row
        return [0.25]

    worker = InferenceWorker("cpu", False, False, fast_sampling=True)
    try:
        worker.reload(0, path)
        assert worker.slots[0][5] == frozenset({1})
        with patch.dict("sys.modules", {"autostone_fast_inference": SimpleNamespace(predict_fast=legacy_predict)}):
            assert worker.submit(worker.slots[0], 2, [row]) == [0.25]
    finally:
        worker.close()


@CUDA_BF16
def test_v2_cuda_graph_matches_eager_on_supported_opcodes(monkeypatch):
    monkeypatch.setattr(fast, "_near_policy_tie", lambda logits, full_history=False: False)
    model = make_model("cuda", V2_CFG)
    worker = SimpleNamespace(device=torch.device("cuda"), bf16=True, fast_sampling=True)
    eager_worker = SimpleNamespace(device=worker.device, bf16=True, fast_sampling=False)
    policy, mid, opp, eot = v2_rows()
    for opcode, rows in ((1, [policy]), (2, [mid, opp, eot]), (3, [policy, policy]), (4, [[mid, eot, opp]])):
        expected = InferenceWorker.predict(eager_worker, model, VOCAB_SIZE, V2_CFG, opcode, rows, **V2_TAGS)
        actual = InferenceWorker.predict(worker, model, VOCAB_SIZE, V2_CFG, opcode, rows, **V2_TAGS)
        standalone = fast.predict_fast(model, VOCAB_SIZE, V2_CFG, opcode, rows,
                                       device="cuda", bf16=True, **V2_TAGS)
        if opcode == 4:
            assert standalone is NotImplemented
            for a, b in zip(actual[0], expected[0]):
                np.testing.assert_array_equal(a, b)
        else:
            assert_outputs(actual, expected, opcode)
            assert_outputs(standalone, expected, opcode)


@CUDA_BF16
@pytest.mark.parametrize("has_ids", [True, False])
def test_v3_cuda_graph_replays_with_eager_parity(monkeypatch, has_ids):
    monkeypatch.setattr(fast, "_near_policy_tie", lambda logits, full_history=False: False)
    model = make_model("cuda", V3_CFG)
    policy, mid, opp, eot = v3_rows()
    tags = V3_TAGS if has_ids else NO_TAGS
    vocab = {str(i): i for i in range(1, VOCAB_SIZE + 1)}
    slot = (model, vocab, V3_CFG, *tags.values())
    eager_worker = InferenceWorker("cuda", True, False)
    graph_worker = InferenceWorker("cuda", True, False, fast_sampling=True)
    try:
        for opcode, rows in ((1, [policy]), (2, [mid, opp, eot]), (3, [policy] * 2)):
            expected = eager_worker.submit(slot, opcode, rows)
            graph_worker.sampling_stats(reset=True)
            for _ in range(2):
                actual = graph_worker.submit(slot, opcode, rows)
                assert_outputs(np.asarray(actual) if opcode == 2 else actual, expected, opcode)
            # No-history opcodes 1 and 3 share the graph backend.
            details = graph_worker.sampling_stats(detailed=True)
            stats = next(iter(details.values()))
            assert stats["graph_batches"] == 2 and stats["eager_batches"] == 0, details
            assert stats["cache_hits"] >= 1 and stats["replay_ms"] > 0, details
            standalone = fast.predict_fast(model, VOCAB_SIZE, V3_CFG, opcode, rows,
                                           device="cuda", bf16=True, **tags)
            assert_outputs(standalone, expected, opcode)
    finally:
        eager_worker.close()
        graph_worker.close()


def test_unsupported_paths_fall_back():
    model = make_model("cpu")
    assert predict(model, 2, [], device="cpu") is NotImplemented
    assert predict(model, 4, [make_row(2)]) is NotImplemented
    assert predict(model, 2, [make_row(2)], bf16=False) is NotImplemented
    assert fast.predict_fast(model, VOCAB_SIZE, replace(CFG, history_mode="full"), 2,
                             [make_row(2)], device="cuda", bf16=True) is NotImplemented


def test_fixed_shape_buckets_and_eager_extremes():
    assert [fast._shape([make_row(5, 7)] * n, True)[0] for n in (1, 5, 17, 33, 65)] == [4, 16, 32, 64, 128]
    assert fast._shape([make_row(0, 0)], True) == fast._shape([make_row(32, 32)], True) == (4, 32, 32, 32)
    assert fast._shape([make_row(33, 33)], True) == (4, 32, 64, 64)
    assert fast._shape([make_row(16)], False) == (4, 32, 32, 0)
    assert fast._shape([make_row(16)] * 65, False) is None
    assert fast._shape([make_row(33, 33)] * 65, True) is None
    assert fast._shape([make_row(4, 3)] * 129, True) is None
    assert fast._shape([make_row(65, 1)], True) is None
    assert fast._shape([make_row(4, 65)], True) is None
    row = make_row(4, 3)
    row["played"] = np.ones(33, dtype=np.int32)
    assert fast._shape([row], True) is None


def with_history(row, length):
    events = np.arange(length, dtype=np.int32)
    return dict(row, ev_src=events % VOCAB_SIZE + 1, ev_tgt=(events + 3) % VOCAB_SIZE + 1,
                ev_meta=np.stack((events % 16, events % 2, events % 7, events % 16, events % 64), axis=1),
                ev_delta=np.broadcast_to((events % 9).astype(np.float32)[:, None], (length, 6)).copy())


@pytest.mark.parametrize("device", ["cpu", pytest.param("cuda", marks=CUDA_BF16)])
@pytest.mark.parametrize("full", [False, True])
def test_exact_eager_pack_matches_original(device, full, monkeypatch):
    cfg = replace(CFG, history_mode="full" if full else "none", max_events=5)
    rows = [with_history(make_row(3, 3), 9), with_history(make_row(0, 0), 0)] if full else [make_row(0)]
    if full:
        # The individual fields need not share a padded width in the eager packer.
        for key in ("deck_counts", "act_ids", "tok_comp_roles", "ev_delta"):
            rows[0][key] = rows[0][key][:-1]
        rows[0]["tok_attrs"] = rows[0]["tok_attrs"][::2]
    histories = [{key: row[key][-cfg.max_events:] if full else row[key][:0]
                  for key in fast.EVENT_FIELDS} for row in rows]
    expected = pack_states(rows, "cpu", config=cfg) | pack_history(histories, "cpu")
    calls = []
    original_to = torch.Tensor.to

    def record_to(tensor, dest):
        calls.append((tensor.device.type, tensor.dtype, tensor.ndim, dest))
        return original_to(tensor, dest)

    with monkeypatch.context() as m:
        m.setattr(torch.Tensor, "to", record_to)
        actual = fast.pack_eager_batch(rows, histories, device, cfg)
    assert calls == [("cpu", torch.uint8, 1, device)]
    assert actual.keys() == expected.keys()
    assert len({tensor.untyped_storage().data_ptr() for tensor in actual.values()}) == 1
    for key, tensor in actual.items():
        assert tensor.device.type == device
        assert tensor.is_contiguous()
        assert tensor.data_ptr() % tensor.element_size() == 0
        torch.testing.assert_close(tensor.cpu(), expected[key], rtol=0, atol=0)


@CUDA_BF16
@pytest.mark.parametrize(("history_mode", "tie"), [("none", False), ("none", True),
                                                  ("full", False), ("full", True)])
def test_exact_eager_fallback_matches_original(history_mode, tie, monkeypatch):
    cfg = replace(CFG, history_mode=history_mode, max_events=5)
    model = make_model("cuda", cfg)
    worker = SimpleNamespace(device=torch.device("cuda"), bf16=True, fast_sampling=True)
    rows = [with_history(make_row(5, 0), 0), with_history(make_row(3, 2), 9)]
    retry_subset = history_mode == "none" and tie
    eager_rows = rows[1:] if retry_subset else rows
    expected = eager(model, 3, eager_rows)
    graph_result = [(np.float32(1), np.empty(0, dtype=np.float32)), expected[-1]]
    if retry_subset:
        expected = graph_result[:1] + expected
    monkeypatch.setattr(fast, "predict_fast_batch", lambda *a, **kw: (graph_result.copy(), [1])
                        if tie else NotImplemented)
    original_pack = fast.pack_eager_batch
    packed = []

    def record_pack(pack_rows, histories, device, config):
        assert len(pack_rows) == len(eager_rows)
        assert all(row is expected_row for row, expected_row in zip(pack_rows, eager_rows))
        for row, history in zip(pack_rows, histories):
            for key in fast.EVENT_FIELDS:
                expected_history = row[key][-cfg.max_events:] if history_mode == "full" else row[key][:0]
                np.testing.assert_array_equal(history[key], expected_history)
        packed.append(True)
        return original_pack(pack_rows, histories, device, config)

    monkeypatch.setattr(fast, "pack_eager_batch", record_pack)
    stats = Counter()
    actual = InferenceWorker.predict(worker, model, VOCAB_SIZE, cfg, 3, rows, sampling=stats)
    assert packed == [True]
    assert stats["tie_rows"] == int(tie)
    assert stats["eager_rows"] == len(eager_rows)
    assert 0 < stats["eager_pack_ms"] <= stats["eager_ms"]
    assert len(actual) == len(expected)
    for (value, policy), (expected_value, expected_policy) in zip(actual, expected):
        assert value == expected_value
        np.testing.assert_array_equal(policy, expected_policy)

    if not tie:
        monkeypatch.delattr(fast, "pack_eager_batch")
        legacy = InferenceWorker.predict(worker, model, VOCAB_SIZE, cfg, 3, rows)
        for (value, policy), (expected_value, expected_policy) in zip(legacy, expected):
            assert value == expected_value
            np.testing.assert_array_equal(policy, expected_policy)


def test_full_history_graph_shape_limits():
    short = with_history(make_row(8, 1), 21)
    long = with_history(make_row(8, 1), 290)
    assert fast._shape([short], True, 256) == (1, 32, 64, 64, 32)
    assert fast._shape([short] * 5, True, 256) == (16, 32, 64, 64, 32)
    assert fast._shape([long] * 4, True, 256) == (4, 32, 64, 64, 256)
    assert fast._shape([long] * 5, True, 256) is None
    assert fast._shape([short] * 17, True, 256) is None
    assert fast._shape([long] * 32, False, 256) == (32, 32, 64, 0, 256)
    assert fast._shape([long] * 33, False, 256) is None


@CUDA_BF16
def test_full_history_graph_truncation_padding_and_reuse():
    cfg = replace(CFG, history_mode="full", max_events=40)
    model = make_model("cuda", cfg)
    short = with_history(make_row(6, 1), 3)
    long = with_history(make_row(7, 1), 48)
    empty = with_history(make_row(3, 0), 0)
    rows = [empty, long, short]
    assert_outputs(predict(model, 3, rows), eager(model, 3, rows), 3)

    cache = fast._CACHE[model]
    graph = next(iter(cache.graphs.values()))
    assert graph.event_lengths.tolist() == [0, 40, 3, 0]
    for key in fast.EVENT_FIELDS:
        np.testing.assert_array_equal(graph.views[key][1], long[key][-40:])
        np.testing.assert_array_equal(graph.views[key][2, :3], short[key])
        assert not graph.views[key][2, 3:].any()

    stats = Counter()
    rows = [long, empty]
    with torch.inference_mode():
        for _ in range(3):
            output, retry = fast.predict_fast_batch(model, VOCAB_SIZE, cfg, 3, rows, device="cuda",
                                                    bf16=True, stats=stats)
            assert not retry
            assert_outputs(output, eager(model, 3, rows), 3)
    assert stats["cache_hits"] == 3 and stats["captures"] == stats["cache_evictions"] == 0
    assert graph.event_lengths.tolist() == [40, 0, 0, 0]
    assert_outputs(predict(model, 2, [with_history(make_row(5, eot=True), 0)]),
                   eager(model, 2, [with_history(make_row(5, eot=True), 0)]), 2)


@pytest.mark.parametrize(("key", "index", "value", "message"), [
    ("ev_src", 0, VOCAB_SIZE + 1, "Card ID"),
    ("tok_comp_ids", (0, 0), -1, "Card ID"),
    ("ev_meta", (0, 4), 64, "event metadata"),
    ("tok_zone", 0, 9, "entity zone"),
    ("tok_comp_roles", (0, 0), 8, "component role"),
    ("act_info", (0, 0), 12, "action type"),
    ("act_info", (0, 1), 3, "entity pointer"),
])
def test_validation_includes_discarded_history(key, index, value, message):
    row = make_row(2, 1)
    row[key][index] = value
    with pytest.raises(ValueError, match=message):
        fast._validate([row], CFG, VOCAB_SIZE, True, 256)


@CUDA_BF16
def test_eager_parity_variable_shapes_empty_actions_and_eot(monkeypatch):
    monkeypatch.setattr(fast, "_near_policy_tie", lambda logits, full_history=False: False)
    model = make_model("cuda")
    first = [make_row(3, 4, eot=True), make_row(0, 0), make_row(7, 2)]
    second = [make_row(4, 2), make_row(1, 1), make_row(8, 5)]
    retained = predict(model, 3, first)
    snapshot = [(value, logits.copy()) for value, logits in retained]
    assert_outputs(retained, eager(model, 3, first), 3)
    assert_outputs(predict(model, 3, second), eager(model, 3, second), 3)
    for (value, logits), (old_value, old_logits) in zip(retained, snapshot):
        assert value == old_value
        np.testing.assert_array_equal(logits, old_logits)
    for row in (make_row(7, 5), make_row(0, 0)):
        assert_outputs(predict(model, 1, [row]), eager(model, 1, [row]), 1)
    eot = make_row(6, eot=True)
    before = {key: array.copy() for key, array in eot.items()}
    value_rows = [eot, make_row(7), make_row(0)]
    assert_outputs(predict(model, 2, value_rows), eager(model, 2, value_rows), 2)
    for key, values in before.items():
        np.testing.assert_array_equal(eot[key], values)


@CUDA_BF16
def test_cache_concurrent_replay_and_model_release():
    model = make_model("cuda")
    inputs = [[make_row(n, 1)] for n in (2, 4, 8)]
    expected = [eager(model, 1, rows) for rows in inputs]
    with ThreadPoolExecutor(3) as executor:
        outputs = list(executor.map(lambda rows: predict(model, 1, rows), inputs))
    for actual, reference in zip(outputs, expected):
        assert_outputs(actual, reference, 1)
    assert len(fast._CACHE[model].graphs) == 1
    model_ref = weakref.ref(model)
    cache_ref = weakref.ref(fast._CACHE[model])
    del model
    gc.collect()
    assert model_ref() is None
    assert cache_ref() is None


@CUDA_BF16
def test_capture_failure_falls_back_once_and_cache_is_bounded(monkeypatch):
    model = make_model("cuda")
    original = fast._Graph.capture
    attempts = []

    def failing_capture(graph, model, stream, pool):
        attempts.append(graph.actions)
        raise RuntimeError("operation not supported during capture")

    monkeypatch.setattr(fast._Graph, "capture", failing_capture)
    rows = [make_row(2, 1)]
    assert predict(model, 1, rows) is NotImplemented
    assert predict(model, 1, rows) is NotImplemented
    assert len(attempts) == 1
    monkeypatch.setattr(fast._Graph, "capture", original)
    monkeypatch.setattr(fast, "_MAX_GRAPHS", 1)
    next_rows = [make_row(3)]
    for _ in range(3):
        assert_outputs(predict(model, 2, next_rows), eager(model, 2, next_rows), 2)
        assert predict(model, 1, rows) is NotImplemented
        assert predict(model, 1, [make_row(33, 1)]) is NotImplemented
    assert len(fast._CACHE[model].graphs) == 1
    assert predict(model, 1, [make_row(2, 65)]) is NotImplemented


@CUDA_BF16
def test_shared_pool_stabilizes_with_out_of_order_policy_and_value_replays():
    model = make_model("cuda")
    jobs = [(1, [make_row(2, 1)]), (3, [make_row(34, 1)] * 5),
            (2, [make_row(7, eot=True)] * 6), (3, [make_row(21, 1)] * 3)]
    expected = [eager(model, opcode, rows) for opcode, rows in jobs]
    device = torch.device("cuda", torch.cuda.current_device())
    stats = Counter()

    def run(i):
        opcode, rows = jobs[i]
        if opcode == 2:
            rows = fast.prepare_value_rows(rows, CFG, 1)
        with torch.inference_mode():
            outputs, retry = fast.predict_fast_batch(model, VOCAB_SIZE, CFG, opcode, rows, device=device,
                                                     bf16=True, stats=stats)
        assert not retry
        assert_outputs(outputs, expected[i], opcode)

    for i in range(len(jobs)):
        run(i)
    cache = fast._CACHE[model]
    assert len(cache.graphs) == 3
    assert {graph.graph.pool() for graph in cache.graphs.values()} == {cache.pool}
    reserved = torch.cuda.memory_reserved(device)
    for _ in range(16):
        for i in (2, 1, 3, 0):
            run(i)
    assert stats["capture_attempts"] == stats["captures"] == 3
    assert stats["cache_hits"] == 65
    assert stats["cache_evictions"] == 0
    assert torch.cuda.memory_reserved(device) == reserved


@CUDA_BF16
@pytest.mark.parametrize("pressure", ["pool", "device", "oom"])
def test_graph_budget_releases_pool_without_recapture(monkeypatch, pressure):
    model = make_model("cuda")
    rows = [make_row(2, 1)]
    first = predict(model, 1, rows)
    assert_outputs(first, eager(model, 1, rows), 1)
    cache = fast._CACHE[model]
    pool = cache.pool
    if pressure == "pool":
        monkeypatch.setattr(fast, "_MAX_GRAPH_BYTES", 1)
    elif pressure == "device":
        cache.next_pressure_check = 0
        monkeypatch.setattr(torch.cuda, "mem_get_info", lambda device: (0, 24 * 1024**3))
    else:
        def fail_capture(*args):
            raise torch.OutOfMemoryError("test capture OOM")

        monkeypatch.setattr(fast._Graph, "capture", fail_capture)
    stats = Counter()
    with torch.inference_mode():
        for _ in range(4):
            assert fast.predict_fast_batch(model, VOCAB_SIZE, CFG, 1, [make_row(33, 1)],
                                           device="cuda", bf16=True, stats=stats) is NotImplemented
            assert fast.predict_fast_batch(model, VOCAB_SIZE, CFG, 1, rows,
                                           device="cuda", bf16=True, stats=stats) is NotImplemented
    assert stats["capture_attempts"] == (0 if pressure == "device" else 1)
    assert stats["cache_evictions"] == 1
    assert cache.disabled and not cache.graphs
    assert all(segment.get("segment_pool_id") != pool for segment in torch.cuda.memory_snapshot())


@CUDA_BF16
def test_near_policy_tie_uses_eager_fallback():
    model = make_model("cuda")
    row = make_row(2, 2)
    row["act_info"][1] = row["act_info"][0]
    assert predict(model, 1, [row]) is NotImplemented
    assert len(fast._CACHE[model].graphs) == 1
    assert_outputs(predict(model, 1, [make_row(2, 1)]), eager(model, 1, [make_row(2, 1)]), 1)
    assert fast._near_policy_tie(np.array([-3.78125, -3.75], dtype=np.float32))
    assert not fast._near_policy_tie(np.array([-3.8125, -3.75], dtype=np.float32))


@CUDA_BF16
@pytest.mark.parametrize(("opcode", "message"), [(1, "Nonfinite inference"), (2, "Nonfinite value")])
def test_nonfinite_output_is_rejected(opcode, message):
    model = make_model("cuda")
    row = make_row(2, 1 if opcode == 1 else None)
    row["dense"].fill(np.nan)
    with pytest.raises(ValueError, match=message):
        predict(model, opcode, [row])
