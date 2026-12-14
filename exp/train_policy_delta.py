"""Train a V6.1 action-delta policy and export weights for C# inference."""

import argparse
from collections import Counter
import json
from pathlib import Path

import numpy as np
import torch
from torch import nn
from torch.nn import functional as F

from train_meta_net import (
    board_attributes,
    effect_attributes,
    extract_dense64,
    extract_global_rules12,
    hand_attributes,
    make_optimizer,
)


ACTION_TYPES = {
    "PLAY_CARD": 0,
    "ATTACK": 1,
    "HERO_POWER": 2,
    "CHOOSE": 3,
    "END_TURN": 4,
    "ACTIVATE_OLD_GOD": 5,
    "TRADE": 6,
}
OTHER_ACTION = 7
DENSE_DIM, HAND_DIM, BOARD_DIM, EFFECT_DIM, ACTION_DIM = 76, 8, 14, 7, 10
TOKEN_GROUPS = (
    ("Hand", HAND_DIM, lambda atom: hand_attributes(atom, HAND_DIM)),
    ("OwnBoard", BOARD_DIM, lambda atom: board_attributes(atom, True)),
    ("EnemyBoard", BOARD_DIM, lambda atom: board_attributes(atom, True)),
    ("OwnEffects", EFFECT_DIM, effect_attributes),
    ("EnemyEffects", EFFECT_DIM, effect_attributes),
)
COUNT_GROUPS = ("OwnDeck", "OppPlayed")


def load_samples(dirs, weights):
    train, val = [], []
    for i, directory in enumerate(dirs):
        weight = weights[i] if i < len(weights) else 1.0
        with (Path(directory) / "games.jsonl").open(encoding="utf-8") as games:
            for line in games:
                if not line.strip():
                    continue
                game = json.loads(line)
                if game["Winner"] < 0:
                    continue
                split = train if int(game["Seed"]) % 20 < 17 else val
                split.extend(
                    (sample, weight) for sample in game.get("Samples", [])
                    if len(sample.get("MctsPolicy") or []) >= 2
                )
    if not val:
        raise ValueError("No validation policy samples (need eligible games with Seed % 20 >= 17).")
    if not train:
        raise ValueError("No training policy samples (need eligible games with Seed % 20 < 17).")
    return train, val


def build_vocab(samples, min_freq=2):
    counts = Counter()
    for sample in samples:
        for key, _, _ in TOKEN_GROUPS:
            counts.update(atom["Id"] for atom in sample.get(key) or [])
        for key in COUNT_GROUPS:
            for atom in sample.get(key) or []:
                counts[atom["Id"]] += max(0, int(atom["Count"]))
        for entry in sample["MctsPolicy"]:
            for key in ("SourceCardId", "TargetCardId"):
                if entry.get(key):
                    counts[entry[key]] += 1
    vocab = {"<UNK>": 0}
    for card_id in sorted(counts):
        if card_id and card_id not in vocab and counts[card_id] >= min_freq:
            vocab[card_id] = len(vocab)
    return vocab


def dense_features(samples):
    return np.asarray(
        [extract_dense64(sample) + extract_global_rules12(sample) for sample in samples],
        dtype=np.float32,
    )


def action_targets(policy):
    prob = np.asarray([max(0.0, float(p.get("Prob", 0.0))) for p in policy], dtype=np.float32)
    prob[~np.isfinite(prob)] = 0.0
    total = prob.sum()
    if total <= 0:
        prob.fill(1.0 / len(policy))
    else:
        prob /= total

    raw = np.asarray([float(p.get("MeanRawScore", 0.0)) for p in policy], dtype=np.float32)
    visited = np.asarray([int(p.get("Visits", 0)) > 0 for p in policy]) & np.isfinite(raw)
    delta = np.zeros_like(raw)
    if visited.sum() >= 2:
        scores = raw[visited]
        delta[visited] = np.clip((scores - scores.max()) / 45.0, -4.0, 0.0)
    else:
        visited[:] = False
    return prob, delta, visited


def verification_sample(sample):
    policy = []
    for entry in sample["MctsPolicy"]:
        copy = {
            key: (0.0 if isinstance(value, float) and not np.isfinite(value) else value)
            for key, value in entry.items()
        }
        copy.setdefault("ChooseOne", -1)
        policy.append(copy)
    return {**sample, "MctsPolicy": policy}


