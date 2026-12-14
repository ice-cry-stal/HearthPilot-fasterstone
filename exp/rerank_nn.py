"""Option 2: Card-Embedding Residual MLP (Mini-NNUE) trained on RTX 4090 CUDA.

Encodes structured card sets (OwnHand, OwnBoard, EnemyBoard, OwnDeck, OppPlayed) via a shared
learned CardEmbedding table + attribute projections + pooling, concatenated with standardized
dense state features, and predicts a residual logit on top of GoldenPilot's ReplyScore anchor.
Exports weights to JSON for native pure-C# inference in CardEmbedMlpReranker.
"""
import argparse
import json
import math
from pathlib import Path

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
from torch.utils.data import Dataset, DataLoader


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


def load_samples(dirs):
    samples, ys, seeds = [], [], []
    for d in dirs:
        for line in (Path(d) / "games.jsonl").open(encoding="utf-8"):
            g = json.loads(line)
            if g["Winner"] < 0:
                continue
            y = 1.0 if g["Winner"] == g["Seat"] else 0.5 if g["Winner"] == 0 else 0.0
            for s in g.get("Samples", []):
                samples.append(s)
                ys.append(y)
                seeds.append(g["Seed"])
    return samples, np.asarray(ys, dtype=np.float32), np.asarray(seeds)


def build_vocab(samples, min_freq=20):
    counts = {}
    for s in samples:
        for c in s["Hand"]:
            counts[c["Id"]] = counts.get(c["Id"], 0) + 1
        for c in s["OwnBoard"]:
            counts[c["Id"]] = counts.get(c["Id"], 0) + 1
        for c in s["EnemyBoard"]:
            counts[c["Id"]] = counts.get(c["Id"], 0) + 1
        for c in s["OwnDeck"]:
            counts[c["Id"]] = counts.get(c["Id"], 0) + c["Count"]
        for c in s["OppPlayed"]:
            counts[c["Id"]] = counts.get(c["Id"], 0) + c["Count"]
    vocab = {"<UNK>": 0}
    for cid in sorted(k for k, v in counts.items() if v >= min_freq):
        vocab[cid] = len(vocab)
    return vocab


def fit_1d_anchor(r, y):
    # Pure torch/numpy Newton-Raphson for exact 1D logistic regression
    r = r.astype(np.float64)
    y = y.astype(np.float64)
    w, b = 0.5, 0.0
    for _ in range(30):
        z = np.clip(b + w * r, -25.0, 25.0)
        p = 1.0 / (1.0 + np.exp(-z))
        wt = p * (1.0 - p) + 1e-8
        g_b = np.sum(p - y)
        g_w = np.sum((p - y) * r)
        h_bb = np.sum(wt)
        h_bw = np.sum(wt * r)
        h_ww = np.sum(wt * r * r) + 1e-4
        det = h_bb * h_ww - h_bw * h_bw
        db = (h_ww * g_b - h_bw * g_w) / det
        dw = (-h_bw * g_b + h_bb * g_w) / det
        b -= db
        w -= dw
        if abs(db) + abs(dw) < 1e-9:
            break
    return float(w), float(b)


