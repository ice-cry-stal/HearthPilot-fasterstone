"""Train AutoStone's clock measurement head on B2 end-of-turn JSONL rows."""

import argparse
from contextlib import ExitStack, nullcontext
import json
from pathlib import Path
import random

import numpy as np
import torch
from torch.nn import functional as F

from train_autostone import (
    binary_auc, clock_metrics, clock_metrics_from_logits, encode_events, encode_state, eot_mask_tag_ids, load_checkpoint,
    mask_eot_dead_features_row, pack_history, pack_states, save_checkpoint,
)


CLOCKS = ("goldfish", "survival")
OUTCOMES = (("next_hp", "NextOwnHp", 30), ("next_board_cnt", "NextOwnBoardCount", 7),
            ("next_board_atk", "NextOwnBoardAtk", 20))


def clock_target(dist):
    counts = torch.tensor(dist["Counts"], dtype=torch.float32)
    worlds = dist["ValidWorlds"]
    if (counts.shape != (10,) or not torch.isfinite(counts).all() or (counts < 0).any()
            or (counts != counts.round()).any() or counts.sum().item() != worlds):
        raise ValueError("Expected ten nonnegative counts summing to ValidWorlds")
    return (counts / worlds if worlds else counts), worlds > 0


def encode_row(row, vocab, config):
    state = encode_state({"State": row["EotState"]}, vocab, actions=False, config=config)
    if config.mask_eot_dead_features:
        _, eot_strip_ids = eot_mask_tag_ids(vocab, config)
        state = mask_eot_dead_features_row(state, version=config.eot_mask_version, strip_ids=eot_strip_ids)
    history = encode_events(row["History"][-config.max_events:], vocab)
    goldfish, has_goldfish = clock_target(row["Goldfish"])
    survival, has_survival = clock_target(row["Survival"])
    has_outcome = row["HasNextTurnOutcome"]
    if not isinstance(has_outcome, bool):
        raise ValueError("HasNextTurnOutcome must be a boolean")
    race = float(row["PWinRace"]) if has_goldfish and has_survival else 0.0
    if not 0 <= race <= 1:
        raise ValueError("PWinRace must be in [0, 1]")
    targets = dict(goldfish=goldfish, survival=survival, has_goldfish=has_goldfish, has_survival=has_survival,
                   race=race, has_outcome=has_outcome,
                   survived=float(row["NextSurvived"]) if has_outcome else 0.0)
    if targets["survived"] not in (0.0, 1.0):
        raise ValueError("NextSurvived must be binary")
    for name, key, scale in OUTCOMES:
        targets[name] = float(row[key]) / scale if has_outcome else 0.0
        if not np.isfinite(targets[name]):
            raise ValueError(f"{key} must be finite")
    return state, history, targets


class ClockRows:
    """Index JSONL offsets so an epoch can shuffle without retaining raw states in memory."""

    def __init__(self, paths):
        self.paths = paths
        self.index = []
        for shard, path in enumerate(paths):
            with path.open("rb") as stream:
                offset = 0
                for line_number, line in enumerate(stream, 1):
                    if line.strip():
                        self.index.append((shard, offset, line_number))
                    offset += len(line)
        if not self.index:
            raise ValueError(f"No clock JSONL rows in {paths}")

    def batches(self, batch_size, vocab, config, device, rng=None):
        order = list(range(len(self.index)))
        if rng is not None:
            rng.shuffle(order)
        with ExitStack() as stack:
            streams = [stack.enter_context(path.open("rb")) for path in self.paths]
            for start in range(0, len(order), batch_size):
                rows = []
                for item in order[start:start + batch_size]:
                    shard, offset, number = self.index[item]
                    stream = streams[shard]
                    stream.seek(offset)
                    try:
                        rows.append(encode_row(json.loads(stream.readline()), vocab, config))
                    except (KeyError, TypeError, ValueError) as error:
                        raise ValueError(f"{self.paths[shard]}:{number}: {error}") from error
                states, histories, targets = zip(*rows)
                batch = pack_states(states, device, config=config) | pack_history(histories, device)
                labels = {}
                for key in targets[0]:
                    values = [row[key] for row in targets]
                    labels[key] = (torch.stack(values) if key in CLOCKS else torch.tensor(values)).to(device)
                yield batch, labels


def masked_mean(values, mask):
    return values.masked_fill(~mask, 0).sum() / mask.sum().clamp_min(1)


