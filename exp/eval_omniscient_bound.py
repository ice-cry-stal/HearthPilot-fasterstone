"""Fine-tune and compare AutoStone value critics on privileged rollout steps."""

import argparse
from contextlib import nullcontext
from dataclasses import dataclass, replace
import gc
import json
import math
from pathlib import Path
import random

import numpy as np
import torch
from torch import nn
from torch.nn import functional as F

from train_autostone import (
    AutoStoneNet as AutoStoneModel,
    OfflineGame,
    batches,
    binary_auc,
    encode_events,
    encode_state,
    load_checkpoint,
    load_indexed_games,
    outcome,
    pack_history,
    pack_states,
    save_checkpoint,
)


ATTENTION_MODES = ("priv_attn_unfrozen", "priv_attn_plus_owndeck")
MODES = ("fair", "priv_mean_detached", *ATTENTION_MODES)
STEP_META = np.dtype([
    ("game_idx", np.int32), ("end_turn", np.bool_), ("turn", np.int32), ("abs_hp_diff", np.float64),
])


def has_privileged(step):
    return "OppHandIds" in step and "OppDeckCounts" in step


def is_end_turn(step):
    chosen, actions = step["ChosenIdx"], step["Actions"]
    return 0 <= chosen < len(actions) and actions[chosen]["ActionType"] == 5


def index_privileged_games(args):
    paths = {}
    for path in args.data_dirs:
        if path.is_dir():
            files = [p for p in sorted(path.glob("*.jsonl")) if p.is_file()]
        elif path.is_file() and path.suffix.lower() == ".jsonl":
            files = [path]
        else:
            raise ValueError(f"Expected a directory or JSONL file: {path}")
        paths.update((p.resolve(), None) for p in files)

    train, val = [], []
    for path in paths:
        with path.open("rb") as stream:
            while True:
                offset = stream.tell()
                raw = stream.readline()
                if not raw:
                    break
                line = raw.decode("utf-8-sig" if offset == 0 else "utf-8")
                if not line.strip():
                    continue
                game = json.loads(line)
                if isinstance(game, dict) and game.get("Winner") in (0, 1, 2) and game.get("Steps"):
                    seed = game["Seed"]
                    is_val = seed % args.val_mod == 0
                    split, cap = (val, args.max_val_games) if is_val else (train, args.max_train_games)
                    if not cap or len(split) < cap:
                        require_end = args.end_turn_only and not is_val
                        if any(has_privileged(s) and (not require_end or is_end_turn(s))
                               for s in game["Steps"]):
                            split.append(OfflineGame(path, offset, seed, None))
                del game
                if (args.max_train_games and len(train) == args.max_train_games
                        and args.max_val_games and len(val) == args.max_val_games):
                    return train, val
    if not train or not val:
        raise ValueError(f"Need both splits with usable privileged steps (train={len(train)}, val={len(val)})")
    return train, val


def encode_game(game, game_idx, vocab, config, privileged, end_turn_only):
    histories = [encode_events(game[f"EventsSeat{seat}"], vocab) for seat in (1, 2)]
    rows = []
    for step in game["Steps"]:
        if not has_privileged(step):
            continue
        end_turn = is_end_turn(step)
        if end_turn_only and not end_turn:
            continue
        seat, cursor = step["Seat"], step.get("EventCursor", 0)
        if seat not in (1, 2) or not 0 <= cursor <= len(histories[seat - 1]["ev_src"]):
            raise ValueError(f"Invalid seat or event cursor in seed {game['Seed']}: {seat}, {cursor}")
        state = encode_state(step, vocab, actions=False, privileged=privileged, config=config)
        meta = (game_idx, end_turn, step["Turn"], abs(step["OwnHp"] - step["OppHp"]))
        rows.append((state, seat, cursor, outcome(game, seat), meta))
    return histories, rows


def game_batches(entries, vocab, config, privileged, args, *, training):
    pending = []
    game_idx = 0
    for chunk in batches(entries, args.chunk_games):
        games = load_indexed_games(chunk)
        for game in games:
            pending.append(encode_game(game, game_idx, vocab, config, privileged,
                                       args.end_turn_only and training))
            game_idx += 1
            if len(pending) == args.batch_games:
                yield pending
                pending = []
        del game, games
        gc.collect()
    if pending:
        yield pending


