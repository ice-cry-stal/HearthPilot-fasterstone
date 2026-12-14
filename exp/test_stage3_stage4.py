"""CPU-only sibling logging, delta fine-tuning, and search integration tests."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
import json
import math
import os
from pathlib import Path
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
import torch

EXP = Path(__file__).resolve().parent
if str(EXP) not in sys.path:
    sys.path.insert(0, str(EXP))

from autostone_gpu_server import AutoServer, FrameReader, InferenceWorker, control_rpc, frame, read_frame
from eval_autostone import add_reply_search_options, nondefault_search_options
from train_clock_head import encode_row as encode_clock_row
from train_autostone import (ACTION_FLAGS, EOT_DEAD_TURN_TAGS, GLOBAL_DEAD_COUNTER_TAGS,
                             AutoConfig, AutoStoneNet, DeltaGroup, backward_delta_groups, batches,
                             binary_auc, build_enemy_damage_counterfactuals, delta_groups,
                             delta_listwise, delta_sibling_loss, delta_trajectory_losses, encode_events,
                             encode_state, encode_trajectory, finish_optimizer_step, gpu_server, load_checkpoint,
                             eot_history_batch, eot_mask_tag_ids, load_indexed_games, main, mask_eot_dead_features_row,
                             offline_exit_score, pack_delta_groups, pack_history, pack_states, read_games,
                             reference_trajectory_inputs, save_checkpoint, set_dense_stats,
                             strip_global_dead_tags_row, trajectory_batch, validate_own_games)


def rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8-sig").splitlines()]


def pack_samples(samples, model, vocab):
    states = [encode_state({"State": s}, vocab, actions=False, config=model.config) for s, _ in samples]
    histories = [encode_events(e[-256:], vocab) for _, e in samples]
    return pack_states(states, "cpu", config=model.config) | pack_history(histories, "cpu")


def wire_state(state, events, model, vocab):
    row = encode_state({"State": state}, vocab, actions=False, config=model.config)
    history = encode_events(events[-256:], vocab)

    def array(key, dtype):
        return np.asarray(row[key], dtype=dtype).tobytes()

    wire = [array("dense", "<f4")]
    for key in ("deck", "played"):
        wire.extend((struct.pack("<i", len(row[key])), array(key, "<i4"), array(key + "_counts", "<f4")))
    wire.append(struct.pack("<i", len(row["tok_ids"])))
    for key, dtype in (("tok_ids", "<i4"), ("tok_zone", "u1"), ("tok_slot", "u1"), ("tok_attrs", "<f4"),
                       ("tok_comp_ids", "<i4"), ("tok_comp_roles", "u1")):
        wire.append(array(key, dtype))
    wire.append(struct.pack("<i", len(history["ev_src"])))
    for key, dtype in (("ev_src", "<i4"), ("ev_tgt", "<i4"), ("ev_meta", "u1"), ("ev_delta", "<f4")):
        wire.append(np.asarray(history[key], dtype=dtype).tobytes())
    return b"".join(wire)


def rpc(port, payload):
    with socket.create_connection(("127.0.0.1", port), timeout=30) as client, client.makefile("rb") as stream:
        client.sendall(frame(payload))
        return read_frame(stream)


class EotMaskTests(unittest.TestCase):
    vocab = {"HERO": 1, "POWER": 2, "TAG_406": 3, "EFFECT": 4,
             "TAG_394": 5, "TAG_418": 6, "HAND": 7, "BOARD": 8}
    config = AutoConfig(sem_dim=8, emb_dim=8, d_model=16, n_heads=2, ffn_dim=32, history_layers=1,
                        state_layers=1, policy_hidden=16, value_hidden=24, dropout=0.0, value_dropout=0.0,
                        use_omniscient_critic=False, use_delta_head=True, delta_arch=2)

    @staticmethod
    def state(dead=True):
        def token(card, zone, slot, kind=0, value=0, attr9=.25, attr11=.75):
            attrs = [0.0] * 44
            attrs[0], attrs[8], attrs[9], attrs[11], attrs[19] = kind, value, attr9, attr11, .5
            return dict(CardId=card, Zone=zone, Slot=slot, Attrs=attrs,
                        CompIds=["EFFECT", "TAG_406"], CompRoles=[1, 2])

        dense = [0.0] * 128
        dense[34], dense[76], dense[77] = .25, (.5 if dead else 0), .25
        tokens = [token("HERO", 1, 0, attr11=.75 if dead else 0), token("HERO", 2, 0),
                  token("POWER", 6, 0, kind=1, attr9=.25 if dead else 0),
                  token("TAG_406", 6, 1, value=.5), token("EFFECT", 6, 2, kind=.5),
                  token("TAG_406", 6, 3, value=1), token("TAG_406", 6, 4, value=-.5),
                  token("TAG_406", 6, 5), token("TAG_406", 7, 3, value=.5),
                  token("HAND", 3, 4, kind=1), token("MISSING", 6, 6, value=.25),
                  token("TAG_394", 6, 7, value=.375), token("TAG_418", 6, 8, value=.625),
                  token("BOARD", 4, 0, kind=1)]
        if not dead:
            tokens = [tokens[i] for i in (0, 1, 2, 4, 8, 9, 10, 11, 12, 13)]
            for i, slot in ((3, 1), (6, 2), (7, 3), (8, 4)):
                tokens[i]["Slot"] = slot
        return dict(Dense128=dense, OwnDeck=[dict(Id="TAG_406", Count=2)], OppPlayed=[], Tokens=tokens, Turn=1)

    def wire_row(self, state, event_meta=()):
        events = [dict(EventType=t, IsOwn=is_own, TargetSide=0, TurnStep=i + 1, Turn=1,
                       SourceCardId="TAG_406", Delta6=[0.0] * 6) for i, (t, is_own) in enumerate(event_meta)]
        model = SimpleNamespace(config=self.config)
        reader = FrameReader(wire_state(state, events, model, self.vocab))
        row = reader.state(self.config.dense_dim, self.config.tok_attr_dim, self.config.max_comp)
        self.assertEqual(reader.offset, len(reader.payload))
        row.update(act_info=np.array([[0, 1, 0, 0, 0], [5, 0, 0, 0, 0]], dtype="<i2"),
                   act_ids=np.array([[1, 0], [0, 0]], dtype="<i4"), act_flags=np.zeros((2, 4), dtype="<f4"))
        return row

    def test_mask_preserves_list_and_read_only_numpy_rows(self):
        def list_row(state):
            row = encode_state({"State": state}, self.vocab, actions=False, config=self.config)
            row["dense"] = row["dense"].tolist()
            return row

        for factory in (list_row, self.wire_row):
            with self.subTest(factory=factory.__name__):
                raw, expected = factory(self.state()), factory(self.state(dead=False))
                original = deepcopy(raw)
                actual = mask_eot_dead_features_row(raw, self.vocab["TAG_406"])
                self.assertEqual(actual.keys(), expected.keys())
                for key in raw:
                    np.testing.assert_array_equal(raw[key], original[key], err_msg=key)
                    np.testing.assert_array_equal(actual[key], expected[key], err_msg=key)
                    self.assertIs(type(actual[key]), type(raw[key]))
                for tag_id in (0, -1):
                    absent = mask_eot_dead_features_row(raw, tag_id)
                    np.testing.assert_array_equal(absent["tok_ids"], raw["tok_ids"])
                    np.testing.assert_array_equal(absent["tok_slot"], raw["tok_slot"])
                    self.assertEqual(absent["dense"][76], 0)

    def test_checkpoint_legacy_upgrade_roundtrip_and_refusal(self):
        model = AutoStoneNet(len(self.vocab) + 1, self.config)
        with tempfile.TemporaryDirectory() as directory:
            legacy, enabled = (Path(directory) / name for name in ("legacy.pt", "enabled.pt"))
            save_checkpoint(legacy, model, self.vocab)
            legacy_config = torch.load(legacy, weights_only=True)["config"]
            self.assertNotIn("mask_eot_dead_features", legacy_config)
            self.assertNotIn("eot_mask_version", legacy_config)
            original, _ = load_checkpoint(legacy, "cpu", mask_eot_dead_features=False)
            self.assertFalse(original.config.mask_eot_dead_features)
            with self.assertRaisesRegex(ValueError, "Cannot downgrade mask_eot_dead_features checkpoint"):
                load_checkpoint(legacy, "cpu", mask_eot_dead_features=False, eot_mask_version=2)
            upgraded, vocab = load_checkpoint(legacy, "cpu", mask_eot_dead_features=True)
            self.assertTrue(upgraded.config.mask_eot_dead_features)
            save_checkpoint(enabled, upgraded, vocab)
            self.assertIs(torch.load(enabled, weights_only=True)["config"]["mask_eot_dead_features"], True)
            self.assertNotIn("eot_mask_version", torch.load(enabled, weights_only=True)["config"])
            loaded, self_vocab = load_checkpoint(enabled, "cpu")
            self.assertEqual(self_vocab, self.vocab)
            self.assertEqual(loaded.config, upgraded.config)
            for key, weights in loaded.state_dict().items():
                torch.testing.assert_close(weights, model.state_dict()[key], atol=0, rtol=0)
            with self.assertRaisesRegex(ValueError, "Cannot downgrade mask_eot_dead_features"):
                load_checkpoint(enabled, "cpu", mask_eot_dead_features=False)
            v2 = Path(directory) / "v2.pt"
            for path in (legacy, enabled):
                upgraded_v2, _ = load_checkpoint(path, "cpu", eot_mask_version=2)
                self.assertTrue(upgraded_v2.config.mask_eot_dead_features)
                self.assertEqual(upgraded_v2.config.eot_mask_version, 2)
                for key, weights in upgraded_v2.state_dict().items():
                    torch.testing.assert_close(weights, model.state_dict()[key], atol=0, rtol=0)
            save_checkpoint(v2, upgraded_v2, vocab)
            self.assertEqual(torch.load(v2, weights_only=True)["config"]["eot_mask_version"], 2)
            self.assertEqual(load_checkpoint(v2, "cpu")[0].config, upgraded_v2.config)
            with self.assertRaisesRegex(ValueError, "Cannot downgrade eot_mask_version checkpoint"):
                load_checkpoint(v2, "cpu", eot_mask_version=1)
            with self.assertRaisesRegex(ValueError, "Cannot downgrade mask_eot_dead_features checkpoint"):
                load_checkpoint(v2, "cpu", mask_eot_dead_features=False)
            with self.assertRaisesRegex(ValueError, "Unsupported eot_mask_version"):
                load_checkpoint(v2, "cpu", eot_mask_version=4)
            with self.assertRaisesRegex(ValueError, "eot_mask_version 3 requires mask_eot_dead_features"):
                replace(self.config, eot_mask_version=3)
            for path in (legacy, enabled, v2):
                upgraded_v3, _ = load_checkpoint(path, "cpu", eot_mask_version=3)
                self.assertEqual(upgraded_v3.config, replace(upgraded_v2.config, eot_mask_version=3))
                for key, weights in upgraded_v3.state_dict().items():
                    torch.testing.assert_close(weights, model.state_dict()[key], atol=0, rtol=0)
            v3 = Path(directory) / "v3.pt"
            save_checkpoint(v3, upgraded_v3, vocab)
            self.assertEqual(torch.load(v3, weights_only=True)["config"]["eot_mask_version"], 3)
            self.assertEqual(load_checkpoint(v3, "cpu")[0].config, upgraded_v3.config)
            with self.assertRaisesRegex(ValueError, "Cannot downgrade eot_mask_version checkpoint"):
                load_checkpoint(v3, "cpu", eot_mask_version=2)
            with self.assertRaisesRegex(ValueError, "Cannot downgrade mask_eot_dead_features checkpoint"):
                load_checkpoint(v3, "cpu", mask_eot_dead_features=False)
            worker = InferenceWorker("cpu", bf16=False, compile_model=False)
            try:
                worker.reload(0, legacy)
                worker.reload(1, enabled)
                raw = self.wire_row(self.state(), ((6, 1),))
                clean = self.wire_row(self.state(dead=False), ((6, 1),))
                expected = worker.submit(worker.slots[0], 2, [clean])
                np.testing.assert_array_equal(worker.submit(worker.slots[1], 2, [raw]), expected)
                worker.reload(0, enabled)
                np.testing.assert_array_equal(worker.submit(worker.slots[0], 2, [raw]), expected)
                with AutoServer(("127.0.0.1", 0), worker) as server:
                    server.control(dict(op="reload", slot=0, path=str(legacy), eot_mask_version=2))
                    self.assertEqual(worker.slots[0][2].eot_mask_version, 2)
                    self.assertEqual(worker.slots[0][4:], eot_mask_tag_ids(vocab, upgraded_v2.config))
                    server.control(dict(op="reload", slot=0, path=str(v2), eot_mask_version=3))
                    self.assertEqual(worker.slots[0][2], upgraded_v3.config)
                    self.assertEqual(worker.slots[0][4:], eot_mask_tag_ids(vocab, upgraded_v3.config))
            finally:
                worker.close()

    def test_training_trajectory_and_delta_boundaries(self):
        state = self.state()
        clean = self.state(dead=False)
        n_tokens, n_clean = len(state["Tokens"]), len(clean["Tokens"])
        sample = dict(State=state, Seat=1)
        game = dict(Seed=1, Winner=1, Turns=1, EventsSeat1=[], EventsSeat2=[], Steps=[dict(sample, Actions=[])],
                    Turn0Samples=[sample], EotSamples=[sample])
        args = SimpleNamespace(in_turn_vf_weight=1.0, turn0_weight=1.0)
        config = replace(self.config, mask_eot_dead_features=True)
        _, trajectory = encode_trajectory(game, self.vocab, args, config=config)
        self.assertEqual([row[0]["dense"][76] for row in trajectory], [.5, 0, .5])
        self.assertEqual([len(row[0]["tok_ids"]) for row in trajectory], [n_tokens, n_clean, n_tokens])
        args.device = "cpu"
        inputs, _ = trajectory_batch([game], self.vocab, "cpu", args, config=config)
        copied_reference = SimpleNamespace(config=replace(config))
        self.assertIs(reference_trajectory_inputs(copied_reference, config, inputs, [game], self.vocab, args), inputs)
        legacy_reference = SimpleNamespace(config=self.config)
        legacy_inputs = reference_trajectory_inputs(legacy_reference, config, inputs, [game], self.vocab, args)
        self.assertEqual(legacy_inputs[0]["dense"][:, 76].tolist(), [.5, .5, .5])
        self.assertEqual(inputs[0]["dense"][:, 76].tolist(), [.5, 0, .5])
        groups = [DeltaGroup(state, [], 0, [(state, [], 0.0), (clean, [], 1.0)])]
        batch, _, _, _ = pack_delta_groups(groups, self.vocab, "cpu", config)
        self.assertEqual(batch["dense"][:, 76].tolist(), [.5, 0, 0])
        self.assertEqual(batch["tok_mask"].sum(1).tolist(), [n_tokens, n_clean, n_clean])
        self.assertEqual(state["Dense128"][76], .5)

    def test_v2_rows_strip_both_zones_and_remap_both_pointers(self):
        tags = (*GLOBAL_DEAD_COUNTER_TAGS, *EOT_DEAD_TURN_TAGS)
        vocab = {tag: i for i, tag in enumerate(tags, 1)}
        v1 = replace(self.config, mask_eot_dead_features=True)
        with self.assertRaisesRegex(ValueError, "requires mask_eot_dead_features"):
            replace(self.config, eot_mask_version=2)
        with self.assertRaisesRegex(ValueError, "Unsupported eot_mask_version"):
            replace(v1, eot_mask_version=0)
        v2 = replace(v1, eot_mask_version=2)
        self.assertEqual(eot_mask_tag_ids(vocab, self.config), (frozenset(), frozenset()))
        self.assertEqual(eot_mask_tag_ids(vocab, v1), (frozenset(), frozenset({vocab["TAG_406"]})))
        self.assertEqual(eot_mask_tag_ids({"TAG_394": -1, "TAG_406": 0}, v2), (frozenset(), frozenset()))
        global_ids, eot_ids = eot_mask_tag_ids(vocab, v2)
        self.assertEqual(global_ids, frozenset({1, 2}))
        self.assertEqual(eot_ids, frozenset(vocab.values()))

        ids = [8, 8, 8, 8, 8, *vocab.values(), 8, *vocab.values(), 8, 1]
        zones = [1, 2, 3, 6, 6, *([6] * 8), *([7] * 8), 8]
        slots = [0, 0, 0, *range(10), *range(8), 0]
        attrs = np.full((len(ids), 44), .75, dtype=np.float32)
        attrs[4, 3] = 1  # Location with an active durability channel.
        attrs[12, 0] = .5  # Other zone 6 token.
        actions = [[1, 6, 22, 0, 0], [2, 22, 14, 0, 0], [3, 13, 21, 0, 0], [5, 0, -2, 0, 0]]
        for info in (actions, np.asarray(actions, dtype=np.int16)):
            raw = dict(dense=[1.] * 128, tok_ids=np.asarray(ids), tok_zone=zones,
                       tok_slot=np.asarray(slots), tok_attrs=attrs.tolist(),
                       tok_comp_ids=np.arange(len(ids))[:, None], tok_comp_roles=[[1]] * len(ids),
                       act_info=info)
            original = deepcopy(raw)
            self.assertIs(strip_global_dead_tags_row(raw, frozenset()), raw)
            self.assertIs(strip_global_dead_tags_row(raw, frozenset({99})), raw)
            stripped = strip_global_dead_tags_row(raw, global_ids)
            self.assertEqual(stripped["act_info"].tolist() if isinstance(info, np.ndarray) else stripped["act_info"],
                             [[1, -1, 18, 0, 0], [2, 18, -1, 0, 0], [3, 11, 17, 0, 0], [5, 0, -2, 0, 0]])
            masked = mask_eot_dead_features_row(raw, version=2, strip_ids=eot_ids)
            keep = [0, 1, 2, 3, 4, 12, 20, 21]
            expected_attrs = attrs[keep]
            expected_attrs[0, 11] = expected_attrs[2, 2] = expected_attrs[3, 9] = 0
            np.testing.assert_array_equal(masked["tok_ids"], np.asarray(ids)[keep])
            np.testing.assert_array_equal(masked["tok_zone"], np.asarray(zones)[keep])
            np.testing.assert_array_equal(masked["tok_slot"], [0, 0, 0, 0, 1, 2, 0, 0])
            np.testing.assert_array_equal(masked["tok_attrs"], expected_attrs)
            np.testing.assert_array_equal(masked["tok_comp_ids"], np.asarray(keep)[:, None])
            np.testing.assert_array_equal(masked["tok_comp_roles"], [[1]] * len(keep))
            np.testing.assert_array_equal(masked["act_info"],
                                          [[1, -1, 8, 0, 0], [2, 8, -1, 0, 0],
                                           [3, 6, 7, 0, 0], [5, 0, -2, 0, 0]])
            expected_dense = np.ones(128)
            expected_dense[[76, 107]] = 0
            np.testing.assert_array_equal(masked["dense"], expected_dense)
            for key in raw:
                self.assertIs(type(masked[key]), type(raw[key]))
                np.testing.assert_array_equal(raw[key], original[key], err_msg=key)
            legacy = mask_eot_dead_features_row(raw, vocab["TAG_406"])
            explicit_v1 = mask_eot_dead_features_row(raw, strip_ids=eot_mask_tag_ids(vocab, v1)[1])
            for key in raw:
                np.testing.assert_array_equal(legacy[key], explicit_v1[key], err_msg=key)
            self.assertEqual(len(legacy["tok_ids"]), len(ids) - 1)
            fallback = mask_eot_dead_features_row(raw, vocab["TAG_406"], version=2)
            self.assertEqual(len(fallback["tok_ids"]), len(ids) - 2)
            empty = mask_eot_dead_features_row(raw, vocab["TAG_406"], version=2, strip_ids=frozenset())
            np.testing.assert_array_equal(empty["tok_ids"], raw["tok_ids"])

    def test_v3_canonicalizes_only_target_zones_and_attributes(self):
        global_tags = ("TAG_394", "TAG_418", "GLOBAL_SPELLS_PLAYED", "GLOBAL_SPELL_SCHOOLS")
        turn_tags = ("TAG_406", "TAG_417", "TAG_368", "TAG_398", "TAG_821")
        vocab = {tag: i for i, tag in enumerate((*global_tags, *turn_tags), 1)}
        config = replace(self.config, mask_eot_dead_features=True, eot_mask_version=3)
        global_ids, eot_ids = eot_mask_tag_ids(vocab, config)
        self.assertEqual(global_ids, frozenset(range(1, 5)))
        self.assertEqual(eot_ids, frozenset(range(1, 10)))
        self.assertEqual(eot_mask_tag_ids(vocab, replace(config, eot_mask_version=2))[0], frozenset({1, 2}))

        # Keep the tag ID in every non-effect zone and include weapon, Location and opponent effects.
        zones = list(range(9)) + [6, 7] + [zone for _ in vocab for zone in (6, 7)]
        ids = [1] * 6 + [10, 10, 1, 10, 10] + [i for i in vocab.values() for _ in (6, 7)]
        attrs = np.full((len(zones), 44), .75, dtype=np.float32)
        attrs[9, 3] = 1
        raw_arrays = dict(tok_ids=np.asarray(ids, dtype=np.int32), tok_zone=np.asarray(zones, dtype=np.uint8),
                          tok_slot=np.arange(1, len(zones) + 1, dtype=np.uint8), tok_attrs=attrs,
                          tok_comp_ids=np.arange(len(zones), dtype=np.int32)[:, None],
                          tok_comp_roles=np.ones((len(zones), 1), dtype=np.uint8),
                          dense=np.ones(128, dtype=np.float32),
                          act_info=np.array([[1, 12, 9, 0, 0], [2, 14, 20, 0, 0], [3, 0, -2, 0, 0],
                                             [4, 29, 30, 0, 0]], dtype=np.int16))
        for array in raw_arrays.values():
            array.setflags(write=False)

        for raw in (raw_arrays, {key: values.tolist() for key, values in raw_arrays.items()}):
            original = deepcopy(raw)
            no_tags = strip_global_dead_tags_row(raw, frozenset(), version=3)
            np.testing.assert_array_equal(no_tags["tok_ids"], ids)
            self.assertIs(no_tags["act_info"], raw["act_info"])
            self.assertIs(strip_global_dead_tags_row(raw, {999}), raw)
            for ids_to_strip, is_eot, keep in ((frozenset({999}), False, list(range(len(ids)))),
                                               (global_ids, False, list(range(11)) + list(range(19, 29))),
                                               (eot_ids, True, list(range(11)))):
                with self.subTest(is_eot=is_eot, strip_ids=ids_to_strip, row_type=type(raw["tok_slot"])):
                    actual = (mask_eot_dead_features_row(raw, version=3, strip_ids=ids_to_strip) if is_eot
                              else strip_global_dead_tags_row(raw, ids_to_strip, version=3))
                    for key in ("tok_ids", "tok_zone", "tok_comp_ids", "tok_comp_roles"):
                        np.testing.assert_array_equal(actual[key], raw_arrays[key][keep], err_msg=key)
                    slots = raw_arrays["tok_slot"][keep]
                    slots[np.isin(raw_arrays["tok_zone"][keep], (3, 6, 7))] = 0
                    np.testing.assert_array_equal(actual["tok_slot"], slots)
                    expected_attrs = raw_arrays["tok_attrs"][keep]
                    expected_attrs[3, 9] = 0
                    dense = raw_arrays["dense"].copy()
                    actions = raw_arrays["act_info"].copy()
                    if is_eot:
                        dense[[76, 107]] = 0
                        expected_attrs[1, 11] = expected_attrs[3, 2] = expected_attrs[6, 9] = 0
                        actions[:, 1:3] = [[-1, 9], [-1, -1], [0, -2], [-1, 30]]
                    elif ids_to_strip == global_ids:
                        actions[:, 1:3] = [[-1, 9], [-1, 12], [0, -2], [21, 30]]
                    np.testing.assert_array_equal(actual["tok_attrs"], expected_attrs)
                    np.testing.assert_array_equal(actual["dense"], dense)
                    np.testing.assert_array_equal(actual["act_info"], actions)
                    for key in raw:
                        self.assertIs(type(actual[key]), type(raw[key]))
                        np.testing.assert_array_equal(raw[key], original[key], err_msg=key)
            np.testing.assert_array_equal(no_tags["tok_slot"],
                                          strip_global_dead_tags_row(raw, {999}, version=3)["tok_slot"])
            np.testing.assert_array_equal(no_tags["tok_attrs"],
                                          strip_global_dead_tags_row(raw, {999}, version=3)["tok_attrs"])

    def test_v3_training_inputs_and_value_logits_are_canonical(self):
        self.addCleanup(torch.set_num_threads, torch.get_num_threads())
        torch.set_num_threads(1)
        config = replace(self.config, mask_eot_dead_features=True, eot_mask_version=3)
        vocab = dict(self.vocab, GLOBAL_SPELLS_PLAYED=9, GLOBAL_SPELL_SCHOOLS=10)
        dirty = self.state()
        dirty["Dense128"][3], dirty["Dense128"][107] = 2.4, .75
        for i, tag in enumerate(("GLOBAL_SPELLS_PLAYED", "GLOBAL_SPELL_SCHOOLS"), 6):
            token = deepcopy(dirty["Tokens"][3])
            dirty["Tokens"].insert(i, dict(token, CardId=tag, Zone=i, Slot=5))
        clean = deepcopy(dirty)
        clean["Tokens"] = [t for t in clean["Tokens"] if t["CardId"] not in (
            "TAG_394", "TAG_418", "GLOBAL_SPELLS_PLAYED", "GLOBAL_SPELL_SCHOOLS")]
        for token in clean["Tokens"]:
            if token["Zone"] in (3, 6, 7):
                token["Slot"] = 0
            if token["Zone"] == 3:
                token["Attrs"][9] = 0

        def game(state):
            sample = dict(State=state, Seat=1)
            return dict(Seed=1, Winner=1, Turns=1, EventsSeat1=[], EventsSeat2=[],
                        Steps=[dict(sample, Actions=[])], Turn0Samples=[sample], EotSamples=[sample])

        dirty_game, clean_game = game(dirty), game(clean)
        untouched = deepcopy(dirty_game)
        args = SimpleNamespace(device="cpu", in_turn_vf_weight=1., turn0_weight=1.)
        inputs, targets = trajectory_batch([dirty_game], vocab, "cpu", args, config=config)
        clean_inputs, _ = trajectory_batch([clean_game], vocab, "cpu", args, config=config)
        for key in inputs[0]:
            torch.testing.assert_close(inputs[0][key], clean_inputs[0][key], atol=0, rtol=0)
        self.assertEqual(inputs[0]["tok_mask"].sum(1).tolist(), [12, 7, 12])
        self.assertEqual(inputs[0]["dense"][:, 107].tolist(), [.75, 0, .75])
        model = AutoStoneNet(len(vocab) + 1, config).eval()
        with torch.inference_mode():
            values = model.forward_game_trajectory(*inputs)["value_logit"]
            clean_values = model.forward_game_trajectory(*clean_inputs)["value_logit"]
        torch.testing.assert_close(values, clean_values, atol=0, rtol=0)

        prior = SimpleNamespace(config=replace(config, eot_mask_version=2))
        prior_inputs = reference_trajectory_inputs(prior, config, inputs, [dirty_game], vocab, args)
        self.assertEqual(prior_inputs[0]["tok_mask"].sum(1).tolist(), [14, 9, 14])
        set_dense_stats(model, [dirty_game])
        self.assertEqual(model.dense_mean[107].item(), .5)

        for local_vocab in (vocab, {"HERO": 1}):
            delta, offsets, indices, scores = pack_delta_groups(
                [DeltaGroup(dirty, [], 0, [(dirty, [], 0.)])], local_vocab, "cpu", config)
            self.assertEqual((offsets, indices.tolist(), scores.tolist()), ([0, 1], [0], [0.]))
            self.assertEqual(delta["dense"][:, 107].tolist(), [.75, 0.])
            for row in delta["tok_slot"]:
                self.assertFalse(row.any())
            self.assertFalse(delta["tok_attrs"][..., 9][delta["tok_zone"] == 3].any())
            no_worlds = dict(Counts=[0] * 10, ValidWorlds=0)
            clock, _, _ = encode_clock_row(dict(EotState=dirty, History=[], Goldfish=no_worlds,
                                                Survival=no_worlds, HasNextTurnOutcome=False), local_vocab, config)
            n = int(delta["tok_mask"][1].sum())
            for key in ("tok_ids", "tok_slot", "tok_zone", "tok_attrs"):
                np.testing.assert_array_equal(delta[key][1, :n], clock[key])
            self.assertEqual(clock["dense"][107], 0)

        eot_state, eot_history = eot_history_batch(inputs, targets, torch.tensor([1]))
        cf_state, cf_history, eligible, _ = build_enemy_damage_counterfactuals(
            eot_state, eot_history, torch.tensor([1]), max_events=config.max_events,
            include_hero_attack=True, dmg_values=(1,))
        self.assertEqual(eligible.tolist(), [0])
        self.assertEqual(cf_history["ev_src"].shape[1], 1)
        for key in ("tok_ids", "tok_slot", "tok_zone"):
            torch.testing.assert_close(cf_state[key], eot_state[key], atol=0, rtol=0)
        self.assertEqual(cf_state["dense"][0, [76, 107]].tolist(), [0., 0.])
        self.assertFalse(cf_state["tok_attrs"][..., 9][cf_state["tok_zone"] == 3].any())
        self.assertEqual(dirty_game, untouched)

    def test_v2_training_boundaries_reference_dense_stats_and_turn0_metrics(self):
        state = self.state()
        state["Dense128"][107] = .75
        sample = dict(State=state, Seat=1)
        game = dict(Seed=1, Winner=1, Turns=1, EventsSeat1=[], EventsSeat2=[], Steps=[dict(sample, Actions=[])],
                    Turn0Samples=[sample], EotSamples=[sample])
        args = SimpleNamespace(device="cpu", bf16=False, batch_games=2, in_turn_vf_weight=1., turn0_weight=1.)
        v1 = replace(self.config, mask_eot_dead_features=True)
        v2 = replace(v1, eot_mask_version=2)
        inputs, _ = trajectory_batch([game], self.vocab, "cpu", args, config=v2)
        prior = SimpleNamespace(config=v1)
        prior_inputs = reference_trajectory_inputs(prior, v2, inputs, [game], self.vocab, args)
        self.assertEqual(inputs[0]["dense"][:, 107].tolist(), [.75, 0, .75])
        self.assertEqual(prior_inputs[0]["dense"][:, 107].tolist(), [.75, .75, .75])
        self.assertEqual(inputs[0]["tok_mask"].sum(1).tolist(), [12, 7, 12])
        self.assertEqual(prior_inputs[0]["tok_mask"].sum(1).tolist(), [14, 10, 14])
        groups = [DeltaGroup(state, [], 0, [(state, [], 0.), (state, [], 1.)])]
        delta, _, _, _ = pack_delta_groups(groups, self.vocab, "cpu", v2)
        self.assertEqual(delta["tok_mask"].sum(1).tolist(), [12, 7, 7])
        self.assertEqual(delta["dense"][:, 107].tolist(), [.75, 0, 0])
        no_worlds = dict(Counts=[0] * 10, ValidWorlds=0)
        clock_state, _, _ = encode_clock_row(dict(EotState=state, History=[], Goldfish=no_worlds,
                                                   Survival=no_worlds, HasNextTurnOutcome=False), self.vocab, v2)
        self.assertEqual(len(clock_state["tok_ids"]), 7)
        self.assertEqual(clock_state["dense"][107], 0)
        for config, expected in ((v1, .75), (v2, .5)):
            model = AutoStoneNet(len(self.vocab) + 1, config)
            set_dense_stats(model, [game])
            self.assertAlmostEqual(model.dense_mean[76].item(), 1 / 3)
            self.assertEqual(model.dense_mean[107].item(), expected)
        losing = dict(game, Seed=2, Winner=2)
        with patch.object(model, "forward_game_trajectory",
                          return_value={"value_logit": torch.tensor([0., 0., 2., 0., 0., -2.])}):
            metrics = validate_own_games(model, model, [game, losing], self.vocab, args)
        self.assertAlmostEqual(metrics["val_turn0_vf"], math.log1p(math.exp(-2)), places=6)
        self.assertEqual(metrics["val_turn0_auc"], 1.)
        metrics = validate_own_games(model, model, [dict(game, Turn0Samples=[])], self.vocab, args)
        self.assertIsNone(metrics["val_turn0_vf"])
        self.assertIsNone(metrics["val_turn0_auc"])

    def test_predict_opcode_boundaries_equal_av_and_disabled_parity(self):
        self.addCleanup(torch.set_num_threads, torch.get_num_threads())
        torch.set_num_threads(1)
        torch.manual_seed(406)
        config = replace(self.config, mask_eot_dead_features=True)
        model = AutoStoneNet(len(self.vocab) + 1, config).eval()
        worker = InferenceWorker("cpu", bf16=False, compile_model=False)
        self.addCleanup(worker.close)

        def predict(cfg, opcode, rows):
            return worker.predict(model, len(self.vocab), cfg, opcode, rows, tag406_id=self.vocab["TAG_406"])

        def baseline(flat, opcode, indices=()):
            batch = pack_states(flat, "cpu", config=self.config) | pack_history(flat, "cpu")
            with torch.inference_mode():
                result = model(batch, return_aux=False, return_rep=opcode == 4)
                values = result["value_logit"].numpy()
                if opcode == 4:
                    n_roots = len(flat) - len(indices)
                    rep, tok, mask = result["state_rep"], result["tok_rep"], result["tok_mask"]
                    adv = model.predict_delta_adv(rep[indices], rep[n_roots:], tok[indices], mask[indices],
                                                  tok[n_roots:], mask[n_roots:])
                    return adv.numpy(), values[n_roots:]
                if opcode == 2:
                    return values
                return list(zip(values, result["policy_logits"].numpy()))

        own_eot = ((1, 1), (6, 1))
        raw = self.wire_row(self.state(), own_eot)
        clean = self.wire_row(self.state(dead=False), own_eot)
        no_event_raw, no_event_clean = (self.wire_row(self.state(dead=dead)) for dead in (True, False))
        np.testing.assert_array_equal(no_event_raw["dense"][[100, 103, 104, 105]], [0, 0, 0, 0])
        turn_start = self.wire_row(self.state(), ((6, 0),))
        mid_turn = self.wire_row(self.state(), ((6, 0), (1, 1)))
        unmasked = [turn_start, no_event_raw, no_event_clean, mid_turn]
        eligible = []
        for dead in (True, False):
            state = self.state(dead=dead)
            state["Tokens"][0]["Attrs"][10] = 1
            eligible.append(self.wire_row(state, ((6, 1),)))
        live_rows = []
        for dense_idx in (100, 103, 104, 105):
            for dead in (True, False):
                state = self.state(dead=dead)
                state["Dense128"][dense_idx] = .5
                eligible.append(self.wire_row(state, ((6, 1),)))
                if dead:
                    live_rows.append(self.wire_row(state))
        unmasked += live_rows
        for opcode, single in ((1, [raw]), (3, [raw, clean, no_event_raw])):
            expected = baseline(single, opcode)
            for cfg in (config, self.config):
                for actual, want in zip(predict(cfg, opcode, single), expected):
                    np.testing.assert_array_equal(actual[0], want[0])
                    np.testing.assert_array_equal(actual[1], want[1])

        rows = [raw, clean] + eligible + unmasked
        expected_rows = [clean, clean]
        expected_rows += [row for clean_row in eligible[1::2] for row in (clean_row, clean_row)]
        values = predict(config, 2, rows)
        np.testing.assert_array_equal(values, baseline(expected_rows + unmasked, 2))
        np.testing.assert_allclose(values[:len(expected_rows):2], values[1:len(expected_rows):2], atol=1e-6, rtol=0)
        np.testing.assert_array_equal(predict(self.config, 2, rows), baseline(rows, 2))

        # Two roots share a packed forward pass. Candidate histories and dense live signals are unrestricted.
        root2, candidate = mid_turn, live_rows[-1]
        clean_candidate_state = self.state(dead=False)
        clean_candidate_state["Dense128"][105] = .5
        clean_candidate = self.wire_row(clean_candidate_state)
        groups = [[raw, raw, clean], [root2, candidate, clean_candidate]]
        for cfg, candidates in ((config, [clean, clean, clean_candidate, clean_candidate]),
                                (self.config, [raw, clean, candidate, clean_candidate])):
            expected = baseline([raw, root2] + candidates, 4, [0, 0, 1, 1])
            results = predict(cfg, 4, groups)
            for actual, want in zip(zip(*results), expected):
                np.testing.assert_array_equal(np.concatenate(actual), want)
            if cfg.mask_eot_dead_features:
                for adv, value in results:
                    np.testing.assert_allclose([adv[0], value[0]], [adv[1], value[1]], atol=1e-6, rtol=0)


class Stage5Tests(unittest.TestCase):
    def test_offline_best_metric_missing_values(self):
        for kl, vf, combo in ((.25, .5, .75), (.25, None, .25), (None, .5, .5), (None, None, None)):
            metrics = dict(val_policy_kl=kl, val_eot_vf=vf)
            self.assertEqual(offline_exit_score(metrics, "policy_kl"), kl)
            self.assertEqual(offline_exit_score(metrics, "eot_vf"), vf)
            self.assertEqual(offline_exit_score(metrics, "combo"), combo)
        self.assertEqual(offline_exit_score(dict(val_eot_vf=.5), "combo"), .5)
        self.assertIsNone(offline_exit_score({}, "combo"))

    def test_offline_exit_updates_all_heads_and_serves_best_on_cpu(self):
        torch.manual_seed(781)
        config = AutoConfig(sem_dim=8, emb_dim=8, d_model=16, n_heads=2, ffn_dim=32, history_layers=1,
                            state_layers=1, policy_hidden=16, value_hidden=24, n_plan_tokens=1,
                            dropout=0.0, value_dropout=0.0, use_omniscient_critic=False, use_delta_head=True)
        initial = AutoStoneNet(1, config).eval()
        vocab = {}

        def state(value):
            return dict(OwnDeck=[], OppPlayed=[], Tokens=[], Dense108=[value], Turn=1)

        def game(seed, winner, feature):
            root = state(feature)
            actions = [dict(ActionType=action, SourceTokenIdx=-1, TargetTokenIdx=-1, Position=0, ChooseOne=0,
                            **dict.fromkeys(ACTION_FLAGS, 0)) for action in (0, 1)]
            return dict(Seed=seed, Winner=winner, EventsSeat1=[], EventsSeat2=[], Turns=1,
                        Steps=[dict(Seat=1, State=root, Actions=actions, ChosenIdx=0,
                                    SearchQ=[0.8, -0.6], SearchVisits=[4, 2], RootValueLogit=0.0)],
                        EotSamples=[dict(Seat=1, State=root, Turn=1, EventCursor=0)],
                        SiblingGroups=[dict(Seat=1, RootEventCursor=0, RootState=root, Candidates=[
                            dict(EotState=state(feature + i * score), DeltaEvents=[],
                                 TeacherV63Static=score, IsTerminal=False) for score in (-0.7, 0.9)])
                            for i in (1, 2, 3)])

        rollout = [game(1, 1, -0.4), game(10, 1, -0.7)]
        siblings = [game(2, 2, 0.6), game(20, 2, 0.9)]
        cpu = SimpleNamespace(port=0, device="cpu", bf16=False, compile=False)
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"CUDA_VISIBLE_DEVICES": "-1"}):
            tmp = Path(directory)
            data, initial_path, prior_path = tmp / "data", tmp / "init.pt", tmp / "collector.pt"
            data.mkdir()
            for name, games in (("rollout-0001.jsonl", rollout), ("sibling-0002.jsonl", siblings)):
                (data / name).write_text("".join(json.dumps(g) + "\n" for g in games), encoding="utf-8")
            (data / "exit-log.jsonl").write_text('{"epoch": 1}\n', encoding="utf-8")
            (data / "rollout-0001.summary.json").write_text("{}\n", encoding="utf-8")
            save_checkpoint(initial_path, initial, vocab)
            prior, _ = load_checkpoint(initial_path, "cpu")
            with torch.no_grad():
                prior.value_head[-1].bias.add_(1.0)
            save_checkpoint(prior_path, prior, vocab)

            for name, input_opts in (("dirs", ("--offline-dirs", str(data))),
                                     ("pairs", ("--offline-pairs", f"{data}={prior_path}"))):
                with self.subTest(input=name):
                    out = tmp / name
                    argv = ["train_autostone.py", "--mode", "exit", "--device", "cpu",
                            "--init", str(initial_path), "--out", str(out), *input_opts,
                            "--batch-games", "2", "--update-epochs", "2", "--lr", "0.003",
                            "--delta-w-adv", "1.0", "--value-anchor-weight", "0.5", "--exit-vf-weight", "0.2",
                            "--delta-teacher", "v63_static", "--delta-max-groups-per-step", "4"]
                    if name == "pairs":
                        argv.extend(("--eot-mask-version", "2", "--best-metric", "combo"))

                    validation_scores = iter(((.3, .8), (.2, .8), (.3, .5)))

                    def validate(*args, **kwargs):
                        metrics = validate_own_games(*args, **kwargs)
                        if name == "pairs":
                            self.assertEqual(args[0].config.eot_mask_version, 2)
                            self.assertTrue(all(p.config.eot_mask_version == 1
                                                for p in kwargs["prior_models"].values()))
                            metrics["val_policy_kl"], metrics["val_eot_vf"] = next(validation_scores)
                        return metrics

                    with patch.object(sys, "argv", argv), patch("train_autostone.delta_sibling_loss",
                                                               wraps=delta_sibling_loss) as loss, patch(
                        "train_autostone.validate_own_games", side_effect=validate
                    ):
                        main()
                    for measure, steps in ((False, 2), (True, 3)):
                        self.assertEqual([len(call.args[1]) for call in loss.call_args_list
                                          if call.kwargs.get("metrics", False) == measure], [4, 2] * steps)
                    first, second = rows(out / "exit-log.jsonl")
                    for metrics in (first, second):
                        self.assertEqual((metrics["train_games"], metrics["val_games"],
                                          metrics["search_policy_steps"]), (2, 2, 2))
                        self.assertEqual(metrics["pre_val_value_anchor_mse"], 0.0)
                        self.assertGreater(metrics["post_val_value_anchor_mse"], 0.0)
                        for key in ("pg_loss", "delta_list_loss", "value_anchor_mse", "entropy", "post_val_list_loss",
                                    "post_val_top1_acc", "post_val_pair_acc", "post_val_eot_auc",
                                    "post_val_value_anchor_mse"):
                            self.assertTrue(math.isfinite(metrics[key]), key)
                    self.assertGreater(second["value_anchor_mse"], 0.0)
                    for epoch in (1, 2):
                        self.assertTrue((out / f"epoch-{epoch:04d}.pt").is_file())
                    final, _ = load_checkpoint(out / "final.pt", "cpu")
                    for head in ("pol_head2", "delta_adv_head", "value_head"):
                        self.assertTrue(any(not torch.equal(after, before) for after, before in
                                            zip(getattr(final, head).parameters(), getattr(initial, head).parameters())),
                                        head)

                    best = out / "best.pt"
                    selected = min((first, second), key=lambda metrics: metrics["post_val_policy_kl"] + (
                        metrics["post_val_eot_vf"] if name == "pairs" else 0))
                    if name == "pairs":
                        self.assertLess(first["post_val_policy_kl"], second["post_val_policy_kl"])
                        self.assertEqual(selected["epoch"], 2)
                    self.assertEqual(torch.load(best, map_location="cpu", weights_only=True)["epoch"], selected["epoch"])
                    model, _ = load_checkpoint(best, "cpu")
                    self.assertEqual(model.config.eot_mask_version, 2 if name == "pairs" else 1)
                    model.eval()
                    group = siblings[0]["SiblingGroups"][0]
                    samples = [(group["RootState"], []), *((c["EotState"], []) for c in group["Candidates"])]
                    request = struct.pack("<BBH", 4, 0, 2) + b"".join(
                        wire_state(state, events, model, vocab) for state, events in samples)
                    with gpu_server(cpu, best) as port:
                        response = rpc(port, request)
                    self.assertEqual(response[0], 4, response)
                    self.assertEqual(len(response), 17)
                    adv, values = np.frombuffer(response, dtype="<f4", offset=1).reshape(2, 2)
                    with torch.inference_mode():
                        output = model(pack_samples(samples, model, vocab), return_rep=True)
                        rep = output["state_rep"]
                        expected = model.predict_delta_adv(rep[:1].expand(2, -1), rep[1:])
                    np.testing.assert_allclose(adv, expected.numpy(), atol=1e-4)
                    np.testing.assert_allclose(values, output["value_logit"][1:].numpy(), atol=1e-4)


class MinimaxTeacherTests(unittest.TestCase):
    def test_teacher_filtering_and_scale_matched_blends(self):
        def candidate(i, static, other, **extra):
            return dict(dict(EotState=i, DeltaEvents=[], IsTerminal=False, VLogit=1, TeacherH=2,
                             TeacherV63Deep=-3, TeacherV63Static=static, SearchQ=other,
                             TeacherV63Minimax=other, TeacherV63ReplyRaw=other), **extra)

        candidates = [candidate(0, 2, 30), candidate(1, 4, 10), candidate(2, 6, 20),
                      candidate(3, 8, None), candidate(4, float("nan"), 0),
                      candidate(5, 10, 1e5), candidate(6, 12, 5, IsTerminal=True)]
        game = dict(Seed=1, EventsSeat1=[], SiblingGroups=[
            dict(Seat=1, RootEventCursor=0, RootState={}, Candidates=candidates)])

        def scores(teacher, weight=.5):
            args = SimpleNamespace(delta_teacher=teacher, delta_teacher_lambda=weight)
            return [(index, score) for group in delta_groups(game, args) for index, _, score in group.candidates]

        for teacher in ("blend_q_v63", "blend_static_minimax", "blend_static_reply_raw"):
            for weight, expected in ((0, [2, 4, 6]), (.5, [4, 3, 5]), (1, [6, 2, 4])):
                with self.subTest(teacher=teacher, weight=weight):
                    self.assertEqual(scores(teacher, weight), list(enumerate(expected)))
            for weight in (-.01, 1.01, math.nan):
                with self.assertRaisesRegex(ValueError, r"\[0, 1\]"):
                    scores(teacher, weight)
        for teacher in ("search_q", "v63_minimax", "v63_reply_raw"):
            self.assertEqual(scores(teacher), [(0, 30), (1, 10), (2, 20), (4, 0)])
        self.assertEqual(scores("v63_static"), [(0, 2), (1, 4), (2, 6), (3, 8), (5, 10)])
        self.assertEqual(scores("blend_v_v63", .5), [(0, 2), (1, 3), (2, 4), (3, 5), (5, 6)])
        self.assertEqual(scores("neural_h"), [(i, 2) for i in range(6)])
        self.assertEqual(scores("v63_deep"), [(i, -3) for i in range(6)])
        candidates[0]["TeacherV63ReplyRaw"] = candidates[1]["TeacherV63ReplyRaw"] = 20
        self.assertEqual(scores("blend_static_reply_raw", 1), [(0, 2), (1, 4), (2, 6)])
        candidates[0]["TeacherV63Static"] = candidates[1]["TeacherV63Static"] = candidates[2]["TeacherV63Static"] = 2
        self.assertEqual(scores("blend_static_minimax", 1), [(0, 2), (1, 2), (2, 2)])
        candidates[1]["TeacherV63Minimax"] = candidates[2]["TeacherV63Minimax"] = None
        self.assertEqual(scores("blend_static_minimax", 0), [])

    def test_aux_loss_weight_metrics_and_independent_groups_in_both_cli_modes(self):
        torch.set_num_threads(1)
        torch.manual_seed(202)
        config = AutoConfig(sem_dim=8, emb_dim=8, d_model=16, n_heads=2, ffn_dim=32, history_layers=1,
                            state_layers=1, policy_hidden=16, value_hidden=24, n_plan_tokens=1,
                            dropout=0.0, value_dropout=0.0, use_omniscient_critic=False, use_delta_head=True)
        model = AutoStoneNet(1, config)

        def state(feature):
            return dict(OwnDeck=[], OppPlayed=[], Tokens=[], Dense108=[feature], Turn=1)

        def game(seed, primary, group_count):
            root = state(seed / 30)
            actions = [dict(ActionType=i, SourceTokenIdx=-1, TargetTokenIdx=-1, Position=0, ChooseOne=0,
                            **dict.fromkeys(ACTION_FLAGS, 0)) for i in (0, 1)]
            siblings = [dict(Seat=1, Turn=2 if primary and version > 1 else 1,
                             RootEventCursor=0, RootState=root, Candidates=[
                dict(EotState=state(seed / 30 + .1 * version * i), DeltaEvents=[], IsTerminal=False,
                     TeacherV63Static=.3 * i if primary and i < 2 else None,
                     TeacherV63ReplyRaw=-.2 * i if i > 0 else None) for i in range(3)])
                for version in range(1, group_count + 1)]
            return dict(Seed=seed, Winner=1, Turns=1, EventsSeat1=[], EventsSeat2=[], SiblingGroups=siblings,
                        Steps=[dict(Seat=1, State=root, Actions=actions, ChosenIdx=0,
                                    SearchQ=[.8, -.6], SearchVisits=[4, 2], RootValueLogit=0.0)],
                        EotSamples=[dict(Seat=1, State=root, Turn=1, EventCursor=0)])

        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            init, data = tmp / "init.pt", tmp / "rollout-0001.jsonl"
            save_checkpoint(init, model, {})
            games = [game(1, True, 3), game(2, False, 2), game(10, True, 3), game(20, False, 2)]
            data.write_text("".join(json.dumps(item) + "\n" for item in games), encoding="utf-8")
            for mode, opts in (("delta-ft", ["--data", str(data), "--epochs", "1", "--batch-groups", "8",
                                             "--delta-w-vf", "0", "--policy-kl-weight", "0"]),
                               ("exit", ["--offline-dirs", str(tmp), "--update-epochs", "1", "--batch-games", "2",
                                         "--delta-max-groups-per-step", "2", "--delta-turn-normalize"])):
                with self.subTest(mode=mode):
                    out = tmp / mode
                    argv = ["train_autostone.py", mode, "--device", "cpu", "--init", str(init), "--out", str(out),
                            "--delta-teacher", "v63_static", "--delta-w-adv", ".7", "--delta-aux-weight", "0.5",
                            "--delta-aux-tau", ".2", "--delta-aux-teacher", "v63_reply_raw", *opts]
                    gradients, measurements = {None: [], .2: []}, {None: [], .2: []}

                    def record_loss(net, groups, vocab, args, metrics=False, *, teacher_tau=None):
                        result = delta_sibling_loss(net, groups, vocab, args, metrics, teacher_tau=teacher_tau)
                        batch_weight = sum(g.weight for g in groups)
                        if metrics:
                            measurements[teacher_tau].append((result[0].item(), batch_weight, result[2], result[3]))
                        else:
                            parameter = next(net.delta_adv_head.parameters())
                            grad, = torch.autograd.grad(result[0], parameter, retain_graph=True)
                            gradients[teacher_tau].append((len(groups), batch_weight, grad))
                        return result

                    def verify_step(net, optimizer, device):
                        def average(tau):
                            items = gradients[tau]
                            return sum(w * grad for _, w, grad in items) / sum(w for _, w, _ in items)

                        self.assertEqual([n for n, _, _ in gradients[None]], [3] if mode == "delta-ft" else [2, 1])
                        self.assertEqual([n for n, _, _ in gradients[.2]], [5] if mode == "delta-ft" else [2, 2, 1])
                        aux_gradient = average(.2)
                        self.assertGreater(torch.linalg.vector_norm(aux_gradient).item(), 0)
                        torch.testing.assert_close(next(net.delta_adv_head.parameters()).grad,
                                                   .7 * average(None) + .5 * aux_gradient, atol=1e-7, rtol=1e-5)
                        return finish_optimizer_step(net, optimizer, device)

                    with patch.object(sys, "argv", argv), patch("train_autostone.delta_sibling_loss", record_loss), \
                            patch("train_autostone.finish_optimizer_step", side_effect=verify_step) as step:
                        main()
                    self.assertEqual(step.call_count, 1)
                    metrics, = rows(out / f"{mode}-log.jsonl")
                    phases = ("",) if mode == "delta-ft" else ("pre_", "post_")
                    for tau, prefix, legacy_count in ((None, "val_", 3), (.2, "val_aux_", 5)):
                        measured_chunks = 1 if mode == "delta-ft" else (legacy_count + 1) // 2
                        total_weight = legacy_count if mode == "delta-ft" else (2 if tau is None else 3)
                        self.assertEqual(len(measurements[tau]), len(phases) * measured_chunks)
                        for i, phase in enumerate(phases):
                            values = measurements[tau][i * measured_chunks:(i + 1) * measured_chunks]
                            self.assertEqual(sum(w for _, w, _, _ in values), total_weight)
                            self.assertAlmostEqual(metrics[phase + prefix + "list_loss"],
                                                   sum(x * w for x, w, _, _ in values) / total_weight)
                            self.assertEqual(metrics[phase + prefix + "pair_acc"],
                                             sum(hits for _, _, hits, _ in values) / sum(pairs for _, _, _, pairs in values))
                    for phase in phases:
                        self.assertAlmostEqual(metrics[phase + "val_delta_loss"],
                                               .7 * metrics[phase + "val_list_loss"] + .5 * metrics[phase + "val_aux_list_loss"])
                    if mode == "exit":
                        self.assertIs(metrics["delta_turn_normalize"], True)
                        self.assertEqual(metrics["val_aux_list_loss"], metrics["post_val_aux_list_loss"])
                        self.assertEqual(metrics["val_aux_pair_acc"], metrics["post_val_aux_pair_acc"])

    def test_all_minimax_one_seed_on_cpu(self):
        worker = EXP / "bin/snap-v8-13/Experiment.dll"
        local_dotnet = Path.home() / ".dotnet" / ("dotnet.exe" if os.name == "nt" else "dotnet")
        dotnet = str(local_dotnet) if local_dotnet.is_file() else shutil.which("dotnet")
        if not worker.is_file() or not dotnet:
            self.skipTest("The snap-v8-13 worker and .NET runtime are required")
        parser = argparse.ArgumentParser()
        add_reply_search_options(parser)
        search = nondefault_search_options(parser.parse_args(["--sibling-log", "first", "--sibling-teacher", "all_minimax"]))
        torch.set_num_threads(1)
        torch.manual_seed(561)
        config = AutoConfig(sem_dim=8, emb_dim=8, d_model=16, n_heads=2, ffn_dim=32, history_layers=1,
                            state_layers=1, policy_hidden=16, value_hidden=24, n_plan_tokens=1,
                            dropout=0.0, value_dropout=0.0, use_omniscient_critic=False)
        cpu = SimpleNamespace(port=0, device="cpu", bf16=False, compile=False)
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"CUDA_VISIBLE_DEVICES": "-1"}):
            init, output = Path(directory) / "model.pt", Path(directory) / "rollout.jsonl"
            save_checkpoint(init, AutoStoneNet(4, config), {"GAME_005": 1, "UNKNOWN_SECRET": 2, "CS2_102": 3})
            with gpu_server(cpu, init) as port:
                result = subprocess.run([dotnet, str(worker), "autostone-rollout", "first=6942100", "seeds=1",
                                         "rollout_k=16", "gumbel_m=8", "gumbel_scale=0", "lethal_k=0", "lethal_ms=0",
                                         "temp=0", "mull_draws=1", "workers=1", "include_privileged=0", "reply_nodes=12",
                                         f"model=gpu:127.0.0.1:{port}/0", f"out={output}",
                                         *(f"{key}={value}" for key, value in search.items())],
                                        cwd=EXP, text=True, capture_output=True, encoding="utf-8", errors="replace", timeout=180)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            games = rows(output)
        self.assertEqual(len(games), 2)
        groups = [group["Candidates"] for game in games for group in game.get("SiblingGroups", [])]
        self.assertTrue(any(len(group) > 6 for group in groups), [len(group) for group in groups])
        for group in groups:
            for i, cand in enumerate(group):
                for field in ("TeacherV63Minimax", "TeacherV63ReplyRaw"):
                    if i < 6:
                        self.assertTrue(math.isfinite(cand[field]), (i, field))
                        if cand["IsTerminal"]:
                            self.assertEqual(cand[field], {0: -1e6, .5: 0, 1: 1e6}[cand["TerminalOutcome"]])
                    else:
                        self.assertNotIn(field, cand)
                for field in ("TeacherH", "TeacherV63Static"):
                    self.assertTrue(math.isfinite(cand[field]), field)
                self.assertEqual("TeacherV63Deep" in cand, i < 4)


class NeuralReplyTeacherTests(unittest.TestCase):
    def test_teacher_filtering_and_scale_matched_blends(self):
        def candidate(i, static, q, **extra):
            return dict(dict(EotState=i, DeltaEvents=[], IsTerminal=False, TeacherV63Static=static, SearchQ=q), **extra)

        candidates = [
            candidate(0, 2, 10, TeacherNeuralReply=30),
            candidate(1, 4, 20, TeacherNeuralReply=10),
            candidate(2, 6, 30, TeacherNeuralReply=20),
            candidate(3, 8, 40),
            candidate(4, 10, 50, TeacherNeuralReply=None),
            candidate(5, 12, 60, TeacherNeuralReply=math.nan),
            candidate(6, 14, 70, TeacherNeuralReply=math.inf),
            candidate(7, 16, 80, TeacherNeuralReply=1e5),
            candidate(8, 18, 90, TeacherNeuralReply=5, IsTerminal=True),
            candidate(9, math.nan, None, TeacherNeuralReply=0),
        ]
        game = dict(Seed=1, EventsSeat1=[], SiblingGroups=[
            dict(Seat=1, RootEventCursor=0, RootState={}, Candidates=candidates)])

        def scores(teacher, weight=.5):
            args = SimpleNamespace(delta_teacher="v63_static", delta_teacher_lambda=weight)
            return [(index, score) for group in delta_groups(game, args, teacher=teacher) for index, _, score in group.candidates]

        self.assertEqual(scores("neural_reply"), [(0, 30), (1, 10), (2, 20), (9, 0)])
        for teacher, expected in (
            ("blend_static_neural_reply", ([2, 4, 6], [4, 3, 5], [6, 2, 4])),
            ("blend_q_neural_reply", ([10, 20, 30], [20, 15, 25], [30, 10, 20])),
        ):
            for weight, target in zip((0, .5, 1), expected):
                with self.subTest(teacher=teacher, weight=weight):
                    self.assertEqual(scores(teacher, weight), list(enumerate(target)))
            for weight in (-.01, 1.01, math.nan):
                with self.subTest(teacher=teacher, weight=weight), self.assertRaisesRegex(ValueError, r"\[0, 1\]"):
                    scores(teacher, weight)
        candidates[0]["TeacherNeuralReply"] = candidates[1]["TeacherNeuralReply"] = 20
        self.assertEqual(scores("blend_q_neural_reply", 1), [(0, 10), (1, 20), (2, 30)])
        candidates[0]["TeacherNeuralReply"] = candidates[1]["TeacherNeuralReply"] = None
        self.assertEqual(scores("blend_static_neural_reply", 0), [])
        self.assertEqual(scores("blend_q_neural_reply", 0), [])

    def test_neural_delta_reply_and_sibling_teachers_on_cpu(self):
        worker = EXP / "bin/snap-v8-16/Experiment.dll"
        local_dotnet = Path.home() / ".dotnet" / ("dotnet.exe" if os.name == "nt" else "dotnet")
        dotnet = str(local_dotnet) if local_dotnet.is_file() else shutil.which("dotnet")
        if not worker.is_file() or not dotnet:
            self.skipTest("The snap-v8-16 worker and .NET runtime are required")

        def run(mode, *options):
            result = subprocess.run([dotnet, str(worker), mode, *options], cwd=EXP, text=True,
                                    capture_output=True, encoding="utf-8", errors="replace", timeout=180)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return json.loads(result.stdout.splitlines()[-1])

        parser = argparse.ArgumentParser()
        add_reply_search_options(parser)
        torch.set_num_threads(1)
        torch.manual_seed(561)
        config = AutoConfig(sem_dim=8, emb_dim=8, d_model=16, n_heads=2, ffn_dim=32, history_layers=1,
                            state_layers=1, policy_hidden=16, value_hidden=24, n_plan_tokens=1,
                            dropout=0.0, value_dropout=0.0, use_omniscient_critic=False, use_delta_head=True)
        cpu = SimpleNamespace(port=0, device="cpu", bf16=False, compile=False)
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"CUDA_VISIBLE_DEVICES": "-1"}):
            tmp = Path(directory)
            init = tmp / "model.pt"
            save_checkpoint(init, AutoStoneNet(4, config), {"GAME_005": 1, "UNKNOWN_SECRET": 2, "CS2_102": 3})
            with gpu_server(cpu, init) as port:
                for eot, teacher in (("delta", "all_neural_reply"), ("neural", "neural_reply")):
                    with self.subTest(eot=eot, teacher=teacher):
                        output = tmp / f"{teacher}.jsonl"
                        options = parser.parse_args([
                            "--eot-eval", eot, "--reply-mode", "neural_delta", "--reply-top", "4", "--reply-w", "2",
                            "--reply-nodes", "32", "--reply-blend", ".5", "--reply-update-q", "1",
                            "--sibling-log", "first", "--sibling-teacher", teacher,
                            *(["--v63-unistone", str(tmp / "missing-v63.json")] if eot == "neural" else []),
                        ])
                        search = dict(nondefault_search_options(options), reply_top=options.reply_top, reply_w=options.reply_w)
                        stats = run("autostone-rollout", "first=6942100", "seeds=1", "rollout_k=16", "gumbel_m=8",
                                    "gumbel_scale=0", "lethal_k=0", "lethal_ms=0", "temp=0", "mull_draws=1", "workers=1",
                                    "include_privileged=0", f"model=gpu:127.0.0.1:{port}/0", f"out={output}",
                                    *(f"{key}={value}" for key, value in search.items()))
                        self.assertEqual((stats["games"], stats["errors"]), (2, 0), stats)
                        games = rows(output)
                        searched = [step for game in games for step in game["Steps"] if any(step.get("SearchVisits", []))]
                        self.assertTrue(searched)
                        self.assertTrue(all(math.isfinite(q) for step in searched for q in step["SearchQ"]))
                        groups = [group["Candidates"] for game in games for group in game.get("SiblingGroups", [])]
                        self.assertTrue(any(not cand["IsTerminal"] for group in groups for cand in group[:6]))
                        for group in groups:
                            for i, cand in enumerate(group):
                                if i < 6:
                                    self.assertTrue(math.isfinite(cand["TeacherNeuralReply"]))
                                    if cand["IsTerminal"]:
                                        self.assertEqual(cand["TeacherNeuralReply"],
                                                         {0: -1e6, .5: 0, 1: 1e6}[cand["TerminalOutcome"]])
                                else:
                                    self.assertNotIn("TeacherNeuralReply", cand)
                                if teacher == "all_neural_reply":
                                    self.assertTrue(math.isfinite(cand["TeacherV63Static"]))
                                else:
                                    self.assertNotIn("TeacherV63Static", cand)
                                for field in ("TeacherH", "TeacherV63Deep", "TeacherV63Minimax", "TeacherV63ReplyRaw"):
                                    self.assertNotIn(field, cand)
            self.assertEqual(run("autostone-plan-verify"), dict(
                strict_plan_key=True, cache_indexing=True, q_agg_verify=True, q_norm_verify=True,
                reply_beam_verify=True, reply_gate_verify=True, v63_swap_parts_verify=True, neural_h_verify=True))


class Stage3Stage4Tests(unittest.TestCase):
    def test_delta_arch_v2(self):
        self.addCleanup(torch.set_num_threads, torch.get_num_threads())
        torch.set_num_threads(1)
        torch.manual_seed(682)
        config = AutoConfig(sem_dim=8, emb_dim=8, d_model=16, n_heads=2, ffn_dim=32, history_layers=1,
                            state_layers=1, policy_hidden=16, value_hidden=24, n_plan_tokens=1,
                            dropout=0.0, value_dropout=0.0, use_omniscient_critic=False, use_delta_head=True)
        vocab = {"A": 1, "B": 2}
        initial = AutoStoneNet(len(vocab) + 1, config).eval()

        def state(value, cards):
            tokens = [dict(CardId=card, Zone=1, Slot=i, Attrs=[value, i]) for i, card in enumerate(cards)]
            return dict(OwnDeck=[], OppPlayed=[], Tokens=tokens, Dense108=[value])

        root = state(0., ["A", "B"])
        eots = [state(1., ["B"]), state(-1., ["A", "B"]), state(0.5, [])]
        samples = [(s, []) for s in [root, *eots]]
        batch = pack_samples(samples, initial, vocab)

        def predictions(model):
            output = model(batch, return_rep=True)
            rep = output["state_rep"]
            roots = torch.zeros(len(eots), dtype=torch.long)
            tokens = ()
            if model.delta_xattn is not None:
                tok, mask = output["tok_rep"], output["tok_mask"]
                tokens = (tok[roots], mask[roots], tok[1:], mask[1:])
            adv = model.predict_delta_adv(rep[roots], rep[1:], *tokens)
            return adv, output["value_logit"][1:]

        def delta_options(path):
            settings = torch.load(path, map_location="cpu", weights_only=True)["config"]
            return {key: settings[key] for key in ("use_delta_head", "delta_arch") if key in settings}

        with tempfile.TemporaryDirectory() as tmp:
            v1_path, v2_path, no_head_path = (Path(tmp) / name for name in ("v1.pt", "v2.pt", "no-head.pt"))
            save_checkpoint(v1_path, initial, vocab)
            self.assertEqual(delta_options(v1_path), {"use_delta_head": True})
            v1, _ = load_checkpoint(v1_path, "cpu", delta_arch=1)
            self.assertEqual(v1.config.delta_arch, 1)
            self.assertIsNone(v1.delta_xattn)
            model, restored_vocab = load_checkpoint(v1_path, "cpu", delta_arch=2)
            self.assertEqual(restored_vocab, vocab)
            self.assertEqual(model.config.delta_arch, 2)
            model.eval()
            with torch.no_grad():
                expected, _ = predictions(initial)
                torch.testing.assert_close(predictions(v1.eval())[0], expected, atol=1e-6, rtol=0)
                torch.testing.assert_close(predictions(model)[0], expected, atol=1e-6, rtol=0)
            rep = torch.zeros(1, 2 * config.d_model)
            with self.assertRaisesRegex(ValueError, "delta_arch>=2 requires root/eot token representations and masks"):
                model.predict_delta_adv(rep, rep)
            with self.assertRaisesRegex(ValueError, "Unsupported delta_arch"):
                load_checkpoint(v1_path, "cpu", delta_arch=3)
            no_head = AutoStoneNet(len(vocab) + 1, replace(config, use_delta_head=False, delta_arch=2))
            save_checkpoint(no_head_path, no_head, vocab)
            self.assertEqual(delta_options(no_head_path), {})
            attached, _ = load_checkpoint(no_head_path, "cpu", delta_arch=2)
            self.assertIsNotNone(attached.delta_adv_head)
            self.assertIsNotNone(attached.delta_xattn)

            model.requires_grad_(False)
            residual = model.delta_xattn.train().requires_grad_(True)
            tracked = [residual.fwd_attn.qkv.weight, residual.bwd_attn.qkv.weight,
                       residual.head[2].weight, residual.head[-1].weight]
            before = [parameter.detach().clone() for parameter in tracked]
            groups = [DeltaGroup(root, [], 0, [(s, [], score) for s, score in zip(eots, (1., -1., 0.))])]
            args = SimpleNamespace(device="cpu", bf16=False, delta_teacher_tau=.5, delta_student_tau=1.)
            optimizer = torch.optim.Adam(residual.parameters(), lr=.02)
            for step in range(2):
                optimizer.zero_grad()
                loss, *_ = delta_sibling_loss(model, groups, vocab, args)
                if step == 0:
                    initial_loss = loss.item()
                loss.backward()
                optimizer.step()
            with torch.no_grad():
                self.assertLess(delta_sibling_loss(model, groups, vocab, args)[0].item(), initial_loss)
            for parameter, original in zip(tracked, before):
                self.assertFalse(torch.equal(parameter, original))

            root_mask = torch.tensor([[False, False], [True, True], [False, False], [True, True]])
            eot_mask = torch.tensor([[True, False], [False, False], [False, False], [True, True]])
            for dtype in (torch.float32, torch.bfloat16):
                with self.subTest(dtype=dtype):
                    root_tok = torch.randn(4, 2, config.d_model, dtype=dtype, requires_grad=True)
                    eot_tok = torch.randn_like(root_tok, requires_grad=True)
                    residual.zero_grad(set_to_none=True)
                    with torch.autocast("cpu", dtype=torch.bfloat16, enabled=dtype == torch.bfloat16):
                        adv = residual(root_tok, root_mask, eot_tok, eot_mask)
                    self.assertEqual(adv.shape, (4,))
                    self.assertEqual(adv.dtype, torch.float32)
                    self.assertTrue(torch.isfinite(adv).all())
                    adv.sum().backward()
                    for grad in (root_tok.grad, eot_tok.grad, residual.head[-1].weight.grad):
                        self.assertTrue(torch.isfinite(grad).all())
                    for parameter in residual.parameters():
                        if parameter.grad is not None:
                            self.assertTrue(torch.isfinite(parameter.grad).all())

            with torch.no_grad():
                residual.head[-1].bias.fill_(0.5)
                empty_tok = root_tok[:, :0]
                empty_mask = root_mask[:, :0]
                empty_adv = residual(empty_tok, empty_mask, empty_tok, empty_mask)
                torch.testing.assert_close(empty_adv, torch.zeros(4), atol=0, rtol=0)

            model.eval()
            save_checkpoint(v2_path, model, vocab)
            self.assertEqual(delta_options(v2_path), {"use_delta_head": True, "delta_arch": 2})
            with self.assertRaisesRegex(ValueError, "Cannot downgrade delta_arch checkpoint"):
                load_checkpoint(v2_path, "cpu", delta_arch=1)
            reloaded, _ = load_checkpoint(v2_path, "cpu")
            self.assertEqual(reloaded.config.delta_arch, 2)
            with torch.inference_mode():
                adv, values = predictions(model)
                torch.testing.assert_close(predictions(reloaded.eval())[0], adv, rtol=0, atol=1e-6)
                self.assertGreater((adv - expected).abs().max().item(), 1e-5)
            worker = InferenceWorker("cpu", bf16=False, compile_model=False)
            self.addCleanup(worker.close)
            worker.reload(0, v2_path)
            with AutoServer(("127.0.0.1", 0), worker) as server:
                thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .01})
                thread.start()
                try:
                    request = struct.pack("<BBH", 4, 0, len(eots))
                    request += b"".join(wire_state(s, e, model, vocab) for s, e in samples)
                    response = rpc(server.server_address[1], request)
                finally:
                    server.shutdown()
                    thread.join()
            self.assertEqual(response[0], 4, response)
            actual = np.frombuffer(response, dtype="<f4", offset=1).reshape(2, len(eots))
            np.testing.assert_allclose(actual, torch.stack((adv, values)).numpy(), atol=1e-5, rtol=0)

    def test_listwise_averages_groups_and_counts_only_decidable_pairs(self):
        a = torch.tensor([3., 1., -3., 2., 2.])
        t = torch.tensor([5., 0., -10., 3., 3.00001])
        loss, top, hits, count = delta_listwise(a, t, [0, 3, 5], .5, 1., metrics=True)
        first = -(torch.softmax((t[:3] - t[:3].max()) / .5, 0) * torch.log_softmax(a[:3], 0)).sum()
        torch.testing.assert_close(loss, (first + math.log(2)) / 2)
        self.assertEqual((top, hits, count), (1, 3, 3))
        loss, top, hits, count = delta_listwise(a, t, [0, 3, 5], .5, 1., metrics=True, group_weights=[1., .5])
        torch.testing.assert_close(loss, (first + .5 * math.log(2)) / 1.5)
        self.assertEqual((top, hits, count), (1, 3, 3))

    @staticmethod
    def repeated_search_game():
        def state(feature, turn):
            return dict(OwnDeck=[], OppPlayed=[], Tokens=[], Dense108=[feature], Turn=turn)

        groups = []
        for seat, turn in [(1, 1), (1, 2), (1, 2), (1, 2), (2, 2), (2, 2)]:
            scores = (1., 0.) if turn == 1 else (0., 1.)
            group = dict(Seat=seat, RootEventCursor=0, RootState=state(0., 1), Candidates=[
                dict(EotState=state(feature, turn), DeltaEvents=[], SearchQ=score, IsTerminal=False)
                for feature, score in zip((-.5, .5), scores)])
            if turn == 2:
                group["Turn"] = turn
            groups.append(group)
        groups.append(dict(groups[1], Candidates=groups[1]["Candidates"][:1]))
        return dict(Seed=1, EventsSeat1=[], EventsSeat2=[], SiblingGroups=groups)

    def test_delta_groups_count_valid_groups_per_seat_and_turn(self):
        game = self.repeated_search_game()
        args = SimpleNamespace(delta_teacher="search_q", delta_teacher_lambda=1., delta_turn_normalize=False)
        self.assertEqual([g.weight for g in delta_groups(game, args)], [1.] * 6)
        args.delta_turn_normalize = True
        self.assertEqual([g.weight for g in delta_groups(game, args)], [1., 1 / 3, 1 / 3, 1 / 3, .5, .5])

    def test_delta_weighted_backward_matches_unchunked_loss(self):
        torch.set_num_threads(1)
        torch.manual_seed(789)
        config = AutoConfig(sem_dim=8, emb_dim=8, d_model=16, n_heads=2, ffn_dim=32, history_layers=1,
                            state_layers=1, policy_hidden=16, value_hidden=24, n_plan_tokens=1,
                            dropout=0.0, value_dropout=0.0, use_omniscient_critic=False, use_delta_head=True)
        model = AutoStoneNet(1, config).eval()
        args = SimpleNamespace(device="cpu", bf16=False, delta_teacher="search_q", delta_teacher_lambda=1.,
                               delta_turn_normalize=True, delta_max_groups_per_step=2,
                               delta_teacher_tau=.5, delta_student_tau=1.)
        game = self.repeated_search_game()
        groups = list(delta_groups(game, args))
        loss = delta_sibling_loss(model, groups, {}, args)[0]
        scale = .7
        (scale * loss).backward()
        expected = {name: p.grad.clone() for name, p in model.named_parameters() if p.grad is not None}

        model.zero_grad(set_to_none=True)
        chunked_loss = backward_delta_groups(model, groups, {}, args, scale)
        self.assertAlmostEqual(chunked_loss, loss.item(), places=6)
        for name, parameter in model.named_parameters():
            if name in expected:
                torch.testing.assert_close(parameter.grad, expected[name], rtol=1e-5, atol=1e-5, msg=name)
            else:
                self.assertIsNone(parameter.grad, name)

        model.zero_grad(set_to_none=True)
        args.delta_turn_normalize = False
        unweighted = list(delta_groups(game, args))
        (scale * delta_sibling_loss(model, unweighted, {}, args)[0]).backward()
        self.assertTrue(any((p.grad - expected[name]).abs().max().item() > 1e-5
                            for name, p in model.named_parameters() if name in expected))

    def test_delta_ft_streams_directory_and_multiple_files_with_exact_validation(self):
        torch.set_num_threads(1)
        config = AutoConfig(sem_dim=8, emb_dim=8, d_model=16, n_heads=2, ffn_dim=32, history_layers=1,
                            state_layers=1, policy_hidden=16, value_hidden=24, n_plan_tokens=1,
                            dropout=0.0, value_dropout=0.0, use_omniscient_critic=False, use_delta_head=True)
        args = SimpleNamespace(device="cpu", bf16=False, batch_groups=4, batch_games=3,
                               delta_teacher="search_q", delta_teacher_lambda=1., delta_teacher_tau=.5,
                               delta_student_tau=1., in_turn_vf_weight=.25, turn0_weight=1.5,
                               freeze_trunk=False, policy_kl_weight=.1, value_anchor_weight=0.)

        def game(seed, i):
            def state(value):
                return dict(OwnDeck=[], OppPlayed=[], Tokens=[], Dense108=[value], Turn=1)

            root = state(i / 35)
            actions = [dict(ActionType=action, SourceTokenIdx=-1, TargetTokenIdx=-1, Position=0, ChooseOne=0,
                            **dict.fromkeys(ACTION_FLAGS, 0)) for action in (0, 1)]
            siblings = dict(Seat=1, RootEventCursor=0, RootState=root, Candidates=[
                dict(EotState=state(i / 35 + score), DeltaEvents=[], SearchQ=score, IsTerminal=False)
                for score in (0., 1.)])
            return dict(Seed=seed, Winner=1 + i % 2, EventsSeat1=[], EventsSeat2=[], Turns=2,
                        Steps=[dict(Seat=1, State=root, Actions=actions, ChosenIdx=0)],
                        EotSamples=[dict(Seat=1, State=root)], SiblingGroups=[siblings] * (1 + i % 3))

        @torch.no_grad()
        def in_memory_metrics(model, initial, games, groups):
            list_sum = weight_sum = top1 = hits = pairs = 0
            batch_size = 1 if args.delta_turn_normalize else args.batch_groups
            for batch in batches(groups, batch_size):
                loss, top, hit, count = delta_sibling_loss(model, batch, {}, args, metrics=True)
                batch_weight = sum(g.weight for g in batch)
                list_sum += batch_weight * loss.item()
                weight_sum += batch_weight
                top1 += top
                hits += hit
                pairs += count
            labels, scores = [], []
            eot_vf = kl_sum = kl_count = 0
            anchor_sum = anchor_count = 0
            for batch in batches(games, args.batch_games):
                _, _, kl, _, anchor_mse, (losses, outcomes, logits) = delta_trajectory_losses(
                    model, initial, batch, {}, args, measure_anchor=True)
                eot_vf += losses.sum().item()
                labels.extend(outcomes.tolist())
                scores.extend(logits.tolist())
                kl_sum += kl.sum().item()
                kl_count += len(kl)
                anchor_sum += anchor_mse.sum().item()
                anchor_count += anchor_mse.numel()
            return dict(val_list_loss=list_sum / weight_sum, val_top1_acc=top1 / len(groups),
                        val_pair_acc=hits / pairs, val_eot_vf=eot_vf / len(labels),
                        val_eot_auc=binary_auc(labels, scores),
                        val_policy_kl=kl_sum / kl_count if kl_count else None,
                        val_value_anchor_mse=anchor_sum / anchor_count if anchor_count else None)

        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"CUDA_VISIBLE_DEVICES": "-1"}):
            tmp = Path(directory)
            data = tmp / "data"
            data.mkdir()
            files = [data / f"shard-{i}.jsonl" for i in range(2)]
            records = [game(10 * i + split, i) for i in range(35) for split in (0, 1)]
            records[1:1] = [dict(Seed=501, Winner=1), dict(Winner=3)]
            for path, shard in zip(files, (records[:35], records[35:])):
                path.write_text("\n" + "\n".join(json.dumps(row) for row in shard), encoding="utf-8-sig", newline="\r\n")
            initial_path = tmp / "initial.pt"
            save_checkpoint(initial_path, AutoStoneNet(1, config), {})
            initial, _ = load_checkpoint(initial_path, "cpu")
            initial.eval()
            val_games = [row for row in read_games(files) if row["Seed"] % 10 == 0]
            for name, inputs, reference, options in (
                ("directory", [data], initial, ()),
                ("files", files, initial, ("--delta-w-vf", "0", "--value-anchor-weight", "0.5",
                                           "--policy-kl-weight", "0.2", "--delta-turn-normalize")),
                ("no-reference", [data], None, ("--delta-w-vf", "0", "--policy-kl-weight", "0")),
            ):
                with self.subTest(input=name):
                    args.delta_turn_normalize = "--delta-turn-normalize" in options
                    val_groups = [group for row in val_games for group in delta_groups(row, args)]
                    out = tmp / name
                    argv = ["train_autostone.py", "delta-ft", "--device", "cpu", "--epochs", "1",
                            "--batch-groups", "4", "--batch-games", "3", "--delta-teacher", "search_q",
                            "--init", str(initial_path), "--out", str(out), "--data", *map(str, inputs),
                            *options]
                    with patch.object(sys, "argv", argv), patch("train_autostone.load_indexed_games",
                                                              wraps=load_indexed_games) as load:
                        main()
                    self.assertEqual([len(call.args[0]) for call in load.call_args_list], [32, 3, 32, 3])
                    metrics, = rows(out / "delta-ft-log.jsonl")
                    self.assertEqual((metrics["train_groups"], metrics["val_groups"]), (len(val_groups), len(val_groups)))
                    model, _ = load_checkpoint(out / "final.pt", "cpu")
                    expected = in_memory_metrics(model.eval(), reference, val_games, val_groups)
                    if args.delta_turn_normalize:
                        self.assertIs(metrics["delta_turn_normalize"], True)
                        self.assertAlmostEqual(metrics["val_list_loss"], expected.pop("val_list_loss"), places=6)
                    self.assertEqual({key: metrics[key] for key in expected}, expected)
                    self.assertTrue(math.isfinite(metrics["val_eot_vf"]))
                    self.assertTrue(math.isfinite(metrics["val_eot_auc"]))
                    if reference is not None:
                        self.assertTrue(math.isfinite(metrics["val_value_anchor_mse"]))
                    if name == "files":
                        self.assertGreater(metrics["val_value_anchor_mse"], 0.0)
                        self.assertLess(metrics["val_value_anchor_mse"], 0.01)

    def test_cpu_rollout_training_and_rpc(self):
        worker = EXP / "bin/Release/net10.0/Experiment.dll"
        local_dotnet = Path.home() / ".dotnet" / ("dotnet.exe" if os.name == "nt" else "dotnet")
        dotnet = str(local_dotnet) if local_dotnet.is_file() else shutil.which("dotnet")
        if not worker.is_file() or not dotnet:
            self.skipTest("Build Experiment.csproj with the .NET 10 SDK first")
        cpu = SimpleNamespace(port=0, device="cpu", bf16=False, compile=False)
        torch.set_num_threads(1)
        torch.manual_seed(561)
        config = AutoConfig(sem_dim=8, emb_dim=8, d_model=16, n_heads=2, ffn_dim=32, history_layers=1,
                            state_layers=1, policy_hidden=16, value_hidden=24, n_plan_tokens=1,
                            dropout=0.0, value_dropout=0.0, use_omniscient_critic=False)
        model = AutoStoneNet(4, config).eval()
        vocab = {"GAME_005": 1, "UNKNOWN_SECRET": 2, "CS2_102": 3}

        def run(*command, ok=True):
            result = subprocess.run(command, cwd=EXP.parent, text=True, capture_output=True,
                                    encoding="utf-8", errors="replace", timeout=180)
            if ok:
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                return result.stdout
            self.assertNotEqual(result.returncode, 0, result.stdout)
            return result.stderr

        def worker_run(mode, *options, **kwargs):
            return run(dotnet, str(worker), mode, *options, **kwargs)

        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"CUDA_VISIBLE_DEVICES": "-1"}):
            tmp = Path(directory)
            legacy, baseline, logged, out = (tmp / name for name in ("legacy.pt", "off.jsonl", "first.jsonl", "delta"))
            # A true legacy checkpoint has no use_delta_head entry in its config.
            save_checkpoint(legacy, model, vocab)
            checkpoint = torch.load(legacy, map_location="cpu", weights_only=True)
            self.assertNotIn("use_delta_head", checkpoint["config"])
            options = ("first=6942100", "rollout_k=4", "gumbel_m=4", "gumbel_scale=0",
                       "lethal_k=0", "lethal_ms=0", "temp=0", "mull_draws=1", "workers=1", "include_privileged=0")
            with gpu_server(cpu, legacy) as port:
                endpoint = f"model=gpu:127.0.0.1:{port}/0"
                self.assertFalse(control_rpc(port, "vocab")["has_delta_head"])
                self.assertIn(b"no delta advantage head", rpc(port, struct.pack("<BBH", 4, 0, 1)))
                for path, switches in ((baseline, ("sibling_log=off",)), (logged, ("sibling_log=first", "sibling_teacher=h"))):
                    stdout = worker_run("autostone-rollout", *options, "seeds=2", endpoint, f"out={path}", *switches)
                    self.assertEqual(json.loads(stdout.splitlines()[-1])["games"], 4)

            data, old = rows(logged), rows(baseline)
            self.assertEqual(len(data), 4)
            self.assertEqual(len(old), len(data))
            ratio = logged.stat().st_size / baseline.stat().st_size
            per_game_sizes = [len(after) / len(before) for before, after in
                              zip(baseline.read_bytes().splitlines(), logged.read_bytes().splitlines())]
            self.assertLess(max(per_game_sizes), 3)
            errors, pairs = [], []
            for game, original in zip(data, old):
                self.assertNotIn("SiblingGroups", original)
                self.assertEqual({k: v for k, v in game.items() if k != "SiblingGroups"}, original)
                groups = game["SiblingGroups"]
                self.assertTrue(groups)
                self.assertEqual(max(Counter((g["Seat"], g["Turn"]) for g in groups).values()), 1)
                for group in groups:
                    prefix = game[f"EventsSeat{group['Seat']}"][:group["RootEventCursor"]]
                    self.assertTrue(any(s["Seat"] == group["Seat"] and s["EventCursor"] == len(prefix)
                                        and s["State"] == group["RootState"] for s in game["Steps"]))
                    candidates = group["Candidates"]
                    self.assertTrue(2 <= len(candidates) <= 12)
                    self.assertEqual(len({c["PlanKey"] for c in candidates}), len(candidates))
                    self.assertEqual([c["SearchQ"] for c in candidates], sorted((c["SearchQ"] for c in candidates), reverse=True))
                    self.assertTrue(all(math.isfinite(c["TeacherH"]) for c in candidates))
                    self.assertTrue(all("TeacherV63Static" not in c and "TeacherV63Deep" not in c for c in candidates))
                    samples = [(c["EotState"], prefix + c["DeltaEvents"]) for c in candidates if not c["IsTerminal"]]
                    if not samples:
                        continue
                    pairs.append([(group["RootState"], prefix), *samples])
                    with torch.inference_mode():
                        logits = model(pack_samples(samples, model, vocab))["value_logit"].numpy()
                    expected = [c["VLogit"] for c in candidates if not c["IsTerminal"]]
                    errors.extend(abs(logits - expected))
            self.assertTrue(errors)
            self.assertLess(max(errors), 1e-4)
            print(f"Stage 3 CPU max V-logit error={max(errors):.3g}, JSONL size={ratio:.3f}x, "
                  f"largest game={max(per_game_sizes):.3f}x", flush=True)

            train_args = SimpleNamespace(delta_teacher="neural_h", delta_teacher_lambda=.25)
            groups = [g for game in data for g in delta_groups(game, train_args)][:3]
            _, offsets, roots, targets = pack_delta_groups(groups, vocab, "cpu", config)
            self.assertEqual(len(offsets), len(groups) + 1)
            self.assertEqual(roots.tolist(), [i for i, g in enumerate(groups) for _ in g.candidates])
            self.assertEqual(len(targets), offsets[-1])
            run(sys.executable, str(EXP / "train_autostone.py"), "--mode", "delta-ft", "--device", "cpu",
                "--epochs", "2", "--data", str(logged), "--init", str(legacy), "--out", str(out),
                "--delta-teacher", "neural_h", "--delta-teacher-lambda", ".25", "--lr", ".003",
                "--batch-groups", "4", "--batch-games", "1")
            first, second = rows(out / "delta-ft-log.jsonl")
            self.assertTrue(all(math.isfinite(m[k]) for m in (first, second) for k in
                                ("val_list_loss", "val_top1_acc", "val_pair_acc", "val_eot_vf",
                                 "val_eot_auc", "val_policy_kl")))
            self.assertLess(second["val_list_loss"], first["val_list_loss"], (first, second))
            best = out / "best.pt"
            for name in ("epoch-0001.pt", "epoch-0002.pt", "final.pt"):
                self.assertTrue((out / name).is_file())
            best_metrics = max((first, second), key=lambda m: (m["val_pair_acc"], -m["val_list_loss"]))
            self.assertEqual(torch.load(best, map_location="cpu", weights_only=True)["epoch"], best_metrics["epoch"])
            upgraded, vocab = load_checkpoint(best, "cpu")
            upgraded.eval()
            self.assertTrue(upgraded.config.use_delta_head)

            def check_delta(port, samples):
                count = len(samples) - 1
                request = struct.pack("<BBH", 4, 0, count) + b"".join(wire_state(s, e, upgraded, vocab) for s, e in samples)
                response = rpc(port, request)
                self.assertEqual(response[0], 4, response)
                self.assertEqual(len(response), 1 + 8 * count)
                adv, values = np.frombuffer(response, dtype="<f4", offset=1).reshape(2, count)
                with torch.inference_mode():
                    result = upgraded(pack_samples(samples, upgraded, vocab), return_rep=True)
                    rep = result["state_rep"]
                    expected = upgraded.predict_delta_adv(rep[:1].expand(count, -1), rep[1:]).numpy()
                gap = max(float(np.max(abs(adv - expected))), float(np.max(abs(values - result["value_logit"][1:].numpy()))))
                self.assertLess(gap, 1e-4)
                return gap

            with gpu_server(cpu, best) as port:
                self.assertTrue(control_rpc(port, "vocab")["has_delta_head"])
                with ThreadPoolExecutor(max_workers=4) as executor:
                    max_gap = max(executor.map(lambda group: check_delta(port, group), pairs[:8]))
                endpoint = f"model=gpu:127.0.0.1:{port}/0"
                invalid = worker_run("autostone-rollout", "eot_eval=delta", "q_norm=none", ok=False)
                self.assertIn("eot_eval=delta requires q_norm=minmax.", invalid)
                stdout = worker_run("autostone-rollout", *options, "seeds=1", endpoint, "eot_eval=delta", "q_norm=minmax",
                                    "delta_v_beta=0.25", f"out={tmp / 'delta-rollout.jsonl'}")
                self.assertEqual(json.loads(stdout.splitlines()[-1])["games"], 2)
                roots_path, scores_path = tmp / "roots.jsonl", tmp / "scores.jsonl"
                worker_run("autostone-srb-disagree", "fixture=1", "seeds=5", "target_roots=1", "rollout_k=2",
                           "b_eot_eval=neural_h", "b_eot_h_lambda=1", "score_s5=0", f"out={roots_path}")
                for evaluator in ("fixture=1", endpoint):
                    stdout = worker_run("autostone-srb-score-delta", evaluator, f"in={roots_path}", f"out={scores_path}",
                                        "delta_v_beta=0.25")
                    self.assertEqual(json.loads(stdout.splitlines()[0])["errors"], 0)
                    self.assertEqual(len(rows(scores_path)), 1)
                    self.assertTrue(all(math.isfinite(c["S6_Delta"]) for c in rows(scores_path)[0]["Candidates"]))
                stats = control_rpc(port, "stats")
                self.assertGreater(stats["4"]["calls"], 8)
            print(f"Stage 4 CPU validation loss={first['val_list_loss']:.6f} to {second['val_list_loss']:.6f}, "
                  f"max opcode-4 error={max_gap:.3g}", flush=True)


if __name__ == "__main__":
    unittest.main()