def clock_loss(output, targets):
    loss = 0.0
    for name in CLOCKS:
        log_prob = output[f"{name}_logits"].log_softmax(-1)
        target = targets[name]
        ce = -(target * log_prob).sum(-1)
        cdf_error = (log_prob.exp() - target).cumsum(-1)[..., 1:9]
        loss = loss + masked_mean(ce + cdf_error.square().mean(-1), targets[f"has_{name}"])
    has_outcome = targets["has_outcome"]
    bce = F.binary_cross_entropy_with_logits(output["survived_logit"], targets["survived"], reduction="none")
    loss = loss + masked_mean(bce, has_outcome)
    for name, _, _ in OUTCOMES:
        error = F.smooth_l1_loss(output[name], targets[name], reduction="none")
        loss = loss + masked_mean(error, has_outcome)
    return loss


def calibration(predicted, observed):
    indices = np.clip((predicted * 10).astype(int), 0, 9)
    bins = []
    error = 0.0
    for i in range(10):
        mask = indices == i
        count = int(mask.sum())
        pred_mean = float(predicted[mask].mean()) if count else None
        obs_mean = float(observed[mask].mean()) if count else None
        if count:
            error += count * abs(pred_mean - obs_mean)
        bins.append(dict(lower=i / 10, upper=(i + 1) / 10, count=count,
                         mean_predicted=pred_mean, mean_observed=obs_mean))
    return dict(bins=bins, ece=error / len(predicted) if len(predicted) else None)


def validation_metrics(output, targets):
    predicted = clock_metrics_from_logits(output["goldfish_logits"], output["survival_logits"])
    observed = clock_metrics(*(targets[name] for name in CLOCKS))
    curves, threshold_brier = {}, {}
    for name in CLOCKS:
        mask = targets[f"has_{name}"]
        if not mask.any():
            raise ValueError(f"Validation requires valid clock worlds for both Goldfish and Survival (missing {name})")
        left, right = (getattr(m, f"{name}_cdf")[mask].numpy() for m in (predicted, observed))
        briers = []
        for i in range(8):
            pred, target = left[:, i], right[:, i]
            briers.append(float(np.mean((pred - target)**2)))
            curves[f"{name}_cdf_{i + 1}"] = calibration(pred, target)
        threshold_brier[name] = briers
    mean_goldfish_cdf_brier = float(np.mean(threshold_brier["goldfish"]))
    mean_survival_cdf_brier = float(np.mean(threshold_brier["survival"]))
    race_mask = targets["has_goldfish"] & targets["has_survival"]
    race_pred = predicted.pwin_race[race_mask].numpy()
    race_target = targets["race"][race_mask].numpy()
    curves["race"] = calibration(race_pred, race_target)
    mask = targets["has_outcome"]
    surv_pred = output["survived_logit"][mask].sigmoid().numpy()
    surv_target = targets["survived"][mask].numpy()
    curves["survived"] = calibration(surv_pred, surv_target)
    return dict(
        mean_goldfish_cdf_brier=mean_goldfish_cdf_brier,
        mean_survival_cdf_brier=mean_survival_cdf_brier,
        mean_cdf_brier=0.5 * (mean_goldfish_cdf_brier + mean_survival_cdf_brier),
        threshold_brier=threshold_brier,
        race_mse=float(np.mean((race_pred - race_target)**2)) if len(race_pred) else None,
        survived_brier=float(np.mean((surv_pred - surv_target)**2)) if len(surv_pred) else None,
        survived_roc_auc=binary_auc(surv_target, surv_pred) if np.unique(surv_target).size == 2 else None,
        outcome_mae={name: float((output[name][mask] - targets[name][mask]).abs().mean()) * scale
                     if mask.any() else None for name, _, scale in OUTCOMES},
        calibration=curves,
    )