def pack_value_batch(games, device, config, privileged):
    states, histories, history_rows, cursors, targets, metadata = [], [], [], [], [], []
    for game_histories, game_rows in games:
        history_base = len(histories)
        histories.extend(game_histories)
        for state, seat, cursor, target, meta in game_rows:
            states.append(state)
            history_rows.append(history_base + seat - 1)
            cursors.append(cursor)
            targets.append(target)
            metadata.append(meta)
    inputs = (pack_states(states, device, privileged, config), pack_history(histories, device),
              torch.as_tensor(history_rows, device=device, dtype=torch.long),
              torch.as_tensor(cursors, device=device, dtype=torch.long))
    return inputs, np.asarray(targets, dtype=np.float32), np.asarray(metadata, dtype=STEP_META)


class OmniscientAttentionModel(nn.Module):
    def __init__(self, base, *, own_deck=False):
        super().__init__()
        self.base = base
        self.own_deck = own_deck
        d = self.config.d_model
        self.opp_hand_zone_emb = nn.Parameter(torch.randn(d) * 0.02)
        self.opp_hand_slot_emb = nn.Embedding(16, d)
        nn.init.normal_(self.opp_hand_slot_emb.weight, std=0.02)
        self.opp_deck_zone_emb = nn.Parameter(torch.randn(d) * 0.02)
        self.opp_deck_count_proj = self.count_projection(d)
        if own_deck:
            self.own_deck_zone_emb = nn.Parameter(torch.randn(d) * 0.02)
            self.own_deck_count_proj = self.count_projection(d)

    @property
    def config(self):
        return self.base.config

    @staticmethod
    def count_projection(d):
        projection = nn.Linear(2, d)
        nn.init.normal_(projection.weight, std=0.02)
        nn.init.zeros_(projection.bias)
        return projection

    def encode_history(self, history):
        return self.base.encode_history(history)

    # The base implementation delegates state scoring after selecting causal history windows.
    forward_game_trajectory_priv = AutoStoneModel.forward_game_trajectory

    def deck_tokens(self, ids, counts, zone, count_proj):
        valid = ids.ne(0) & counts.gt(0)
        features = torch.stack((counts.clamp_min(0).log1p() / 3.0, counts.ge(2).float()), dim=-1)
        tok = self.base.tok_proj(self.base.embed_card(ids))
        tok = tok + zone.to(tok.dtype) + count_proj(features).to(tok.dtype)
        return tok.masked_fill(~valid.unsqueeze(-1), 0), valid

    def score_states(self, batch, memory, hist_last, hist_mask, _privileged, _return_aux):
        base = self.base
        own = base.mean_cards(batch["deck"], batch["deck_counts"])
        played = base.mean_cards(batch["played"], batch["played_counts"])
        dense = (batch["dense"] - base.dense_mean) / base.dense_std
        cls = base.cls_proj(torch.cat((dense, own, played, hist_last), dim=-1))
        cls = cls + base.zone_emb.weight[0].to(cls.dtype)
        cards = base.embed_card(batch["tok_ids"])
        if self.config.max_comp and "tok_comp_ids" in batch:
            ids, roles = batch["tok_comp_ids"], batch["tok_comp_roles"]
            valid = ids.ne(0)
            components = base.comp_proj(base.embed_card(ids) + base.comp_role_emb(roles))
            components = components.masked_fill(~valid.unsqueeze(-1), 0)
            denom = valid.sum(-1, keepdim=True).clamp_min(1).to(components.dtype).sqrt()
            cards = cards + components.sum(-2) / denom
        tok = base.tok_proj(cards + base.zone_attr_proj(batch["tok_attrs"]))
        tok = tok + base.zone_emb(batch["tok_zone"]).to(tok.dtype) + base.slot_emb(batch["tok_slot"]).to(tok.dtype)

        hand_ids = batch["priv_hand"]
        hand_valid = hand_ids.ne(0)
        slots = torch.arange(hand_ids.shape[1], device=hand_ids.device).clamp_max(15)
        hand = base.tok_proj(base.embed_card(hand_ids))
        hand = hand + self.opp_hand_zone_emb.to(hand.dtype) + self.opp_hand_slot_emb(slots).to(hand.dtype)
        hand = hand.masked_fill(~hand_valid.unsqueeze(-1), 0)
        deck, deck_valid = self.deck_tokens(batch["priv_deck"], batch["priv_counts"],
                                            self.opp_deck_zone_emb, self.opp_deck_count_proj)

        valid = batch["tok_mask"]
        pieces = [cls.unsqueeze(1), tok, hand, deck]
        masks = [valid.new_ones((len(valid), 1)), valid, hand_valid, deck_valid]
        if self.own_deck:
            own_tok, own_valid = self.deck_tokens(batch["deck"], batch["deck_counts"],
                                                  self.own_deck_zone_emb, self.own_deck_count_proj)
            pieces.append(own_tok)
            masks.append(own_valid)
        n_plan = self.config.n_plan_tokens
        pieces.append(base.plan_tokens.to(tok.dtype).expand(len(tok), -1, -1))
        masks.append(valid.new_ones((len(valid), n_plan)))
        state, state_mask = torch.cat(pieces, dim=1), torch.cat(masks, dim=1)
        for block in base.state_blocks:
            state = block(state, state_mask, memory, hist_mask)
        cls_out = base.state_norm(state)[:, 0]
        return base.value_head(torch.cat((cls_out, hist_last), dim=-1))[:, 0].float()


