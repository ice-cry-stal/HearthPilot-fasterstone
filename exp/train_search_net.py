"""RTX 4090 CUDA: Fast Card-Embedding Neural Value Network for Beam Search Guidance.

Trains a lightweight, matchup-centered afterstate value network (SearchValueNet) over
53 mid-turn-invariant dense features + Hand(mean/max) + OwnBoard(sum/sqrtN, max) + EnemyBoard(sum/sqrtN, max),
matching C# SearchValueNet.cs bit-accurately (float32, LayerNorm + ReLU MLP).
"""
import argparse
import json
import math
from pathlib import Path

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F


def logloss_np(p, y):
    p = np.clip(p, 1e-6, 1.0 - 1e-6)
    return float(-np.mean(y * np.log(p) + (1.0 - y) * np.log(1.0 - p)))


def auc_np(y, score):
    order = np.argsort(score)
    y_sorted = y[order]
    n_pos = np.sum(y_sorted == 1.0)
    n_neg = np.sum(y_sorted == 0.0)
    if n_pos == 0 or n_neg == 0:
        return 0.5
    ranks = np.arange(1, len(y_sorted) + 1, dtype=np.float64)
    return float((np.sum(ranks[y_sorted == 1.0]) - n_pos * (n_pos + 1) / 2.0) / (n_pos * n_neg))


def extract_dense_53(s):
    d = s["Dense"]
    unknown_hand = max(0.0, float(d[16]) - float(len(s.get("Hand", []))))
    vec = (
        list(d[0:33])
        + list(d[33:38])
        + list(d[39:42])
        + [unknown_hand]
        + list(d[44:55])
    )
    assert len(vec) == 53, f"Expected 53 dense features, got {len(vec)}"
    return [float(np.clip(v, -50.0, 50.0)) for v in vec]


def load_samples(dirs):
    samples, ys, seeds, opps = [], [], [], []
    for d in dirs:
        for line in (Path(d) / "games.jsonl").open(encoding="utf-8"):
            g = json.loads(line)
            if g["Winner"] < 0:
                continue
            y = 1.0 if g["Winner"] == g["Seat"] else 0.5 if g["Winner"] == 0 else 0.0
            opp = g["Opponent"]
            seed = g["Seed"]
            for s in g.get("Samples", []):
                samples.append(s)
                ys.append(y)
                seeds.append(seed)
                opps.append(opp)
    return samples, np.asarray(ys, dtype=np.float32), np.asarray(seeds, dtype=np.int64), opps


def build_vocab(samples, min_freq=3):
    counts = {}
    for s in samples:
        for c in s.get("Hand", []):
            counts[c["Id"]] = counts.get(c["Id"], 0) + 1
        for c in s.get("OwnBoard", []):
            counts[c["Id"]] = counts.get(c["Id"], 0) + 1
        for c in s.get("EnemyBoard", []):
            counts[c["Id"]] = counts.get(c["Id"], 0) + 1
    vocab = {"<UNK>": 0}
    for cid in sorted(k for k, v in counts.items() if v >= min_freq):
        vocab[cid] = len(vocab)
    return vocab


