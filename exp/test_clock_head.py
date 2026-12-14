import os
import json
from pathlib import Path
import socket
import struct
from threading import Thread
from unittest.mock import patch

import numpy as np
import pytest
import torch

import autostone_gpu_server as gpu
import train_clock_head as training
from train_autostone import (
    ACTION_FLAGS, AutoConfig, AutoStoneNet, clock_metrics, clock_metrics_from_logits, encode_events, encode_state,
    load_checkpoint, mask_eot_dead_features_row, pack_history, pack_states, save_checkpoint,
)


R5 = (Path(os.environ["AUTOSTONE_CLOCK_TEST_CKPT"])
      if os.environ.get("AUTOSTONE_CLOCK_TEST_CKPT") else Path("__unset_checkpoint__.pt"))
VOCAB = {"TAG_406": 1, "TEST_CARD": 2}


@pytest.fixture(autouse=True)
def single_thread():
    prior = torch.get_num_threads()
    torch.set_num_threads(1)
    yield
    torch.set_num_threads(prior)


def example(i):
    def dist(*turns):
        return dict(Counts=[turns.count(turn) for turn in range(10)], ValidWorlds=len(turns))

    dense = [0.0] * 128
    dense[1], dense[76] = i / 10, 3.0
    event = dict(EventType=6, IsOwn=1, TargetSide=0, TurnStep=0, Turn=i, Delta6=[0.0] * 6)
    tokens = [dict(CardId="TAG_406", Zone=6, Slot=1, Attrs=[1.0] * 44),
              dict(CardId="TEST_CARD", Zone=6, Slot=2, Attrs=[1.0] * 44,
                   CompIds=["TEST_CARD"], CompRoles=[1])]
    state = dict(Dense128=dense, OwnDeck=[dict(Id="TEST_CARD", Count=2)], OppPlayed=[], Tokens=tokens)
    goldfish_turns = () if i == 4 else (i, i + 1)
    survival_turns = (i + 1, 9)
    race = sum(a < b for a in goldfish_turns for b in survival_turns) / 4
    return dict(EotState=state, History=[event] * (i % 3 + 1), Goldfish=dist(*goldfish_turns),
                Survival=dist(*survival_turns), PWinRace=race, HasNextTurnOutcome=i != 3,
                NextSurvived=bool(i % 2), NextOwnHp=3 * i, NextOwnBoardCount=i, NextOwnBoardAtk=2 * i)


def tiny_model(**overrides):
    config = dict(sem_dim=8, emb_dim=8, d_model=16, n_heads=2, ffn_dim=32, history_layers=1,
                  state_layers=1, policy_hidden=16, value_hidden=16, use_delta_head=True, delta_arch=2)
    return AutoStoneNet(len(VOCAB) + 1, AutoConfig(**(config | overrides)))