def make_model(base, mode, device):
    if mode in ATTENTION_MODES:
        return OmniscientAttentionModel(base, own_deck=mode == "priv_attn_plus_owndeck").to(device)
    if mode == "priv_mean_detached":
        if base.priv_critic is None:
            config = base.config
            width = 2 * (config.d_model + config.emb_dim)
            base.priv_critic = nn.Sequential(nn.LayerNorm(width), nn.Linear(width, config.value_hidden),
                                             nn.GELU(), nn.Linear(config.value_hidden, 1)).to(device)
            base.config = replace(config, use_omniscient_critic=True)
        base.requires_grad_(False)
        base.priv_critic.requires_grad_(True)
    return base


def forward_logits(model, mode, inputs):
    if mode in ATTENTION_MODES:
        return model.forward_game_trajectory_priv(*inputs)
    detached = mode == "priv_mean_detached"
    output = model.forward_game_trajectory(*inputs, privileged=detached)
    return output["priv_value_logit" if detached else "value_logit"]


def autocast(device, args):
    if device.type == "cuda" and args.bf16:
        return torch.amp.autocast("cuda", dtype=torch.bfloat16)
    return nullcontext()


@dataclass
class Validation:
    logits: np.ndarray
    targets: np.ndarray
    steps: np.ndarray

    def masks(self):
        end, turn, hp = (self.steps[key] for key in ("end_turn", "turn", "abs_hp_diff"))
        return {"end": end, "step": np.ones(len(end), dtype=bool),
                "close_end": end & (turn >= 4) & (hp <= 8), "late_end": end & (turn >= 8)}


@torch.no_grad()
def evaluate(model, mode, entries, vocab, device, args):
    model.eval()
    privileged = mode not in ("fair", "fair_init")
    logits, targets, steps = [], [], []
    for games in game_batches(entries, vocab, model.config, privileged, args, training=False):
        inputs, labels, metadata = pack_value_batch(games, device, model.config, privileged)
        with autocast(device, args):
            raw = forward_logits(model, mode, inputs)
        logits.append(raw.float().cpu().numpy())
        targets.append(labels)
        steps.append(metadata)
        del inputs, raw
        if device.type == "cuda" and torch.cuda.memory_reserved(device) > 2 * 1024**3:
            torch.cuda.empty_cache()
    validation = Validation(np.concatenate(logits), np.concatenate(targets), np.concatenate(steps))
    if not np.isfinite(validation.logits).all():
        raise FloatingPointError(f"Nonfinite validation logits for {mode}")
    return validation


def bce_per_step(logits, targets):
    logits = logits.astype(np.float64)
    return targets * np.logaddexp(0.0, -logits) + (1 - targets) * np.logaddexp(0.0, logits)


def metrics(validation):
    result = {}
    for name, mask in validation.masks().items():
        scores, targets = validation.logits[mask], validation.targets[mask]
        result[f"val_{name}_steps"] = len(scores)
        result[f"val_{name}_bce"] = float(bce_per_step(scores, targets).mean()) if len(scores) else None
        result[f"val_{name}_auc"] = binary_auc(targets, scores) if len(scores) else None
        if name == "end":
            if not len(scores):
                result.update(val_end_brier=None, val_end_ece=None)
                continue
            probs = np.exp(-np.logaddexp(0.0, -scores.astype(np.float64)))
            bins = np.minimum((10 * probs).astype(int), 9)
            error = np.bincount(bins, weights=probs - targets, minlength=10)
            result.update(val_end_brier=float(np.mean((probs - targets) ** 2)),
                          val_end_ece=float(np.abs(error).sum() / len(probs)))
    return result