class TensorDatasetGPU:
    def __init__(self, samples, y, m_offset, vocab, dense_mean, dense_std):
        n = len(samples)
        dense_raw = np.array([extract_dense_53(s) for s in samples], dtype=np.float32)
        dense_norm = (dense_raw - dense_mean) / dense_std

        max_h = max((len(s.get("Hand", [])) for s in samples), default=1)
        max_o = max((len(s.get("OwnBoard", [])) for s in samples), default=1)
        max_e = max((len(s.get("EnemyBoard", [])) for s in samples), default=1)
        max_h, max_o, max_e = max(1, max_h), max(1, max_o), max(1, max_e)

        h_id = np.zeros((n, max_h), dtype=np.int64)
        h_attr = np.zeros((n, max_h, 2), dtype=np.float32)
        h_mask = np.zeros((n, max_h), dtype=np.float32)

        o_id = np.zeros((n, max_o), dtype=np.int64)
        o_attr = np.zeros((n, max_o, 7), dtype=np.float32)
        o_mask = np.zeros((n, max_o), dtype=np.float32)

        e_id = np.zeros((n, max_e), dtype=np.int64)
        e_attr = np.zeros((n, max_e, 7), dtype=np.float32)
        e_mask = np.zeros((n, max_e), dtype=np.float32)

        for i, s in enumerate(samples):
            for k, c in enumerate(s.get("Hand", [])):
                h_id[i, k] = vocab.get(c["Id"], 0)
                h_attr[i, k, 0] = c["Cost"]
                h_attr[i, k, 1] = c["CostDelta"]
                h_mask[i, k] = 1.0
            for k, c in enumerate(s.get("OwnBoard", [])):
                o_id[i, k] = vocab.get(c["Id"], 0)
                o_attr[i, k] = (c["Atk"], c["Hp"], c["Taunt"], c["Shield"], c["Frozen"], c["Deathrattle"], c["IsLoc"])
                o_mask[i, k] = 1.0
            for k, c in enumerate(s.get("EnemyBoard", [])):
                e_id[i, k] = vocab.get(c["Id"], 0)
                e_attr[i, k] = (c["Atk"], c["Hp"], c["Taunt"], c["Shield"], c["Frozen"], c["Deathrattle"], c["IsLoc"])
                e_mask[i, k] = 1.0

        self.y = torch.from_numpy(y)
        self.m_offset = torch.from_numpy(m_offset.astype(np.float32))
        self.dense = torch.from_numpy(dense_norm)
        self.h_id = torch.from_numpy(h_id)
        self.h_attr = torch.from_numpy(h_attr)
        self.h_mask = torch.from_numpy(h_mask)
        self.o_id = torch.from_numpy(o_id)
        self.o_attr = torch.from_numpy(o_attr)
        self.o_mask = torch.from_numpy(o_mask)
        self.e_id = torch.from_numpy(e_id)
        self.e_attr = torch.from_numpy(e_attr)
        self.e_mask = torch.from_numpy(e_mask)

    def to(self, device):
        for attr in ("y", "m_offset", "dense", "h_id", "h_attr", "h_mask",
                     "o_id", "o_attr", "o_mask", "e_id", "e_attr", "e_mask"):
            setattr(self, attr, getattr(self, attr).to(device, non_blocking=True))
        return self

    def slice(self, idx):
        return (
            self.dense[idx],
            self.h_id[idx], self.h_attr[idx], self.h_mask[idx],
            self.o_id[idx], self.o_attr[idx], self.o_mask[idx],
            self.e_id[idx], self.e_attr[idx], self.e_mask[idx],
            self.m_offset[idx], self.y[idx],
        )


class SearchValueNet(nn.Module):
    def __init__(self, vocab_size, emb_dim=16, dense_dim=53, h1=96, h2=48, dropout=0.15):
        super().__init__()
        self.emb_dim = emb_dim
        self.card_emb = nn.Embedding(vocab_size, emb_dim)
        nn.init.normal_(self.card_emb.weight, std=0.05)

        self.hand_attr = nn.Linear(2, emb_dim)
        self.board_attr = nn.Linear(7, emb_dim)

        total_in = dense_dim + 6 * emb_dim  # 53 + 96 = 149
        self.ln = nn.LayerNorm(total_in, eps=1e-5)
        self.fc1 = nn.Linear(total_in, h1)
        self.fc2 = nn.Linear(h1, h2)
        self.fc3 = nn.Linear(h2, 1)
        self.drop = nn.Dropout(dropout)

    def _pool_mean_max(self, ids, attrs, mask, attr_layer):
        emb = self.card_emb(ids) + attr_layer(attrs)
        m_exp = mask.unsqueeze(-1)
        cnt = mask.sum(dim=1, keepdim=True)
        has = (cnt > 0).to(emb.dtype)
        mean_pool = (emb * m_exp).sum(dim=1) / cnt.clamp(min=1.0)
        masked_max = emb.masked_fill(m_exp == 0, -1e9).max(dim=1).values * has
        return mean_pool, masked_max

    def _pool_sqrt_max(self, ids, attrs, mask, attr_layer):
        emb = self.card_emb(ids) + attr_layer(attrs)
        m_exp = mask.unsqueeze(-1)
        cnt = mask.sum(dim=1, keepdim=True)
        has = (cnt > 0).to(emb.dtype)
        sqrt_pool = (emb * m_exp).sum(dim=1) / torch.sqrt(cnt.clamp(min=1.0))
        masked_max = emb.masked_fill(m_exp == 0, -1e9).max(dim=1).values * has
        return sqrt_pool, masked_max

    def forward(self, dense, h_id, h_attr, h_mask, o_id, o_attr, o_mask, e_id, e_attr, e_mask):
        h_mean, h_max = self._pool_mean_max(h_id, h_attr, h_mask, self.hand_attr)
        o_sqrt, o_max = self._pool_sqrt_max(o_id, o_attr, o_mask, self.board_attr)
        e_sqrt, e_max = self._pool_sqrt_max(e_id, e_attr, e_mask, self.board_attr)

        x = torch.cat([dense, h_mean, h_max, o_sqrt, o_max, e_sqrt, e_max], dim=-1)
        x = self.ln(x)
        x = self.drop(F.relu(self.fc1(x)))
        x = self.drop(F.relu(self.fc2(x)))
        return self.fc3(x).squeeze(-1)