class PolicyDataset:
    def __init__(self, samples, rec_w, vocab, dense, device):
        self.size = len(samples)
        self.dense = torch.as_tensor(dense, device=device)
        self.rec_w = torch.as_tensor(rec_w, dtype=torch.float32, device=device)
        self.tokens = tuple(
            self.pack_group(samples, vocab, key, width, attrs, device)
            for key, width, attrs in TOKEN_GROUPS
        )
        self.counts = tuple(
            self.pack_group(samples, vocab, key, 0, None, device) for key in COUNT_GROUPS
        )
        shape = (self.size, max(len(sample["MctsPolicy"]) for sample in samples))
        act_ids = np.zeros((*shape, 2), dtype=np.int64)
        act_vec = np.zeros((*shape, ACTION_DIM), dtype=np.float32)
        act_mask = np.zeros(shape, dtype=bool)
        prob = np.zeros(shape, dtype=np.float32)
        delta = np.zeros(shape, dtype=np.float32)
        delta_mask = np.zeros(shape, dtype=bool)

        for i, sample in enumerate(samples):
            policy = sample["MctsPolicy"]
            width = len(policy)
            act_mask[i, :width] = True
            prob[i, :width], delta[i, :width], delta_mask[i, :width] = action_targets(policy)
            for j, entry in enumerate(policy):
                act_ids[i, j, 0] = vocab.get(entry.get("SourceCardId") or "", 0)
                act_ids[i, j, 1] = vocab.get(entry.get("TargetCardId") or "", 0)
                act_vec[i, j, ACTION_TYPES.get(entry.get("ActionType"), OTHER_ACTION)] = 1.0
                choice = int(entry.get("ChooseOne", -1))
                act_vec[i, j, 8] = choice >= 0
                act_vec[i, j, 9] = np.clip(choice, -1, 4) / 4.0

        self.act_ids, self.act_vec, self.act_mask, self.prob, self.delta, self.delta_mask = (
            torch.as_tensor(array, device=device)
            for array in (act_ids, act_vec, act_mask, prob, delta, delta_mask)
        )

    @staticmethod
    def pack_group(samples, vocab, key, width, attributes, device):
        rows = [sample.get(key) or [] for sample in samples]
        shape = (len(rows), max(1, max(map(len, rows))))
        ids = np.zeros(shape, dtype=np.int64)
        weights = np.zeros(shape, dtype=np.float32)
        attrs = np.zeros((*shape, width), dtype=np.float32) if attributes else None
        for i, row in enumerate(rows):
            for j, atom in enumerate(row):
                ids[i, j] = vocab.get(atom["Id"], 0)
                if attributes:
                    attrs[i, j] = attributes(atom)
                    weights[i, j] = 1.0
                else:
                    weights[i, j] = max(0, int(atom["Count"]))
        arrays = (ids, attrs, weights) if attributes else (ids, weights)
        return tuple(torch.as_tensor(array, device=device) for array in arrays)

    def inputs(self, idx):
        tokens = tuple(tuple(t[idx] for t in group) for group in self.tokens)
        counts = tuple(tuple(t[idx] for t in group) for group in self.counts)
        return self.dense[idx], tokens, counts, self.act_ids[idx], self.act_vec[idx]