def test_clock_math_and_masked_losses():
    gf = torch.tensor([[.25, 0, .5, 0, 0, 0, 0, 0, 0, .25], [0] * 9 + [1]])
    sv = torch.tensor([[.25, .25, .25, 0, 0, 0, 0, 0, 0, .25], [0] * 9 + [1]])
    metrics = clock_metrics(gf, sv)
    torch.testing.assert_close(metrics.goldfish_expected, torch.tensor([3.25, 9.0]), atol=0, rtol=0)
    torch.testing.assert_close(metrics.survival_expected, torch.tensor([3.0, 9.0]), atol=0, rtol=0)
    torch.testing.assert_close(metrics.goldfish_cdf, torch.tensor([[.25] + [.75] * 7, [0] * 8]), atol=0, rtol=0)
    torch.testing.assert_close(metrics.survival_cdf, torch.tensor([[.5] + [.75] * 7, [0] * 8]), atol=0, rtol=0)
    upper = torch.triu(gf.unsqueeze(-1) * sv.unsqueeze(-2), diagonal=1).sum((-1, -2))
    torch.testing.assert_close(metrics.pwin_race, upper, atol=0, rtol=0)
    assert metrics.pwin_race.tolist() == [.3125, 0]
    torch.testing.assert_close(clock_metrics_from_logits(gf.log(), sv.log()), metrics)

    output = {"goldfish_logits": torch.zeros(3, 10, requires_grad=True),
              "survival_logits": torch.zeros(3, 10, requires_grad=True),
              **{name: torch.zeros(3, requires_grad=True) for name in
                 ("survived_logit", "next_hp", "next_board_cnt", "next_board_atk")}}
    goldfish, survival = gf[[0, 1, 1]], sv[[0, 1, 1]]
    targets = dict(goldfish=goldfish, survival=survival, has_goldfish=torch.tensor([True, False, False]),
                   has_survival=torch.tensor([True, True, False]), has_outcome=torch.tensor([False, True, False]),
                   survived=torch.tensor([1., 1., 0.]), next_hp=torch.ones(3), next_board_cnt=torch.ones(3),
                   next_board_atk=torch.ones(3))
    loss = training.clock_loss(output, targets)
    uniform = torch.arange(2, 10) / 10
    expected = (2 * torch.tensor(10.).log() + (uniform - metrics.goldfish_cdf[0]).square().mean()
                + (uniform - metrics.survival_cdf).square().mean() + torch.tensor(2.).log() + 1.5)
    torch.testing.assert_close(loss, expected)
    loss.backward()
    assert output["goldfish_logits"].grad[1:].count_nonzero() == 0
    assert output["survival_logits"].grad[2].count_nonzero() == 0
    assert output["next_hp"].grad.tolist() == [0.0, -1.0, 0.0]
    bins = training.calibration(np.array([0.0, 0.1, 1.0]), np.array([0.0, 0.0, 0.5]))
    assert [b["count"] for b in bins["bins"]] == [1, 1, 0, 0, 0, 0, 0, 0, 0, 1]
    assert bins["ece"] == pytest.approx(.2)


def test_clock_trainer_defaults():
    with patch.object(training, "train", side_effect=lambda args: args):
        args = training.main(["--init", "init.pt", "--train", "train.jsonl", "--val", "val.jsonl", "--out", "out"])
    assert (args.epochs, args.batch_size, args.lr, args.weight_decay, args.device, args.seed) == (
        12, 128, 3e-4, 1e-4, "cuda", 42,
    )


@pytest.mark.parametrize("missing", ["goldfish", "survival"])
def test_validation_requires_both_clock_groups(missing):
    output = {f"{name}_logits": torch.zeros(1, 10) for name in training.CLOCKS}
    targets = {name: torch.full((1, 10), 0.1) for name in training.CLOCKS}
    targets.update({f"has_{name}": torch.tensor([name != missing]) for name in training.CLOCKS})
    with pytest.raises(ValueError, match=f"missing {missing}"):
        training.validation_metrics(output, targets)


def test_checkpoint_strict_attach(tmp_path):
    path = tmp_path / "init.pt"
    save_checkpoint(path, tiny_model(), VOCAB)
    ckpt = torch.load(path, weights_only=True)
    assert "use_clock_head" not in ckpt["config"]
    loaded, _ = load_checkpoint(path, "cpu", attach_clock_head=True)
    assert loaded.config.use_clock_head
    assert loaded.clock_head is not None
    for edit in (lambda state: state.pop("value_head.2.weight"),
                 lambda state: state.update({"unknown.weight": torch.zeros(1)}),
                 lambda state: state.update({"value_head.2.weight.extra": torch.zeros(1)}),
                 lambda state: state.update({"clock_head.goldfish.bias": torch.zeros(10)})):
        bad = dict(ckpt["state_dict"])
        edit(bad)
        torch.save(dict(ckpt, state_dict=bad), path)
        with pytest.raises(ValueError, match="Cannot upgrade AutoStone checkpoint"):
            load_checkpoint(path, "cpu", attach_clock_head=True)
    save_checkpoint(path, loaded, VOCAB)
    reloaded, _ = load_checkpoint(path, "cpu", attach_clock_head=True)
    for key, tensor in reloaded.state_dict().items():
        assert torch.equal(tensor, loaded.state_dict()[key]), key