def write_report(path, summary):
    def fmt(value):
        return "n/a" if value is None else f"{value:.6f}"

    metrics = summary["validation"]
    lines = ["# B2 Clock Measurement Head", "",
             f"Best epoch {summary['best_epoch']} of {len(summary['epochs'])}",
             f"Train rows {summary['train_rows']:,} | Validation rows {summary['val_rows']:,}", "",
             "| Metric | Held-out value |", "| --- | ---: |"]
    lines.append(f"| Mean Goldfish CDF Brier | {fmt(metrics['mean_goldfish_cdf_brier'])} |")
    lines.append(f"| Mean Survival CDF Brier | {fmt(metrics['mean_survival_cdf_brier'])} |")
    for name in ("mean_cdf_brier", "race_mse", "survived_brier", "survived_roc_auc"):
        lines.append(f"| {name} | {fmt(metrics[name])} |")
    for name, value in metrics["outcome_mae"].items():
        lines.append(f"| {name} MAE (original units) | {fmt(value)} |")
    lines.extend(["", "## CDF Brier by Turn", "", "| Turn | Goldfish | Survival |", "| ---: | ---: | ---: |"])
    for i, (goldfish, survival) in enumerate(zip(*(metrics["threshold_brier"][name] for name in CLOCKS)), 1):
        lines.append(f"| {i} | {fmt(goldfish)} | {fmt(survival)} |")
    lines.extend(["", "## Calibration", "",
                  "Bins are left-closed and right-open, with 1.0 included in the final bin.", ""])
    for name, curve in metrics["calibration"].items():
        lines.extend([f"### {name}", "", f"ECE {fmt(curve['ece'])}", "",
                      "| Bin | Count | Mean prediction | Mean target |", "| --- | ---: | ---: | ---: |"])
        for item in curve["bins"]:
            lines.append(f"| {item['lower']:.1f} to {item['upper']:.1f} | {item['count']} | "
                         f"{fmt(item['mean_predicted'])} | {fmt(item['mean_observed'])} |")
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def train(args):
    if args.epochs < 1 or args.batch_size < 1:
        raise ValueError("Epochs and batch size must be positive")
    best_path = args.out / "best.pt"
    if best_path.resolve() == args.init.resolve():
        raise ValueError("The output checkpoint must differ from --init")
    torch.manual_seed(args.seed)
    rng = random.Random(args.seed)
    device = torch.device(args.device)
    train_rows, val_rows = ClockRows(args.train), ClockRows(args.val)
    model, vocab = load_checkpoint(args.init, device, attach_clock_head=True,
                                   eot_mask_version=getattr(args, "eot_mask_version", None))
    model.requires_grad_(False).eval()
    model.clock_head.requires_grad_(True)
    optimizer = torch.optim.AdamW(model.clock_head.parameters(), lr=args.lr, weight_decay=args.weight_decay)

    def run_batch(batch):
        with (torch.autocast(device.type, dtype=torch.bfloat16) if args.bf16 else nullcontext()):
            with torch.no_grad():
                state_rep = model(batch, return_rep=True)["state_rep"]
            return model.predict_clock(state_rep)

    summary = dict(init=str(args.init), train=[str(p) for p in args.train], val=[str(p) for p in args.val],
                   train_rows=len(train_rows.index), val_rows=len(val_rows.index), seed=args.seed, epochs=[])
    for epoch in range(1, args.epochs + 1):
        model.clock_head.train()
        total_loss = 0.0
        for batch, targets in train_rows.batches(args.batch_size, vocab, model.config, device, rng):
            optimizer.zero_grad(set_to_none=True)
            loss = clock_loss(run_batch(batch), targets)
            if not torch.isfinite(loss):
                raise ValueError(f"Nonfinite clock loss at epoch {epoch}")
            loss.backward()
            optimizer.step()
            total_loss += loss.item() * len(targets["race"])
        model.clock_head.eval()
        predictions, labels = [], []
        with torch.no_grad():
            for batch, targets in val_rows.batches(args.batch_size, vocab, model.config, device):
                predictions.append({key: value.cpu() for key, value in run_batch(batch).items()})
                labels.append({key: value.cpu() for key, value in targets.items()})
        metrics = validation_metrics({key: torch.cat([row[key] for row in predictions]) for key in predictions[0]},
                                     {key: torch.cat([row[key] for row in labels]) for key in labels[0]})
        score = metrics["mean_cdf_brier"]
        if not np.isfinite(score):
            raise ValueError(f"Nonfinite validation CDF Brier at epoch {epoch}")
        record = dict(epoch=epoch, train_loss=total_loss / len(train_rows.index), val_mean_cdf_brier=score)
        summary["epochs"].append(record)
        print(json.dumps(record), flush=True)
        if "validation" not in summary or score < summary["validation"]["mean_cdf_brier"]:
            save_checkpoint(best_path, model, vocab, epoch=epoch, val_mean_cdf_brier=score)
            summary.update(best_epoch=epoch, validation=metrics)
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    write_report(args.out / "REPORT.md", summary)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--init", required=True, type=Path)
    parser.add_argument("--eot-mask-version", type=int, choices=(1, 2, 3), default=None,
                        help="Override the checkpoint end-of-turn mask version. Versions 2 and 3 enable masking.")
    parser.add_argument("--train", required=True, type=Path, nargs="+", action="extend")
    parser.add_argument("--val", required=True, type=Path, nargs="+", action="extend")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--epochs", type=int, default=12)
    parser.add_argument("--batch-size", type=int, default=128)
    parser.add_argument("--lr", type=float, default=3e-4)
    parser.add_argument("--weight-decay", type=float, default=1e-4)
    parser.add_argument("--device", default="cuda")
    parser.add_argument("--bf16", action="store_true")
    parser.add_argument("--seed", type=int, default=42)
    return train(parser.parse_args(argv))


if __name__ == "__main__":
    main()