class StructuredDataset(Dataset):
    def __init__(self, samples, y, vocab, dense_mean, dense_std):
        self.y = y
        self.r = np.array([s["ReplyScore"] / 100.0 for s in samples], dtype=np.float32)
        dense = np.array([[s["ReplyScore"] / 100.0] + s["Dense"] for s in samples], dtype=np.float32)
        self.dense = (dense - dense_mean) / dense_std

        self.hand_ids, self.hand_attr = [], []
        self.ob_ids, self.ob_attr = [], []
        self.eb_ids, self.eb_attr = [], []
        self.deck_ids, self.deck_cnt = [], []
        self.op_ids, self.op_cnt = [], []

        for s in samples:
            self.hand_ids.append([vocab.get(c["Id"], 0) for c in s["Hand"]])
            self.hand_attr.append([[c["Cost"], c["CostDelta"], c["Playable"]] for c in s["Hand"]])

            self.ob_ids.append([vocab.get(c["Id"], 0) for c in s["OwnBoard"]])
            self.ob_attr.append([[c["Atk"], c["Hp"], c["Taunt"], c["Shield"], c["Frozen"], c["Deathrattle"], c["IsLoc"]] for c in s["OwnBoard"]])

            self.eb_ids.append([vocab.get(c["Id"], 0) for c in s["EnemyBoard"]])
            self.eb_attr.append([[c["Atk"], c["Hp"], c["Taunt"], c["Shield"], c["Frozen"], c["Deathrattle"], c["IsLoc"]] for c in s["EnemyBoard"]])

            self.deck_ids.append([vocab.get(c["Id"], 0) for c in s["OwnDeck"]])
            self.deck_cnt.append([float(c["Count"]) for c in s["OwnDeck"]])

            self.op_ids.append([vocab.get(c["Id"], 0) for c in s["OppPlayed"]])
            self.op_cnt.append([float(c["Count"]) for c in s["OppPlayed"]])

    def __len__(self):
        return len(self.y)

    def __getitem__(self, i):
        return (
            self.dense[i], self.r[i], self.y[i],
            self.hand_ids[i], self.hand_attr[i],
            self.ob_ids[i], self.ob_attr[i],
            self.eb_ids[i], self.eb_attr[i],
            self.deck_ids[i], self.deck_cnt[i],
            self.op_ids[i], self.op_cnt[i],
        )


def pad_cards(ids_list, attr_list, attr_dim):
    B = len(ids_list)
    L = max((len(x) for x in ids_list), default=0)
    if L == 0:
        return torch.zeros((B, 1), dtype=torch.long), torch.zeros((B, 1, attr_dim), dtype=torch.float32), torch.zeros((B, 1), dtype=torch.bool)
    ids = torch.zeros((B, L), dtype=torch.long)
    attr = torch.zeros((B, L, attr_dim), dtype=torch.float32)
    mask = torch.zeros((B, L), dtype=torch.bool)
    for b, (ci, ca) in enumerate(zip(ids_list, attr_list)):
        n = len(ci)
        if n > 0:
            ids[b, :n] = torch.tensor(ci, dtype=torch.long)
            attr[b, :n] = torch.tensor(ca, dtype=torch.float32)
            mask[b, :n] = True
    return ids, attr, mask


def pad_bag(ids_list, cnt_list):
    B = len(ids_list)
    L = max((len(x) for x in ids_list), default=0)
    if L == 0:
        return torch.zeros((B, 1), dtype=torch.long), torch.zeros((B, 1), dtype=torch.float32)
    ids = torch.zeros((B, L), dtype=torch.long)
    cnt = torch.zeros((B, L), dtype=torch.float32)
    for b, (ci, cc) in enumerate(zip(ids_list, cnt_list)):
        n = len(ci)
        if n > 0:
            ids[b, :n] = torch.tensor(ci, dtype=torch.long)
            cnt[b, :n] = torch.tensor(cc, dtype=torch.float32)
    return ids, cnt


def collate(batch):
    dense = torch.tensor(np.stack([b[0] for b in batch]), dtype=torch.float32)
    r = torch.tensor([b[1] for b in batch], dtype=torch.float32)
    y = torch.tensor([b[2] for b in batch], dtype=torch.float32)
    hi, ha, hm = pad_cards([b[3] for b in batch], [b[4] for b in batch], 3)
    obi, oba, obm = pad_cards([b[5] for b in batch], [b[6] for b in batch], 7)
    ebi, eba, ebm = pad_cards([b[7] for b in batch], [b[8] for b in batch], 7)
    di, dc = pad_bag([b[9] for b in batch], [b[10] for b in batch])
    oi, oc = pad_bag([b[11] for b in batch], [b[12] for b in batch])
    return dense, r, y, hi, ha, hm, obi, oba, obm, ebi, eba, ebm, di, dc, oi, oc