class ClusterAUC:
    """Compute the same tie-aware AUC as binary_auc using game multiplicities."""

    def __init__(self, targets, logits, game_idx):
        order = np.argsort(logits, kind="stable")
        sorted_logits = logits[order]
        groups = np.cumsum(np.r_[True, sorted_logits[1:] != sorted_logits[:-1]]) - 1 if len(order) else order
        wins, losses = targets[order] == 1, targets[order] == 0
        self.groups = groups[wins], groups[losses]
        self.games = game_idx[order[wins]], game_idx[order[losses]]
        self.n_groups = int(groups[-1]) + 1 if len(groups) else 0

    def __call__(self, multiplicity):
        wins, losses = (np.bincount(groups, weights=multiplicity[games], minlength=self.n_groups)
                        for groups, games in zip(self.groups, self.games))
        pairs = wins.sum() * losses.sum()
        return float(wins @ (losses.cumsum() - 0.5 * losses) / pairs) if pairs else 0.5


def paired_bootstrap(fair, other, n_games, iters, seed):
    if not (np.array_equal(fair.steps, other.steps) and np.array_equal(fair.targets, other.targets)):
        raise ValueError("Validation rows differ across modes; cannot run a paired bootstrap")
    rng = np.random.default_rng(seed)
    # Use the same draws for both strata and across comparisons with fair.
    draws = [np.bincount(rng.integers(n_games, size=n_games), minlength=n_games) for _ in range(iters)]
    masks = fair.masks()
    result = {}
    for name in ("end", "close_end"):
        mask = masks[name]
        game_idx, targets = fair.steps["game_idx"][mask], fair.targets[mask]
        fair_logits, other_logits = fair.logits[mask], other.logits[mask]
        counts = np.bincount(game_idx, minlength=n_games)
        loss_diff = bce_per_step(other_logits, targets) - bce_per_step(fair_logits, targets)
        losses = np.bincount(game_idx, weights=loss_diff, minlength=n_games)
        fair_auc = ClusterAUC(targets, fair_logits, game_idx)
        other_auc = ClusterAUC(targets, other_logits, game_idx)
        bce_deltas, auc_deltas = [], []
        for multiplicity in draws:
            n_rows = counts @ multiplicity
            if n_rows:
                bce_deltas.append(float(losses @ multiplicity / n_rows))
                auc_deltas.append(other_auc(multiplicity) - fair_auc(multiplicity))
        observed_bce = float(loss_diff.mean()) if len(targets) else None
        observed_auc = (binary_auc(targets, other_logits) - binary_auc(targets, fair_logits)
                        if len(targets) else None)
        for metric, values, observed in (("bce", bce_deltas, observed_bce), ("auc", auc_deltas, observed_auc)):
            summary = dict(observed=observed, mean=None, ci95=None, valid_iters=len(values))
            if values:
                summary.update(mean=float(np.mean(values)), ci95=np.percentile(values, [2.5, 97.5]).tolist())
            if metric == "bce":
                summary["p_improvement"] = None
                if values:
                    # Under the boundary null (delta = 0), use the centered lower tail.
                    extreme = np.count_nonzero(np.asarray(values) - observed <= observed)
                    summary["p_improvement"] = (1 + extreme) / (1 + len(values))
            result[f"delta_{name}_{metric}"] = summary
    return result


def gradient_norm(parameters):
    norms = [p.grad.detach().float().norm() for p in parameters if p.grad is not None]
    return float(torch.stack(norms).norm().item()) if norms else 0.0


def learning_rate_factor(update, total):
    warmup = math.ceil(0.05 * total)
    if update < warmup:
        return (update + 1) / warmup
    progress = (update - warmup) / (total - warmup)
    return 0.5 * (1 + math.cos(math.pi * progress))