class ActionDeltaNet(nn.Module):
    def __init__(self, vocab_size, emb_dim, hidden, head_dim, dropout):
        super().__init__()
        self.card_emb = nn.Embedding(vocab_size, emb_dim)
        nn.init.normal_(self.card_emb.weight, std=0.05)
        self.hand_attr = nn.Linear(HAND_DIM, emb_dim)
        self.board_attr = nn.Linear(BOARD_DIM, emb_dim)
        self.effect_attr = nn.Linear(EFFECT_DIM, emb_dim)
        state_in = DENSE_DIM + 10 * emb_dim
        self.state_ln = nn.LayerNorm(state_in, eps=1e-5)
        self.state_fc = nn.Linear(state_in, hidden)
        self.act_fc = nn.Linear(ACTION_DIM + 2 * emb_dim, hidden)
        self.head1 = nn.Linear(2 * hidden, head_dim)
        self.head2 = nn.Linear(head_dim, 1)
        self.drop = nn.Dropout(dropout)

    def pool_tokens(self, group, layer, *, sqrt=False, with_max=False):
        ids, attrs, mask = group
        emb = self.card_emb(ids) + layer(attrs)
        mask = mask.unsqueeze(-1)
        count = mask.sum(dim=1)
        divisor = count.clamp_min(1.0)
        if sqrt:
            divisor = divisor.sqrt()
        pooled = (emb * mask).sum(dim=1) / divisor
        if not with_max:
            return pooled
        maximum = emb.masked_fill(mask == 0, -torch.inf).amax(dim=1)
        return pooled, maximum.masked_fill(count == 0, 0.0)

    def pool_counts(self, group):
        ids, weights = group
        return (self.card_emb(ids) * weights.unsqueeze(-1)).sum(dim=1) / (
            weights.sum(dim=1, keepdim=True).clamp_min(1.0)
        )

    def forward(self, dense, tokens, counts, act_ids, act_vec):
        hand, own_board, enemy_board, own_effects, enemy_effects = tokens
        state_x = torch.cat((
            dense,
            *self.pool_tokens(hand, self.hand_attr, with_max=True),
            *self.pool_tokens(own_board, self.board_attr, sqrt=True, with_max=True),
            *self.pool_tokens(enemy_board, self.board_attr, sqrt=True, with_max=True),
            *map(self.pool_counts, counts),
            self.pool_tokens(own_effects, self.effect_attr),
            self.pool_tokens(enemy_effects, self.effect_attr),
        ), dim=-1)
        act_x = torch.cat((act_vec, self.card_emb(act_ids).flatten(start_dim=-2)), dim=-1)
        sh = self.drop(F.relu(self.state_fc(self.state_ln(state_x))))
        ah = self.drop(F.relu(self.act_fc(act_x)))
        h = self.drop(F.relu(self.head1(torch.cat((sh.unsqueeze(1).expand_as(ah), ah), dim=-1))))
        return self.head2(h).squeeze(-1)


def loss_terms(pred, act_mask, target_prob, delta_mask, delta_target):
    logits = pred.masked_fill(~act_mask, -1e9)
    log_p = F.log_softmax(logits, dim=-1)
    ce = -(target_prob * log_p * act_mask).sum(dim=-1)
    maxima = pred.masked_fill(~delta_mask, -1e9).amax(dim=-1, keepdim=True)
    pred_rel = (pred - maxima).masked_fill(~delta_mask, 0.0)
    return ce, pred_rel - delta_target, logits


def masked_mean(values, mask):
    return (values * mask).sum() / mask.sum().clamp_min(1)


def validation_metrics(pred, act_mask, prob, delta_mask, delta):
    ce, delta_err, logits = loss_terms(pred, act_mask, prob, delta_mask, delta)
    ranked = logits.argsort(dim=-1, descending=True, stable=True)
    top_target = prob.argmax(dim=-1, keepdim=True)
    return {
        "val_soft_ce": ce.mean().item(),
        "val_top1": (ranked[:, :1] == top_target).float().mean().item(),
        "val_top3": (ranked[:, :3] == top_target).any(dim=-1).float().mean().item(),
        "val_delta_mae": masked_mean(delta_err.abs(), delta_mask).item(),
    }


@torch.no_grad()
def predict(model, data, batch_size):
    model.eval()
    return torch.cat([
        model(*data.inputs(slice(start, start + batch_size))).cpu()
        for start in range(0, data.size, batch_size)
    ])