def delta_for(model, output):
    rep, tok, mask = (output[key] for key in ("state_rep", "tok_rep", "tok_mask"))
    roots = [0] * (len(rep) - 1)
    tokens = (tok[roots], mask[roots], tok[1:], mask[1:]) if model.delta_xattn is not None else ()
    return model.predict_delta_adv(rep[roots], rep[1:], *tokens)


@pytest.mark.skipif(not R5.is_file(), reason="Actual R5 checkpoint is not available locally")
@torch.inference_mode()
def test_actual_r5_exact_parity():
    before, vocab = load_checkpoint(R5, "cpu")
    after, attached_vocab = load_checkpoint(R5, "cpu", attach_clock_head=True)
    assert vocab == attached_vocab
    assert before.config.use_delta_head and not before.config.use_clock_head and after.config.use_clock_head
    action = dict(ActionType=5, SourceTokenIdx=0, TargetTokenIdx=0, Position=0, ChooseOne=0,
                  **dict.fromkeys(ACTION_FLAGS, 0))
    examples = [example(i) for i in range(3)]
    states = [encode_state({"State": row["EotState"], "Actions": [action] * 2}, vocab, config=before.config)
              for row in examples]
    histories = [encode_events(row["History"], vocab) for row in examples]
    batch = pack_states(states, "cpu", config=before.config) | pack_history(histories, "cpu")
    old, new = (model.eval()(batch, return_rep=True, return_aux=True) for model in (before, after))
    for key in ("policy_logits", "value_logit", "pred_delta6", "state_rep"):
        assert (old[key] - new[key]).abs().max().item() == 0.0, key
    assert (delta_for(before, old) - delta_for(after, new)).abs().max().item() == 0.0
    for key, tensor in before.state_dict().items():
        assert torch.equal(tensor, after.state_dict()[key]), key