def train_mode(base, mode, train, val, vocab, device, args):
    model = make_model(base, mode, device)
    privileged = mode != "fair"
    detached = mode == "priv_mean_detached"
    groups = {"backbone": [], "head": []}
    for name, parameter in model.named_parameters():
        if parameter.requires_grad:
            head = name.startswith(("value_head.", "base.value_head.", "priv_critic.", "opp_", "own_deck_"))
            groups["head" if head else "backbone"].append(parameter)
    optimizer = torch.optim.AdamW([
        {"params": params, "lr": args.lr * (args.head_lr_mult if group == "head" else 1.0)}
        for group, params in groups.items() if params
    ], weight_decay=args.weight_decay)
    base_lrs = [group["lr"] for group in optimizer.param_groups]
    total_updates = args.epochs * math.ceil(len(train) / args.batch_games)
    update = 0
    best, best_validation = None, None
    history, gradients = [], {}
    checks = {}
    if mode in ATTENTION_MODES:
        checks = {"base.state_blocks": list(base.state_blocks.parameters()),
                  "base.history_blocks": list(base.history_blocks.parameters()),
                  "opp_hand_zone_emb": [model.opp_hand_zone_emb], "opp_deck_zone_emb": [model.opp_deck_zone_emb]}
        if model.own_deck:
            checks["own_deck_zone_emb"] = [model.own_deck_zone_emb]
    for epoch in range(1, args.epochs + 1):
        shuffled = list(train)
        random.Random(args.seed + epoch - 1).shuffle(shuffled)
        model.train(not detached)
        if detached:
            base.priv_critic.train()
        loss_sum = weight_sum = 0.0
        for games in game_batches(shuffled, vocab, model.config, privileged, args, training=True):
            inputs, labels, metadata = pack_value_batch(games, device, model.config, privileged)
            targets = torch.as_tensor(labels, device=device)
            weights = torch.as_tensor(np.where(metadata["end_turn"], args.end_turn_weight, 1.0).astype(np.float32),
                                      device=device)
            factor = learning_rate_factor(update, total_updates)
            for group, lr in zip(optimizer.param_groups, base_lrs):
                group["lr"] = lr * factor
            optimizer.zero_grad(set_to_none=True)
            with autocast(device, args):
                logits = forward_logits(model, mode, inputs)
                total_loss = (F.binary_cross_entropy_with_logits(logits, targets, reduction="none") * weights).sum()
                total_weight = weights.sum()
                loss = total_loss / total_weight
            loss.backward()
            for name, params in checks.items():
                if not gradients.get(name):
                    gradients[name] = gradient_norm(params)
            if detached and update == 0:
                frozen = all(p.grad is None for p in base.state_blocks.parameters())
                if not frozen:
                    raise AssertionError("Detached critic must have no state-block gradients")
                gradients["base.state_blocks_gradients_none"] = frozen
            nn.utils.clip_grad_norm_(model.parameters(), args.grad_clip, error_if_nonfinite=True)
            optimizer.step()
            loss_sum += total_loss.item()
            weight_sum += total_weight.item()
            update += 1
            del inputs, logits, loss, total_loss
            if device.type == "cuda" and torch.cuda.memory_reserved(device) > 2 * 1024**3:
                torch.cuda.empty_cache()
        optimizer.zero_grad(set_to_none=True)

        validation = evaluate(model, mode, val, vocab, device, args)
        row = dict(epoch=epoch, train_weighted_bce=loss_sum / weight_sum, optimizer_updates=update,
                   **metrics(validation))
        history.append(row)
        print(f"{mode} epoch {epoch}: {json.dumps(row, allow_nan=False)}", flush=True)
        if best is None or row["val_end_bce"] < best["val_end_bce"]:
            best, best_validation = row, validation
            if args.save_ckpts:
                save_checkpoint(args.out_dir / f"{mode}.pt", model, vocab, mode=mode, epoch=epoch)
    if gradients:
        print(f"{mode} gradients: {json.dumps(gradients, allow_nan=False)}", flush=True)
    return dict(best_epoch=best["epoch"], best_metrics=best, epochs=history,
                gradient_diagnostics=gradients), best_validation