def export_model(model, vocab, dense_mean, dense_std, path):
    st = model.state_dict()

    def vector(key):
        return st[key].detach().cpu().flatten().tolist()

    obj = {
        "EmbDim": model.card_emb.embedding_dim,
        "HiddenDim": model.state_fc.out_features,
        "HeadDim": model.head1.out_features,
        "LnEps": model.state_ln.eps,
        "Vocab": vocab,
        "CardEmb": vector("card_emb.weight"),
        "DenseMean": dense_mean.tolist(),
        "DenseStd": dense_std.tolist(),
        "StateLnGamma": vector("state_ln.weight"),
        "StateLnBeta": vector("state_ln.bias"),
    }
    for prefix, layer in (
        ("HandAttr", "hand_attr"), ("BoardAttr", "board_attr"), ("EffectAttr", "effect_attr"),
        ("StateFc", "state_fc"), ("ActFc", "act_fc"), ("Head1", "head1"), ("Head2", "head2"),
    ):
        obj[prefix + "W"] = vector(layer + ".weight")
        obj[prefix + "B"] = vector(layer + ".bias")
    path.write_text(json.dumps(obj, allow_nan=False), encoding="utf-8")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("dirs", nargs="+")
    ap.add_argument("--out", required=True)
    ap.add_argument("--weights", default="", help="Comma-separated input directory weights.")
    ap.add_argument("--seeds", type=int, default=3)
    ap.add_argument("--emb-dim", type=int, default=24)
    ap.add_argument("--hidden", type=int, default=128)
    ap.add_argument("--head-dim", type=int, default=64)
    ap.add_argument("--epochs", type=int, default=25)
    ap.add_argument("--batch", type=int, default=256)
    ap.add_argument("--lr", type=float, default=1.5e-3)
    ap.add_argument("--dropout", type=float, default=0.15)
    ap.add_argument("--wd", type=float, default=2e-2)
    ap.add_argument("--emb-wd", type=float, default=0.0)
    args = ap.parse_args()
    if min(args.seeds, args.emb_dim, args.hidden, args.head_dim, args.epochs, args.batch) < 1:
        ap.error("seeds, emb-dim, hidden, head-dim, epochs and batch must be positive")
    try:
        weights = [float(x) for x in args.weights.split(",")] if args.weights else []
    except ValueError:
        ap.error("--weights must be comma-separated numbers")
    if len(weights) > len(args.dirs) or any(not np.isfinite(w) or w < 0 for w in weights):
        ap.error("--weights must be finite nonnegative values, at most one per directory")

    train, val = load_samples(args.dirs, weights)
    tr_samples, tr_weights = zip(*train)
    va_samples, va_weights = zip(*val)
    vocab = build_vocab(tr_samples)
    tr_dense = dense_features(tr_samples)
    dense_mean = tr_dense.mean(axis=0)
    dense_std = np.maximum(tr_dense.std(axis=0), 1e-4)
    va_dense = dense_features(va_samples)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    tr = PolicyDataset(tr_samples, tr_weights, vocab, (tr_dense - dense_mean) / dense_std, device)
    va = PolicyDataset(va_samples, va_weights, vocab, (va_dense - dense_mean) / dense_std, device)
    va_targets = tuple(t.cpu() for t in (va.act_mask, va.prob, va.delta_mask, va.delta))
    print(f"device={device} train={tr.size} val={va.size} vocab={len(vocab)}", flush=True)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    verify_count = min(100, va.size)
    with (out / "verify-samples.jsonl").open("w", encoding="utf-8") as samples_file:
        for sample in va_samples[:verify_count]:
            samples_file.write(json.dumps(verification_sample(sample), allow_nan=False) + "\n")

    seed_metrics = []
    sum_pred = torch.zeros_like(va_targets[1], dtype=torch.float64)
    for seed in range(args.seeds):
        torch.manual_seed(seed)
        model = ActionDeltaNet(len(vocab), args.emb_dim, args.hidden, args.head_dim, args.dropout).to(device)
        opt = make_optimizer(model, args.lr, args.wd, args.emb_wd)
        for _ in range(args.epochs):
            model.train()
            rows = torch.randperm(tr.size, device=device)
            for idx in rows.split(args.batch):
                pred = model(*tr.inputs(idx))
                ce, delta_err, _ = loss_terms(
                    pred, tr.act_mask[idx], tr.prob[idx], tr.delta_mask[idx], tr.delta[idx],
                )
                delta_penalty = F.smooth_l1_loss(delta_err, torch.zeros_like(delta_err), reduction="none")
                loss = (ce * tr.rec_w[idx]).mean() + 0.5 * masked_mean(delta_penalty, tr.delta_mask[idx])
                opt.zero_grad(set_to_none=True)
                loss.backward()
                opt.step()

        pred = predict(model, va, args.batch)
        metrics = validation_metrics(pred, *va_targets)
        seed_metrics.append({"seed": seed, **metrics})
        print(f"seed={seed} {json.dumps(metrics)}", flush=True)
        sum_pred.add_(pred)
        export_model(model, vocab, dense_mean, dense_std, out / f"delta-s{seed}.json")
        if seed == 0:
            refs = [pred[i, :len(va_samples[i]["MctsPolicy"])].tolist() for i in range(verify_count)]
            (out / "verify-s0-refs.json").write_text(json.dumps(refs, allow_nan=False), encoding="utf-8")

    ensemble = validation_metrics((sum_pred / args.seeds).float(), *va_targets)
    summary = {
        **ensemble,
        "train_samples": tr.size,
        "val_samples": va.size,
        "vocab_size": len(vocab),
        "seeds": seed_metrics,
        "ensemble": ensemble,
    }
    (out / "train-summary.json").write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    print(f"ensemble {json.dumps(ensemble)}", flush=True)


if __name__ == "__main__":
    main()