@pytest.mark.parametrize("bf16", [False, True], ids=["fp32", "bf16"])
def test_two_epoch_cli_freezes_trunk_and_reports(tmp_path, bf16):
    init, out = tmp_path / "init.pt", tmp_path / "output"
    save_checkpoint(init, tiny_model(), VOCAB)
    shards = [tmp_path / f"shard{i}.jsonl" for i in range(4)]
    for shard, indices in zip(shards, ([0, 1], [2, 3], [1, 2], [3, 4])):
        shard.write_text("\n".join(json.dumps(example(i)) for i in indices) + "\n", encoding="utf-8")
    torch.manual_seed(19)
    initial, _ = load_checkpoint(init, "cpu", attach_clock_head=True)
    modes = []
    original_forward = AutoStoneNet.forward

    def check_frozen(model, batch, **kwargs):
        assert not model.training and not torch.is_grad_enabled()
        assert all(param.requires_grad == name.startswith("clock_head.") for name, param in model.named_parameters())
        modes.append(model.clock_head.training)
        return original_forward(model, batch, **kwargs)

    with patch.object(AutoStoneNet, "forward", check_frozen):
        training.main(["--init", str(init), "--train", str(shards[0]), str(shards[1]),
                       "--val", str(shards[2]), "--val", str(shards[3]), "--out", str(out),
                       "--device", "cpu", "--epochs", "2", "--batch-size", "2", "--lr", "0.01",
                       "--weight-decay", "0.001", "--seed", "19", *(["--bf16"] if bf16 else [])])
    assert modes == [True, True, False, False] * 2
    best, _ = load_checkpoint(out / "best.pt", "cpu")
    assert best.config.use_clock_head
    changed = []
    for key, tensor in best.state_dict().items():
        if key.startswith("clock_head."):
            changed.append(not torch.equal(tensor, initial.state_dict()[key]))
        else:
            assert torch.equal(tensor, initial.state_dict()[key]), key
    assert all(changed)
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert summary["train_rows"] == summary["val_rows"] == 4
    assert len(summary["epochs"]) == 2
    best_epoch = min(summary["epochs"], key=lambda epoch: epoch["val_mean_cdf_brier"])
    assert summary["best_epoch"] == best_epoch["epoch"]
    saved = torch.load(out / "best.pt", weights_only=True)
    assert saved["epoch"] == best_epoch["epoch"]
    assert saved["val_mean_cdf_brier"] == best_epoch["val_mean_cdf_brier"]
    metrics = summary["validation"]
    assert metrics["mean_cdf_brier"] == best_epoch["val_mean_cdf_brier"]
    means = [metrics[f"mean_{name}_cdf_brier"] for name in training.CLOCKS]
    assert metrics["mean_cdf_brier"] == 0.5 * sum(means)
    for name in ("race_mse", "survived_brier", "survived_roc_auc"):
        assert 0 <= metrics[name] <= 1
    assert len(metrics["threshold_brier"]["goldfish"]) == len(metrics["threshold_brier"]["survival"]) == 8
    assert all(np.isfinite(val) and val >= 0 for val in metrics["outcome_mae"].values())
    assert len(metrics["calibration"]) == 18
    for name, curve in metrics["calibration"].items():
        expected = 4 if name.startswith("survival_cdf_") else 3
        assert len(curve["bins"]) == 10 and sum(b["count"] for b in curve["bins"]) == expected
        assert 0 <= curve["ece"] <= 1
    report = (out / "REPORT.md").read_text(encoding="utf-8")
    for name, mean in zip(training.CLOCKS, means):
        assert mean == pytest.approx(np.mean(metrics["threshold_brier"][name]))
        assert f"| Mean {name.title()} CDF Brier | {mean:.6f} |" in report
    for turn, (gf, sv) in enumerate(zip(*(metrics["threshold_brier"][name] for name in training.CLOCKS)), 1):
        assert f"| {turn} | {gf:.6f} | {sv:.6f} |" in report
    assert "## Calibration" in report


def wire_state(state, history):
    def data(key, dtype):
        return np.asarray((state | history)[key], dtype=dtype).tobytes()

    def count(key):
        return np.asarray([len((state | history)[key])], dtype="<i4").tobytes()

    return b"".join((data("dense", "<f4"), count("deck"), data("deck", "<i4"), data("deck_counts", "<f4"),
                     count("played"), data("played", "<i4"), data("played_counts", "<f4"), count("tok_ids"),
                     data("tok_ids", "<i4"), data("tok_zone", "u1"), data("tok_slot", "u1"), data("tok_attrs", "<f4"),
                     data("tok_comp_ids", "<i4"), data("tok_comp_roles", "u1"), count("ev_src"),
                     data("ev_src", "<i4"), data("ev_tgt", "<i4"), data("ev_meta", "u1"), data("ev_delta", "<f4")))