class CardEmbedResidualNet(nn.Module):
    def __init__(self, vocab_size, dense_dim, emb_dim=32, h1=192, h2=96, dropout=0.2):
        super().__init__()
        self.emb_dim = emb_dim
        self.card_emb = nn.Embedding(vocab_size, emb_dim)
        nn.init.normal_(self.card_emb.weight, std=0.05)
        self.hand_attr = nn.Linear(3, emb_dim)
        self.board_attr = nn.Linear(7, emb_dim)

        in_dim = dense_dim + 10 * emb_dim
        self.ln = nn.LayerNorm(in_dim, eps=1e-5)
        self.fc1 = nn.Linear(in_dim, h1)
        self.drop1 = nn.Dropout(dropout)
        self.fc2 = nn.Linear(h1, h2)
        self.drop2 = nn.Dropout(dropout * 0.75)
        self.fc3 = nn.Linear(h2, 1)
        # Start near zero residual so optimization begins cleanly at GoldenPilot's anchor
        nn.init.zeros_(self.fc3.weight)
        nn.init.zeros_(self.fc3.bias)

    def _pool_hand(self, ids, attr, mask):
        x = self.card_emb(ids) + self.hand_attr(attr)  # [B, L, D]
        m = mask.unsqueeze(-1).float()
        cnt = m.sum(dim=1)  # [B, 1]
        mean = (x * m).sum(dim=1) / cnt.clamp(min=1.0)
        x_masked = x.masked_fill(~mask.unsqueeze(-1), -1e9)
        mx = x_masked.max(dim=1).values
        mx = torch.where(cnt > 0, mx, torch.zeros_like(mx))
        return torch.cat([mean, mx], dim=-1)

    def _pool_board(self, ids, attr, mask):
        x = self.card_emb(ids) + self.board_attr(attr)
        m = mask.unsqueeze(-1).float()
        cnt = m.sum(dim=1)
        s = (x * m).sum(dim=1) / cnt.clamp(min=1.0).sqrt()
        x_masked = x.masked_fill(~mask.unsqueeze(-1), -1e9)
        mx = x_masked.max(dim=1).values
        mx = torch.where(cnt > 0, mx, torch.zeros_like(mx))
        return torch.cat([s, mx], dim=-1)

    def _pool_bag(self, ids, cnt):
        e = self.card_emb(ids)  # [B, L, D]
        tot = cnt.sum(dim=1, keepdim=True)  # [B, 1]
        s = (e * cnt.unsqueeze(-1)).sum(dim=1)
        mean = s / tot.clamp(min=1.0)
        scaled = s / tot.clamp(min=1.0).sqrt()
        return torch.cat([mean, scaled], dim=-1)

    def forward_residual(self, dense, hi, ha, hm, obi, oba, obm, ebi, eba, ebm, di, dc, oi, oc):
        feat = torch.cat([
            dense,
            self._pool_hand(hi, ha, hm),
            self._pool_board(obi, oba, obm),
            self._pool_board(ebi, eba, ebm),
            self._pool_bag(di, dc),
            self._pool_bag(oi, oc),
        ], dim=-1)
        h = self.ln(feat)
        h = self.drop1(F.gelu(self.fc1(h), approximate="tanh"))
        h = self.drop2(F.gelu(self.fc2(h), approximate="tanh"))
        return self.fc3(h).squeeze(-1)


def train_one(train_ds, val_ds, vocab_size, dense_dim, anchor_slope, anchor_bias, args, device, epochs_override=None):
    torch.manual_seed(42)
    np.random.seed(42)
    model = CardEmbedResidualNet(vocab_size, dense_dim, emb_dim=args.emb_dim, h1=args.h1, h2=args.h2, dropout=args.dropout).to(device)
    opt = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=args.wd)
    max_epochs = epochs_override if epochs_override is not None else args.epochs
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=max(1, max_epochs))

    tr_loader = DataLoader(train_ds, batch_size=args.batch_size, shuffle=True, collate_fn=collate)
    val_loader = DataLoader(val_ds, batch_size=512, shuffle=False, collate_fn=collate) if val_ds is not None else None

    best_ll, best_epoch, best_state, stale = float("inf"), 1, None, 0
    for ep in range(1, max_epochs + 1):
        model.train()
        for batch in tr_loader:
            dense, r, y, *rest = [t.to(device) for t in batch]
            res = model.forward_residual(dense, *rest)
            logit = anchor_bias + anchor_slope * r + res
            loss = F.binary_cross_entropy_with_logits(logit, y)
            opt.zero_grad()
            loss.backward()
            nn.utils.clip_grad_norm_(model.parameters(), 2.0)
            opt.step()
        sched.step()

        if val_loader is not None:
            model.eval()
            val_logits, val_ys, val_res = [], [], []
            with torch.no_grad():
                for batch in val_loader:
                    dense, r, y, *rest = [t.to(device) for t in batch]
                    res = model.forward_residual(dense, *rest)
                    val_res.append(res.cpu().numpy())
                    val_logits.append((anchor_bias + anchor_slope * r + res).cpu().numpy())
                    val_ys.append(y.cpu().numpy())
            vl = np.concatenate(val_logits)
            vy = np.concatenate(val_ys)
            vp = 1.0 / (1.0 + np.exp(-np.clip(vl, -30.0, 30.0)))
            ll = logloss_np(vp, vy)
            if ll < best_ll - 1e-5:
                best_ll = ll
                best_epoch = ep
                best_state = {k: v.detach().cpu().clone() for k, v in model.state_dict().items()}
                best_vp = vp
                best_vr = np.concatenate(val_res)
                stale = 0
            else:
                stale += 1
                if stale >= args.patience:
                    break
    if val_loader is not None and best_state is not None:
        model.load_state_dict(best_state)
        return model, best_epoch, best_ll, best_vp, best_vr
    return model, max_epochs, None, None, None