def export_model(model, vocab, dense_mean, dense_std, path):
    st = {k: v.detach().cpu().numpy() for k, v in model.state_dict().items()}
    obj = {
        "EmbDim": int(model.emb_dim),
        "Vocab": vocab,
        "CardEmb": st["card_emb.weight"].ravel().astype(float).tolist(),
        "DenseMean": dense_mean.astype(float).tolist(),
        "DenseStd": dense_std.astype(float).tolist(),
        "HandAttrW": st["hand_attr.weight"].ravel().astype(float).tolist(),
        "HandAttrB": st["hand_attr.bias"].astype(float).tolist(),
        "BoardAttrW": st["board_attr.weight"].ravel().astype(float).tolist(),
        "BoardAttrB": st["board_attr.bias"].astype(float).tolist(),
        "LnGamma": st["ln.weight"].astype(float).tolist(),
        "LnBeta": st["ln.bias"].astype(float).tolist(),
        "LnEps": 1e-5,
        "W1": st["fc1.weight"].ravel().astype(float).tolist(),
        "B1": st["fc1.bias"].astype(float).tolist(),
        "W2": st["fc2.weight"].ravel().astype(float).tolist(),
        "B2": st["fc2.bias"].astype(float).tolist(),
        "W3": st["fc3.weight"].ravel().astype(float).tolist(),
        "B3": float(st["fc3.bias"][0]),
    }
    Path(path).write_text(json.dumps(obj), encoding="utf-8")