def print_summary(results):
    def number(x):
        return f"{x:.6f}" if x is not None else "n/a"

    print("\n| Mode | Epoch | EOT BCE | EOT AUC | EOT Brier | EOT ECE | Step BCE | Step AUC | Close EOT BCE | Close EOT AUC | Late EOT BCE | Late EOT AUC |")
    print("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    columns = ("end_bce", "end_auc", "end_brier", "end_ece", "step_bce", "step_auc",
               "close_end_bce", "close_end_auc", "late_end_bce", "late_end_auc")
    for mode, entry in results["modes"].items():
        values = " | ".join(number(entry["best_metrics"][f"val_{key}"]) for key in columns)
        print(f"| {mode} | {entry['best_epoch']} | {values} |")
    if results["bootstrap"]:
        print("\n| Comparison (mode minus fair) | Metric | Bootstrap mean | 95% CI | One-sided p |")
        print("|---|---|---:|---|---:|")
        for mode, deltas in results["bootstrap"].items():
            for key, value in deltas.items():
                ci = value["ci95"]
                interval = f"[{number(ci[0])}, {number(ci[1])}]" if ci else "n/a"
                print(f"| {mode} | {key} | {number(value['mean'])} | {interval} | {number(value.get('p_improvement'))} |")


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--init-ckpt", type=Path, required=True)
    parser.add_argument("--data-dirs", type=Path, nargs="+", required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--save-ckpts", action="store_true", help="Save the best epoch for each trained mode")
    parser.add_argument("--modes", default=",".join(MODES[:3]))
    parser.add_argument("--val-mod", type=int, default=10)
    parser.add_argument("--max-train-games", type=int, default=0)
    parser.add_argument("--max-val-games", type=int, default=0)
    parser.add_argument("--chunk-games", type=int, default=400)
    parser.add_argument("--batch-games", type=int, default=8)
    parser.add_argument("--epochs", type=int, default=3)
    parser.add_argument("--lr", type=float, default=1e-4)
    parser.add_argument("--head-lr-mult", type=float, default=3.0)
    parser.add_argument("--weight-decay", type=float, default=1e-2)
    parser.add_argument("--grad-clip", type=float, default=1.0)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--end-turn-weight", type=float, default=3.0)
    parser.add_argument("--end-turn-only", action="store_true")
    parser.add_argument("--device", default="cuda")
    parser.add_argument("--bf16", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--bootstrap-iters", type=int, default=1000)
    args = parser.parse_args()
    args.modes = [mode.strip() for mode in args.modes.split(",")]
    if any(mode not in MODES for mode in args.modes) or len(set(args.modes)) != len(args.modes):
        parser.error(f"--modes must be a comma-separated subset of {', '.join(MODES)}")
    if args.val_mod < 2:
        parser.error("--val-mod must be at least 2")
    for name in ("chunk_games", "batch_games", "epochs", "lr", "head_lr_mult", "grad_clip", "end_turn_weight"):
        value = getattr(args, name)
        if not math.isfinite(value) or value <= 0:
            parser.error(f"--{name.replace('_', '-')} must be finite and positive")
    for name in ("max_train_games", "max_val_games", "bootstrap_iters", "seed", "weight_decay"):
        value = getattr(args, name)
        if not math.isfinite(value) or value < 0:
            parser.error(f"--{name.replace('_', '-')} must be finite and nonnegative")
    return args


def main():
    args = parse_args()
    device = torch.device(args.device)
    if device.type == "cpu":
        torch.set_num_threads(min(4, torch.get_num_threads()))

    train, val = index_privileged_games(args)
    print(f"Indexed {len(train)} train games and {len(val)} val games on {device}.", flush=True)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    results = {"args": vars(args), "train_games": len(train), "val_games": len(val), "modes": {}, "bootstrap": {}}
    base, vocab = load_checkpoint(args.init_ckpt, device)
    initial = evaluate(base, "fair_init", val, vocab, device, args)
    initial_metrics = metrics(initial)
    if not initial_metrics["val_end_steps"]:
        raise ValueError("No privileged END_TURN steps in the validation split")
    results["modes"]["fair_init"] = dict(best_epoch=0, best_metrics=initial_metrics)
    print(f"fair_init: {json.dumps(initial_metrics, allow_nan=False)}", flush=True)
    del base, initial, vocab

    best_predictions = {}
    for mode in args.modes:
        torch.random.default_generator.manual_seed(args.seed)
        if device.type == "cuda":
            torch.cuda.manual_seed_all(args.seed)
        base, vocab = load_checkpoint(args.init_ckpt, device)
        entry, validation = train_mode(base, mode, train, val, vocab, device, args)
        results["modes"][mode] = entry
        best_predictions[mode] = validation
        del base, vocab
        gc.collect()

    if "fair" in best_predictions and args.bootstrap_iters:
        for mode, prediction in best_predictions.items():
            if mode != "fair":
                results["bootstrap"][mode] = paired_bootstrap(best_predictions["fair"], prediction, len(val),
                                                              args.bootstrap_iters, args.seed)
    path = args.out_dir / "results.json"
    path.write_text(json.dumps(results, indent=2, default=str, allow_nan=False) + "\n", encoding="utf-8")
    print_summary(results)
    print(f"\nWrote {path}", flush=True)


if __name__ == "__main__":
    main()