def test_opcode5_roundtrip_and_legacy_opcode4(tmp_path):
    model = tiny_model(use_clock_head=True, mask_eot_dead_features=True).eval()
    path, legacy, clock_only = (tmp_path / name for name in ("clock.pt", "legacy.pt", "clock_only.pt"))
    save_checkpoint(path, model, VOCAB)
    base = tiny_model(mask_eot_dead_features=True)
    base.load_state_dict({key: model.state_dict()[key] for key in base.state_dict()})
    save_checkpoint(legacy, base, VOCAB)
    save_checkpoint(clock_only, tiny_model(use_delta_head=False, delta_arch=1, use_clock_head=True), VOCAB)
    rows, histories = [], []
    for i in range(4):
        row = example(i)
        rows.append(encode_state({"State": row["EotState"]}, VOCAB, actions=False, config=model.config))
        histories.append(encode_events(row["History"], VOCAB))
    wire = [wire_state(state, history) for state, history in zip(rows, histories)]

    def direct(group):
        root, *candidates = group
        states = [rows[root], *(mask_eot_dead_features_row(rows[i], VOCAB["TAG_406"]) for i in candidates)]
        batch = pack_states(states, "cpu", config=model.config) | pack_history([histories[i] for i in group], "cpu")
        with torch.inference_mode():
            rep = model(batch, return_rep=True)
            head = model.predict_clock(rep["state_rep"])
            gf, sv = (head[key].softmax(-1) for key in ("goldfish_logits", "survival_logits"))
            turns = torch.arange(10)
            return torch.cat((delta_for(model, rep), rep["value_logit"][1:], gf @ turns.float(), sv @ turns.float(),
                              torch.triu(gf.unsqueeze(-1) * sv.unsqueeze(-2), diagonal=1).sum((-1, -2)))).numpy()

    worker = gpu.InferenceWorker("cpu", False, False)
    try:
        for slot, checkpoint in enumerate((path, legacy, clock_only)):
            worker.reload(slot, checkpoint)
        with gpu.AutoServer(("127.0.0.1", 0), worker) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                port = server.server_address[1]
                assert gpu.control_rpc(port, "vocab", slot=0)["has_clock_head"] is True
                assert gpu.control_rpc(port, "vocab", slot=1)["has_clock_head"] is False
                with pytest.raises(RuntimeError, match="preserve the slot vocabulary and protocol"):
                    gpu.control_rpc(port, "reload", slot=1, path=str(path))
                with socket.create_connection(server.server_address, timeout=10) as sock, sock.makefile("rb") as stream:
                    def rpc(opcode, slot, group):
                        payload = gpu.REQUEST_HEADER.pack(opcode, slot, len(group) - 1)
                        sock.sendall(gpu.frame(payload + b"".join(wire[i] for i in group)))
                        return gpu.read_frame(stream)

                    actions = struct.pack("<i5h2i4f", 1, 5, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
                    for opcode, count, body in ((1, 0, wire[0] + actions), (2, 2, wire[0] + wire[1]),
                                                (3, 2, wire[0] + actions + wire[1] + actions)):
                        responses = []
                        for slot in (0, 1):
                            sock.sendall(gpu.frame(gpu.REQUEST_HEADER.pack(opcode, slot, count) + body))
                            responses.append(gpu.read_frame(stream))
                        assert responses[0] == responses[1] and responses[0][0] == 0

                    for group in ([0, 1, 2], [3, 2]):
                        n = len(group) - 1
                        response = rpc(5, 0, group)
                        assert response[0] == 5 and len(response) == 1 + 4 * (2 * n + 3 * (n + 1))
                        np.testing.assert_allclose(np.frombuffer(response[1:], dtype="<f4"), direct(group),
                                                   atol=1e-5, rtol=0)
                        legacy_response = bytes([4]) + response[1:1 + 8 * n]
                        assert rpc(4, 0, group) == rpc(4, 1, group) == legacy_response
                    assert rpc(5, 1, [0, 1]) == b"\x01Checkpoint has no clock head"
                    assert rpc(5, 2, [0, 1]) == b"\x01Checkpoint has no delta advantage head"
                # Exercise root-first slicing when a worker batches differently sized groups together.
                groups = ([0, 1, 2], [3, 2])
                cfg = model.config
                widths = (cfg.dense_dim, cfg.tok_attr_dim, cfg.max_comp)
                decoded = [gpu.FrameReader(payload).state(*widths) for payload in wire]
                request_rows = [[decoded[i] for i in group] for group in groups]
                results = worker.predict(model, len(VOCAB), model.config, 5, request_rows, tag406_id=VOCAB["TAG_406"])
                for result, group in zip(results, groups):
                    np.testing.assert_allclose(np.concatenate(result), direct(group), atol=1e-5, rtol=0)
            finally:
                server.shutdown()
                thread.join()
    finally:
        worker.close()