def main():
    p = argparse.ArgumentParser()
    p.add_argument("data", nargs="+")
    p.add_argument("--out", required=True)
    p.add_argument("--emb-dim", type=int, default=16)
    p.add_argument("--h1", type=int, default=96)
    p.add_argument("--h2", type=int, default=48)
    p.add_argument("--dropout", type=float, default=0.35)
    p.add_argument("--min-freq", type=int, default=20)
    p.add_argument("--lr", type=float, default=5e-4)
    p.add_argument("--wd", type=float, default=5e-2)
    p.add_argument("--batch-size", type=int, default=512)
    p.add_argument("--epochs", type=int, default=40)
    p.add_argument("--patience", type=int, default=8)
    p.add_argument("--val-frac", type=float, default=0.15)
    args = p.parse_args()

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    samples, y, seeds = load_samples(args.data)

    # Exact same seed split as rerank_lgbm.py!
    unique_seeds = np.sort(np.unique(seeds))
    rng = np.random.default_rng(2026)
    n_val = max(1, int(round(len(unique_seeds) * args.val_frac)))
    val_seeds = set(rng.choice(unique_seeds, size=n_val, replace=False).tolist())
    val_mask = np.isin(seeds, list(val_seeds))
    tr_mask = ~val_mask

    tr_samples = [s for s, m in zip(samples, tr_mask) if m]
    val_samples = [s for s, m in zip(samples, val_mask) if m]
    y_tr, y_val = y[tr_mask], y[val_mask]

    vocab = build_vocab(tr_samples, min_freq=args.min_freq)
    dense_tr = np.array([[s["ReplyScore"] / 100.0] + s["Dense"] for s in tr_samples], dtype=np.float32)
    mean_tr = dense_tr.mean(axis=0)
    std_tr = dense_tr.std(axis=0)
    std_tr[std_tr < 1e-6] = 1.0

    r_tr = np.array([s["ReplyScore"] / 100.0 for s in tr_samples], dtype=np.float32)
    r_val = np.array([s["ReplyScore"] / 100.0 for s in val_samples], dtype=np.float32)
    slope_tr, bias_tr = fit_1d_anchor(r_tr, y_tr)

    const_ll = logloss_np(np.full(len(y_val), float(y_tr.mean())), y_val)
    anchor_vp = 1.0 / (1.0 + np.exp(-np.clip(bias_tr + slope_tr * r_val, -30.0, 30.0)))
    anchor_ll = logloss_np(anchor_vp, y_val)
    anchor_brier = float(np.mean((anchor_vp - y_val) ** 2))
    anchor_auc = auc_np(y_val, anchor_vp)

    tr_ds = StructuredDataset(tr_samples, y_tr, vocab, mean_tr, std_tr)
    val_ds = StructuredDataset(val_samples, y_val, vocab, mean_tr, std_tr)
    _, best_ep, best_ll, best_vp, best_vr = train_one(
        tr_ds, val_ds, len(vocab), dense_tr.shape[1], slope_tr, bias_tr, args, device
    )
    val_brier = float(np.mean((best_vp - y_val) ** 2))
    val_auc = auc_np(y_val, best_vp)

    # Refit on all data using best_ep
    full_vocab = build_vocab(samples, min_freq=args.min_freq)
    dense_all = np.array([[s["ReplyScore"] / 100.0] + s["Dense"] for s in samples], dtype=np.float32)
    mean_all = dense_all.mean(axis=0)
    std_all = dense_all.std(axis=0)
    std_all[std_all < 1e-6] = 1.0
    r_all = np.array([s["ReplyScore"] / 100.0 for s in samples], dtype=np.float32)
    slope_all, bias_all = fit_1d_anchor(r_all, y)
    full_ds = StructuredDataset(samples, y, full_vocab, mean_all, std_all)
    final_model, _, _, _, _ = train_one(
        full_ds, None, len(full_vocab), dense_all.shape[1], slope_all, bias_all, args, device, epochs_override=best_ep
    )
    final_model.eval()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    sd = {k: v.detach().cpu().numpy() for k, v in final_model.state_dict().items()}
    export_obj = {
        "AnchorSlope": slope_all,
        "AnchorBias": bias_all,
        "Blend": 1.0,
        "EmbDim": int(args.emb_dim),
        "Vocab": full_vocab,
        "CardEmb": sd["card_emb.weight"].tolist(),
        "DenseMean": mean_all.tolist(),
        "DenseStd": std_all.tolist(),
        "HandAttrW": sd["hand_attr.weight"].tolist(),
        "HandAttrB": sd["hand_attr.bias"].tolist(),
        "BoardAttrW": sd["board_attr.weight"].tolist(),
        "BoardAttrB": sd["board_attr.bias"].tolist(),
        "LnGamma": sd["ln.weight"].tolist(),
        "LnBeta": sd["ln.bias"].tolist(),
        "LnEps": 1e-5,
        "W1": sd["fc1.weight"].tolist(),
        "B1": sd["fc1.bias"].tolist(),
        "W2": sd["fc2.weight"].tolist(),
        "B2": sd["fc2.bias"].tolist(),
        "W3": sd["fc3.weight"][0].tolist(),
        "B3": float(sd["fc3.bias"][0]),
    }
    (out / "mlp-rerank.json").write_text(json.dumps(export_obj), encoding="utf-8")

    # Save 64 reference samples & predictions for exact C# parity verification
    ref_n = min(64, len(samples))
    ref_ds = StructuredDataset(samples[:ref_n], y[:ref_n], full_vocab, mean_all, std_all)
    ref_loader = DataLoader(ref_ds, batch_size=64, shuffle=False, collate_fn=collate)
    with torch.no_grad():
        for batch in ref_loader:
            dense, r, _, *rest = [t.to(device) for t in batch]
            ref_logits = (bias_all + slope_all * r + final_model.forward_residual(dense, *rest)).cpu().numpy().tolist()
    with (out / "verify-samples.jsonl").open("w", encoding="utf-8") as f:
        for s in samples[:ref_n]:
            f.write(json.dumps(s, ensure_ascii=False) + "\n")
    (out / "verify-refs.json").write_text(json.dumps(ref_logits), encoding="utf-8")

    report = {
        "model": "option2_card_embed_mlp",
        "device": str(device),
        "gpu_name": torch.cuda.get_device_name(0) if torch.cuda.is_available() else "cpu",
        "rows": int(len(y)), "seeds": int(len(unique_seeds)), "val_rows": int(len(y_val)),
        "vocab_size": int(len(full_vocab)), "best_epoch": int(best_ep),
        "val_constant_logloss": round(const_ll, 5),
        "val_anchor_logloss": round(anchor_ll, 5),
        "val_model_logloss": round(best_ll, 5),
        "val_logloss_gain_over_anchor": round(anchor_ll - best_ll, 5),
        "val_anchor_brier": round(anchor_brier, 5),
        "val_model_brier": round(val_brier, 5),
        "val_anchor_auc": round(anchor_auc, 5),
        "val_model_auc": round(val_auc, 5),
        "anchor_slope": round(slope_all, 5), "anchor_bias": round(bias_all, 5),
        "residual_std": round(float(np.std(best_vr)), 4),
    }
    (out / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