@torch.no_grad()
def eval_dataset(model, ds, batch_size=2048):
    model.eval()
    n = ds.y.shape[0]
    preds = []
    for start in range(0, n, batch_size):
        idx = torch.arange(start, min(start + batch_size, n), device=ds.y.device)
        d, hi, ha, hm, oi, oa, om, ei, ea, em, _, _ = ds.slice(idx)
        preds.append(model(d, hi, ha, hm, oi, oa, om, ei, ea, em))
    return torch.cat(preds, dim=0).cpu().numpy()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dirs", nargs="+")
    ap.add_argument("--out", required=True)
    ap.add_argument("--seeds", type=int, default=3)
    ap.add_argument("--emb-dim", type=int, default=16)
    ap.add_argument("--h1", type=int, default=96)
    ap.add_argument("--h2", type=int, default=48)
    ap.add_argument("--epochs", type=int, default=35)
    ap.add_argument("--batch", type=int, default=512)
    ap.add_argument("--lr", type=float, default=1.5e-3)
    ap.add_argument("--dropout", type=float, default=0.15)
    ap.add_argument("--wd", type=float, default=2e-2)
    args = ap.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"Using device={device}, dirs={args.dirs}")

    samples, ys, seeds, opps = load_samples(args.dirs)
    print(f"Loaded {len(samples)} total samples across {len(set(seeds.tolist()))} unique seeds.")

    is_train = np.array([(int(s) % 20) < 17 for s in seeds], dtype=bool)
    tr_idx = np.where(is_train)[0]
    va_idx = np.where(~is_train)[0]

    tr_samples = [samples[i] for i in tr_idx]
    va_samples = [samples[i] for i in va_idx]
    y_tr, y_va = ys[tr_idx], ys[va_idx]
    opp_tr = [opps[i] for i in tr_idx]
    opp_va = [opps[i] for i in va_idx]

    # Matchup-centered empirical log-odds computed ONLY on train split
    p_global = float(np.mean(y_tr))
    opp_stats = {}
    for opp, yv in zip(opp_tr, y_tr):
        w_sum, cnt = opp_stats.get(opp, (0.0, 0))
        opp_stats[opp] = (w_sum + float(yv), cnt + 1)

    m_map = {}
    for opp, (w_sum, cnt) in opp_stats.items():
        p_sm = float(np.clip((w_sum + 5.0 * p_global) / (cnt + 5.0), 0.02, 0.98))
        m_map[opp] = math.log(p_sm / (1.0 - p_sm))
    default_m = math.log(np.clip(p_global, 0.02, 0.98) / (1.0 - np.clip(p_global, 0.02, 0.98)))

    m_tr = np.array([m_map.get(o, default_m) for o in opp_tr], dtype=np.float32)
    m_va = np.array([m_map.get(o, default_m) for o in opp_va], dtype=np.float32)

    p_base_va = 1.0 / (1.0 + np.exp(-m_va))
    base_ll_va = logloss_np(p_base_va, y_va)
    base_auc_va = auc_np(y_va, m_va)
    print(f"Train={len(tr_samples)}, Val={len(va_samples)} | Val m_offset-only LogLoss={base_ll_va:.5f}, AUC={base_auc_va:.5f}")

    vocab = build_vocab(tr_samples, min_freq=3)
    print(f"Vocab size={len(vocab)}")

    dense_tr_raw = np.array([extract_dense_53(s) for s in tr_samples], dtype=np.float32)
    dense_mean = dense_tr_raw.mean(axis=0)
    dense_std = np.maximum(dense_tr_raw.std(axis=0), 1e-4)

    ds_tr = TensorDatasetGPU(tr_samples, y_tr, m_tr, vocab, dense_mean, dense_std).to(device)
    ds_va = TensorDatasetGPU(va_samples, y_va, m_va, vocab, dense_mean, dense_std).to(device)

    val_preds_seeds = []
    seed_metrics = []
    criterion = nn.BCEWithLogitsLoss()

    for s_idx in range(args.seeds):
        torch.manual_seed(42 + s_idx * 101)
        np.random.seed(42 + s_idx * 101)

        model = SearchValueNet(len(vocab), args.emb_dim, 53, args.h1, args.h2, args.dropout).to(device)
        opt = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=args.wd)
        sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=args.epochs)

        best_ll = float("inf")
        best_state = None
        n_tr = ds_tr.y.shape[0]

        for epoch in range(1, args.epochs + 1):
            model.train()
            perm = torch.randperm(n_tr, device=device)
            for start in range(0, n_tr, args.batch):
                idx = perm[start:start + args.batch]
                d, hi, ha, hm, oi, oa, om, ei, ea, em, m_off, yb = ds_tr.slice(idx)
                opt.zero_grad(set_to_none=True)
                v = model(d, hi, ha, hm, oi, oa, om, ei, ea, em)
                loss = criterion(m_off + v, yb)
                loss.backward()
                torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
                opt.step()
            sched.step()

            v_va = eval_dataset(model, ds_va)
            p_va = 1.0 / (1.0 + np.exp(-np.clip(m_va + v_va, -20.0, 20.0)))
            va_ll = logloss_np(p_va, y_va)
            if va_ll < best_ll:
                best_ll = va_ll
                best_state = {k: v.detach().cpu().clone() for k, v in model.state_dict().items()}

        model.load_state_dict(best_state)
        model.to(device)
        v_va = eval_dataset(model, ds_va)
        p_va = 1.0 / (1.0 + np.exp(-np.clip(m_va + v_va, -20.0, 20.0)))
        va_ll = logloss_np(p_va, y_va)
        va_auc = auc_np(y_va, m_va + v_va)
        raw_auc = auc_np(y_va, v_va)
        print(f"[seed {s_idx}] Val LogLoss={va_ll:.5f} (dLL={base_ll_va - va_ll:+.5f}), Val AUC={va_auc:.5f}, Raw V_nn AUC={raw_auc:.5f}, std(V_nn)={np.std(v_va):.4f}")
        seed_metrics.append({"seed": s_idx, "val_logloss": va_ll, "val_auc": va_auc, "raw_auc": raw_auc, "v_std": float(np.std(v_va))})
        val_preds_seeds.append(v_va)
        export_model(model, vocab, dense_mean, dense_std, out / f"search-s{s_idx}.json")

    v_ens = np.mean(val_preds_seeds, axis=0)
    p_ens = 1.0 / (1.0 + np.exp(-np.clip(m_va + v_ens, -20.0, 20.0)))
    ens_ll = logloss_np(p_ens, y_va)
    ens_auc = auc_np(y_va, m_va + v_ens)
    ens_raw_auc = auc_np(y_va, v_ens)
    print(f"[ENSEMBLE {args.seeds} seeds] Val LogLoss={ens_ll:.5f} (dLL vs base={base_ll_va - ens_ll:+.5f}), Val AUC={ens_auc:.5f}, Raw V_nn AUC={ens_raw_auc:.5f}, std={np.std(v_ens):.4f}")

    # Export 100 exact verification samples & reference logits
    verify_n = min(100, len(va_samples))
    with (out / "verify-samples.jsonl").open("w", encoding="utf-8") as f:
        for s in va_samples[:verify_n]:
            f.write(json.dumps(s) + "\n")
    (out / "verify-s0-refs.json").write_text(json.dumps([float(x) for x in val_preds_seeds[0][:verify_n]]), encoding="utf-8")
    (out / "verify-ens-refs.json").write_text(json.dumps([float(x) for x in v_ens[:verify_n]]), encoding="utf-8")

    summary = {
        "train_samples": len(tr_samples),
        "val_samples": len(va_samples),
        "vocab_size": len(vocab),
        "base_val_logloss": base_ll_va,
        "base_val_auc": base_auc_va,
        "ens_val_logloss": ens_ll,
        "ens_val_auc": ens_auc,
        "ens_raw_auc": ens_raw_auc,
        "ens_v_std": float(np.std(v_ens)),
        "seeds": seed_metrics,
    }
    (out / "train-summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
