"""RTX 4090 CUDA: Gated-Attention Card-Embedding Residual MLP (v2) with multi-seed ensemble support.

Matches C# CardAttnMlpReranker bit-accurately (MaxAbsError < 1e-4).
"""
import argparse
import json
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


def extract_atom_summary(s):
    ownB = s.get("OwnBoard", [])
    oppB = s.get("EnemyBoard", [])
    hand = s.get("Hand", [])

    own_sum_atk = own_sum_hp = own_max_atk = own_max_hp = 0.0
    own_taunt = own_shield = own_dr = own_loc = 0.0
    for m in ownB:
        a, h = float(m["Atk"]), float(m["Hp"])
        own_sum_atk += a
        own_sum_hp += h
        if a > own_max_atk:
            own_max_atk = a
        if h > own_max_hp:
            own_max_hp = h
        own_taunt += float(m["Taunt"])
        own_shield += float(m["Shield"])
        own_dr += float(m["Deathrattle"])
        own_loc += float(m["IsLoc"])

    opp_sum_atk = opp_sum_hp = opp_max_atk = opp_max_hp = 0.0
    opp_taunt = opp_shield = opp_dr = opp_loc = 0.0
    for m in oppB:
        a, h = float(m["Atk"]), float(m["Hp"])
        opp_sum_atk += a
        opp_sum_hp += h
        if a > opp_max_atk:
            opp_max_atk = a
        if h > opp_max_hp:
            opp_max_hp = h
        opp_taunt += float(m["Taunt"])
        opp_shield += float(m["Shield"])
        opp_dr += float(m["Deathrattle"])
        opp_loc += float(m["IsLoc"])

    hand_sum_cost = hand_playable = hand_sum_disc = hand_max_disc = 0.0
    for c in hand:
        hand_sum_cost += float(c["Cost"])
        hand_playable += float(c["Playable"])
        d = float(c["CostDelta"])
        hand_sum_disc += d
        if d > hand_max_disc:
            hand_max_disc = d
    hand_avg_cost = hand_sum_cost / len(hand) if hand else 0.0

    return [
        float(np.clip((float(s["ReplyScore"]) - float(s["BestReplyScore"])) / 100.0, -10.0, 10.0)),
        float(s["Turn"]) / 20.0,
        float(s["SafeCount"]) / 10.0,
        float(len(ownB)), own_sum_atk, own_sum_hp, own_max_atk, own_max_hp, own_taunt, own_shield, own_dr, own_loc,
        float(len(oppB)), opp_sum_atk, opp_sum_hp, opp_max_atk, opp_max_hp, opp_taunt, opp_shield, opp_dr, opp_loc,
        own_sum_atk - opp_sum_atk, own_sum_hp - opp_sum_hp, float(len(ownB) - len(oppB)),
        float(len(hand)), hand_playable, hand_sum_cost, hand_avg_cost, hand_sum_disc, hand_max_disc,
    ]


def load_samples(dirs, recency_weights=None):
    samples, ys, seeds, rec_w = [], [], [], []
    for idx, d in enumerate(dirs):
        rw = recency_weights[idx] if recency_weights and idx < len(recency_weights) else 1.0
        for line in (Path(d) / "games.jsonl").open(encoding="utf-8"):
            g = json.loads(line)
            if g["Winner"] < 0:
                continue
            y = 1.0 if g["Winner"] == g["Seat"] else 0.5 if g["Winner"] == 0 else 0.0
            for s in g.get("Samples", []):
                samples.append(s)
                ys.append(y)
                seeds.append(g["Seed"])
                rec_w.append(rw)
    return samples, np.asarray(ys, dtype=np.float32), np.asarray(seeds), np.asarray(rec_w, dtype=np.float32)


def build_vocab(samples, min_freq=15):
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


def make_dense(samples):
    return np.array([
        [float(np.clip(s["ReplyScore"] / 100.0, -6.0, 6.0))]
        + [float(np.clip(v, -50.0, 50.0)) for v in s["Dense"]]
        + extract_atom_summary(s)
        for s in samples
    ], dtype=np.float32)


class StructuredDataset:
    """Pre-padded tensor container for fast GPU slicing without per-batch Python overhead."""
    def __init__(self, samples, y, rec_w, vocab, dense_mean, dense_std, device=None):
        self.y = torch.tensor(y, dtype=torch.float32)
        self.w = torch.tensor(rec_w, dtype=torch.float32)
        self.r = torch.tensor([float(np.clip(s["ReplyScore"] / 100.0, -6.0, 6.0)) for s in samples], dtype=torch.float32)
        dense = (make_dense(samples) - dense_mean) / dense_std
        self.dense = torch.tensor(dense, dtype=torch.float32)

        n = len(samples)
        mh = max((len(s["Hand"]) for s in samples), default=1) or 1
        mob = max((len(s["OwnBoard"]) for s in samples), default=1) or 1
        meb = max((len(s["EnemyBoard"]) for s in samples), default=1) or 1
        md = max((len(s["OwnDeck"]) for s in samples), default=1) or 1
        mop = max((len(s["OppPlayed"]) for s in samples), default=1) or 1

        self.hi = torch.zeros((n, mh), dtype=torch.long)
        self.ha = torch.zeros((n, mh, 3), dtype=torch.float32)
        self.hm = torch.zeros((n, mh), dtype=torch.bool)

        self.obi = torch.zeros((n, mob), dtype=torch.long)
        self.oba = torch.zeros((n, mob, 7), dtype=torch.float32)
        self.obm = torch.zeros((n, mob), dtype=torch.bool)

        self.ebi = torch.zeros((n, meb), dtype=torch.long)
        self.eba = torch.zeros((n, meb, 7), dtype=torch.float32)
        self.ebm = torch.zeros((n, meb), dtype=torch.bool)

        self.di = torch.zeros((n, md), dtype=torch.long)
        self.dc = torch.zeros((n, md), dtype=torch.float32)

        self.oi = torch.zeros((n, mop), dtype=torch.long)
        self.oc = torch.zeros((n, mop), dtype=torch.float32)

        for i, s in enumerate(samples):
            for j, c in enumerate(s["Hand"]):
                self.hi[i, j] = vocab.get(c["Id"], 0)
                self.ha[i, j, 0] = c["Cost"]; self.ha[i, j, 1] = c["CostDelta"]; self.ha[i, j, 2] = c["Playable"]
                self.hm[i, j] = True
            for j, c in enumerate(s["OwnBoard"]):
                self.obi[i, j] = vocab.get(c["Id"], 0)
                self.oba[i, j, 0] = c["Atk"]; self.oba[i, j, 1] = c["Hp"]; self.oba[i, j, 2] = c["Taunt"]
                self.oba[i, j, 3] = c["Shield"]; self.oba[i, j, 4] = c["Frozen"]; self.oba[i, j, 5] = c["Deathrattle"]; self.oba[i, j, 6] = c["IsLoc"]
                self.obm[i, j] = True
            for j, c in enumerate(s["EnemyBoard"]):
                self.ebi[i, j] = vocab.get(c["Id"], 0)
                self.eba[i, j, 0] = c["Atk"]; self.eba[i, j, 1] = c["Hp"]; self.eba[i, j, 2] = c["Taunt"]
                self.eba[i, j, 3] = c["Shield"]; self.eba[i, j, 4] = c["Frozen"]; self.eba[i, j, 5] = c["Deathrattle"]; self.eba[i, j, 6] = c["IsLoc"]
                self.ebm[i, j] = True
            for j, c in enumerate(s["OwnDeck"]):
                self.di[i, j] = vocab.get(c["Id"], 0)
                self.dc[i, j] = float(c["Count"])
            for j, c in enumerate(s["OppPlayed"]):
                self.oi[i, j] = vocab.get(c["Id"], 0)
                self.oc[i, j] = float(c["Count"])

        if device is not None and device.type == "cuda":
            for attr in ("y", "w", "r", "dense", "hi", "ha", "hm", "obi", "oba", "obm", "ebi", "eba", "ebm", "di", "dc", "oi", "oc"):
                setattr(self, attr, getattr(self, attr).to(device))

    def __len__(self):
        return len(self.y)

    def iter_batches(self, batch_size, shuffle=False):
        n = len(self.y)
        if shuffle:
            perm = torch.randperm(n, device=self.y.device)
            for s in range(0, n, batch_size):
                idx = perm[s:s + batch_size]
                yield (self.dense[idx], self.r[idx], self.y[idx], self.w[idx],
                       self.hi[idx], self.ha[idx], self.hm[idx],
                       self.obi[idx], self.oba[idx], self.obm[idx],
                       self.ebi[idx], self.eba[idx], self.ebm[idx],
                       self.di[idx], self.dc[idx], self.oi[idx], self.oc[idx])
        else:
            for s in range(0, n, batch_size):
                e = min(n, s + batch_size)
                yield (self.dense[s:e], self.r[s:e], self.y[s:e], self.w[s:e],
                       self.hi[s:e], self.ha[s:e], self.hm[s:e],
                       self.obi[s:e], self.oba[s:e], self.obm[s:e],
                       self.ebi[s:e], self.eba[s:e], self.ebm[s:e],
                       self.di[s:e], self.dc[s:e], self.oi[s:e], self.oc[s:e])


class CardAttnMlpNet(nn.Module):
    def __init__(self, vocab_size, dense_dim, emb_dim=32, hidden=256, dropout=0.25):
        super().__init__()
        self.emb_dim = emb_dim
        self.card_emb = nn.Embedding(vocab_size, emb_dim)
        nn.init.normal_(self.card_emb.weight, std=0.05)
        self.hand_attr = nn.Linear(3, emb_dim)
        self.board_attr = nn.Linear(7, emb_dim)
        self.hand_attn = nn.Linear(emb_dim, 1)
        self.ob_attn = nn.Linear(emb_dim, 1)
        self.eb_attn = nn.Linear(emb_dim, 1)

        in_dim = dense_dim + 10 * emb_dim
        self.ln = nn.LayerNorm(in_dim, eps=1e-5)
        self.fc1 = nn.Linear(in_dim, hidden)
        self.drop1 = nn.Dropout(dropout)
        self.fc2 = nn.Linear(hidden, hidden)
        self.drop2 = nn.Dropout(dropout)
        self.fc3 = nn.Linear(hidden, 1)
        nn.init.zeros_(self.fc3.weight)
        nn.init.zeros_(self.fc3.bias)

    def _pool_attn(self, x, mask, attn_layer):
        # x: [B, L, D], mask: [B, L]
        logits = attn_layer(torch.tanh(x)).squeeze(-1)  # [B, L]
        logits = logits.masked_fill(~mask, -1e9)
        attn_w = torch.softmax(logits, dim=1) * mask.float()
        attn_pool = (x * attn_w.unsqueeze(-1)).sum(dim=1)
        x_masked = x.masked_fill(~mask.unsqueeze(-1), -1e9)
        mx = x_masked.max(dim=1).values
        has_any = (mask.sum(dim=1, keepdim=True) > 0)
        mx = torch.where(has_any, mx, torch.zeros_like(mx))
        return torch.cat([attn_pool, mx], dim=-1)

    def _pool_bag(self, ids, cnt):
        e = self.card_emb(ids)
        tot = cnt.sum(dim=1, keepdim=True)
        s = (e * cnt.unsqueeze(-1)).sum(dim=1)
        mean = s / tot.clamp(min=1.0)
        scaled = s / tot.clamp(min=1.0).sqrt()
        return torch.cat([mean, scaled], dim=-1)

    def forward_residual(self, dense, hi, ha, hm, obi, oba, obm, ebi, eba, ebm, di, dc, oi, oc):
        hx = self.card_emb(hi) + self.hand_attr(ha)
        obx = self.card_emb(obi) + self.board_attr(oba)
        ebx = self.card_emb(ebi) + self.board_attr(eba)
        feat = torch.cat([
            dense,
            self._pool_attn(hx, hm, self.hand_attn),
            self._pool_attn(obx, obm, self.ob_attn),
            self._pool_attn(ebx, ebm, self.eb_attn),
            self._pool_bag(di, dc),
            self._pool_bag(oi, oc),
        ], dim=-1)
        h0 = self.ln(feat)
        h1 = self.drop1(F.gelu(self.fc1(h0), approximate="tanh"))
        h2 = h1 + self.drop2(F.gelu(self.fc2(h1), approximate="tanh"))
        return self.fc3(h2).squeeze(-1)


def train_one(train_ds, val_ds, vocab_size, dense_dim, anchor_slope, anchor_bias, args, device, seed, epochs_override=None):
    torch.manual_seed(seed)
    np.random.seed(seed)
    model = CardAttnMlpNet(vocab_size, dense_dim, emb_dim=args.emb_dim, hidden=args.hidden, dropout=args.dropout).to(device)
    opt = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=args.wd)
    max_epochs = epochs_override if epochs_override is not None else args.epochs
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=max(1, max_epochs))

    best_ll, best_epoch, best_state, stale = float("inf"), 1, None, 0
    for ep in range(1, max_epochs + 1):
        model.train()
        for batch in train_ds.iter_batches(args.batch_size, shuffle=True):
            dense, r, y, w, *rest = [t.to(device) for t in batch]
            res = model.forward_residual(dense, *rest)
            logit = anchor_bias + anchor_slope * r + res
            loss_vec = F.binary_cross_entropy_with_logits(logit, y, reduction="none")
            loss = (loss_vec * w).mean()
            opt.zero_grad()
            loss.backward()
            nn.utils.clip_grad_norm_(model.parameters(), 2.0)
            opt.step()
        sched.step()

        if val_ds is not None:
            model.eval()
            val_logits, val_ys, val_res = [], [], []
            with torch.no_grad():
                for batch in val_ds.iter_batches(2048, shuffle=False):
                    dense, r, y, _, *rest = [t.to(device) for t in batch]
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
                best_vr = np.concatenate(val_res)
                stale = 0
            else:
                stale += 1
                if stale >= args.patience:
                    break
    if val_ds is not None and best_state is not None:
        model.load_state_dict(best_state)
        return model, best_epoch, best_ll, best_vr
    return model, max_epochs, None, None


def export_model(model, slope, bias, vocab, mean_all, std_all, emb_dim, out_path):
    sd = {k: v.detach().cpu().numpy() for k, v in model.state_dict().items()}
    obj = {
        "AnchorSlope": slope,
        "AnchorBias": bias,
        "Blend": 1.0,
        "EmbDim": int(emb_dim),
        "Vocab": vocab,
        "CardEmb": sd["card_emb.weight"].tolist(),
        "DenseMean": mean_all.tolist(),
        "DenseStd": std_all.tolist(),
        "HandAttrW": sd["hand_attr.weight"].tolist(),
        "HandAttrB": sd["hand_attr.bias"].tolist(),
        "BoardAttrW": sd["board_attr.weight"].tolist(),
        "BoardAttrB": sd["board_attr.bias"].tolist(),
        "HandAttnW": sd["hand_attn.weight"][0].tolist(),
        "HandAttnB": float(sd["hand_attn.bias"][0]),
        "OwnBoardAttnW": sd["ob_attn.weight"][0].tolist(),
        "OwnBoardAttnB": float(sd["ob_attn.bias"][0]),
        "EnemyBoardAttnW": sd["eb_attn.weight"][0].tolist(),
        "EnemyBoardAttnB": float(sd["eb_attn.bias"][0]),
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
    Path(out_path).write_text(json.dumps(obj), encoding="utf-8")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("data", nargs="+")
    p.add_argument("--out", required=True)
    p.add_argument("--emb-dim", type=int, default=32)
    p.add_argument("--hidden", type=int, default=256)
    p.add_argument("--dropout", type=float, default=0.30)
    p.add_argument("--min-freq", type=int, default=15)
    p.add_argument("--lr", type=float, default=8e-4)
    p.add_argument("--wd", type=float, default=2e-2)
    p.add_argument("--batch-size", type=int, default=512)
    p.add_argument("--epochs", type=int, default=35)
    p.add_argument("--patience", type=int, default=8)
    p.add_argument("--seeds", type=int, default=3)
    p.add_argument("--recency-weights", default="")
    p.add_argument("--val-frac", type=float, default=0.15)
    args = p.parse_args()

    rw_list = [float(x) for x in args.recency_weights.split(",") if x.strip()] if args.recency_weights else None
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    samples, y, seeds, rec_w = load_samples(args.data, rw_list)

    unique_seeds = np.sort(np.unique(seeds))
    rng = np.random.default_rng(2026)
    n_val = max(1, int(round(len(unique_seeds) * args.val_frac)))
    val_seeds = set(rng.choice(unique_seeds, size=n_val, replace=False).tolist())
    val_mask = np.isin(seeds, list(val_seeds))
    tr_mask = ~val_mask

    tr_samples = [s for s, m in zip(samples, tr_mask) if m]
    val_samples = [s for s, m in zip(samples, val_mask) if m]
    y_tr, y_val = y[tr_mask], y[val_mask]
    rw_tr, rw_val = rec_w[tr_mask], rec_w[val_mask]

    vocab = build_vocab(tr_samples, min_freq=args.min_freq)
    dense_tr = make_dense(tr_samples)
    mean_tr = dense_tr.mean(axis=0)
    std_tr = dense_tr.std(axis=0)
    std_tr[std_tr < 1e-6] = 1.0

    r_tr = np.array([float(np.clip(s["ReplyScore"] / 100.0, -6.0, 6.0)) for s in tr_samples], dtype=np.float32)
    r_val = np.array([float(np.clip(s["ReplyScore"] / 100.0, -6.0, 6.0)) for s in val_samples], dtype=np.float32)
    slope_tr, bias_tr = fit_1d_anchor(r_tr, y_tr)

    const_ll = logloss_np(np.full(len(y_val), float(y_tr.mean())), y_val)
    anchor_vp = 1.0 / (1.0 + np.exp(-np.clip(bias_tr + slope_tr * r_val, -30.0, 30.0)))
    anchor_ll = logloss_np(anchor_vp, y_val)
    anchor_brier = float(np.mean((anchor_vp - y_val) ** 2))
    anchor_auc = auc_np(y_val, anchor_vp)

    tr_ds = StructuredDataset(tr_samples, y_tr, rw_tr, vocab, mean_tr, std_tr, device=device)
    val_ds = StructuredDataset(val_samples, y_val, rw_val, vocab, mean_tr, std_tr, device=device)

    best_eps = []
    val_res_sum = np.zeros(len(y_val), dtype=np.float64)
    for k in range(args.seeds):
        _, ep, _, vr = train_one(tr_ds, val_ds, len(vocab), dense_tr.shape[1], slope_tr, bias_tr, args, device, seed=42 + k * 101)
        best_eps.append(ep)
        val_res_sum += vr

    res_val = val_res_sum / args.seeds
    init_val = bias_tr + slope_tr * r_val
    ens_vp = 1.0 / (1.0 + np.exp(-np.clip(init_val + res_val, -30.0, 30.0)))
    val_ll = logloss_np(ens_vp, y_val)
    val_brier = float(np.mean((ens_vp - y_val) ** 2))
    val_auc = auc_np(y_val, ens_vp)

    # Refit ensemble on 100% of data
    full_vocab = build_vocab(samples, min_freq=args.min_freq)
    dense_all = make_dense(samples)
    mean_all = dense_all.mean(axis=0)
    std_all = dense_all.std(axis=0)
    std_all[std_all < 1e-6] = 1.0
    r_all = np.array([float(np.clip(s["ReplyScore"] / 100.0, -6.0, 6.0)) for s in samples], dtype=np.float32)
    slope_all, bias_all = fit_1d_anchor(r_all, y)
    full_ds = StructuredDataset(samples, y, rec_w, full_vocab, mean_all, std_all, device=device)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    models = []
    for k in range(args.seeds):
        m, _, _, _ = train_one(full_ds, None, len(full_vocab), dense_all.shape[1], slope_all, bias_all, args, device, seed=42 + k * 101, epochs_override=best_eps[k])
        m.eval()
        models.append(m)
        export_model(m, slope_all, bias_all, full_vocab, mean_all, std_all, args.emb_dim, out / f"attn-s{k}.json")
    # Save s0 also as attn-rerank.json for single-file convenience
    export_model(models[0], slope_all, bias_all, full_vocab, mean_all, std_all, args.emb_dim, out / "attn-rerank.json")

    # 64 exact reference logits for C# verification (using attn-s0 and ensemble combo!)
    ref_n = min(64, len(samples))
    ref_ds = StructuredDataset(samples[:ref_n], y[:ref_n], rec_w[:ref_n], full_vocab, mean_all, std_all, device=device)
    with torch.no_grad():
        for batch in ref_ds.iter_batches(64, shuffle=False):
            dense, r_b, _, _, *rest = [t.to(device) for t in batch]
            logits_k = [(bias_all + slope_all * r_b + m.forward_residual(dense, *rest)).cpu().numpy() for m in models]
    ref_s0 = logits_k[0].tolist()
    ref_ens = np.mean(logits_k, axis=0).tolist()
    with (out / "verify-samples.jsonl").open("w", encoding="utf-8") as f:
        for s in samples[:ref_n]:
            f.write(json.dumps(s, ensure_ascii=False) + "\n")
    (out / "verify-refs.json").write_text(json.dumps(ref_s0), encoding="utf-8")
    (out / "verify-ens-refs.json").write_text(json.dumps(ref_ens), encoding="utf-8")

    np.savez(out / "val-preds.npz", init_val=init_val, res_val=res_val, y_val=y_val)

    report = {
        "model": f"option2_attn_mlp_ens{args.seeds}",
        "device": str(device),
        "gpu_name": torch.cuda.get_device_name(0) if torch.cuda.is_available() else "cpu",
        "rows": int(len(y)), "seeds": int(len(unique_seeds)), "val_rows": int(len(y_val)),
        "dense_dim": int(dense_all.shape[1]), "vocab_size": int(len(full_vocab)),
        "best_epochs": best_eps,
        "val_constant_logloss": round(const_ll, 5),
        "val_anchor_logloss": round(anchor_ll, 5),
        "val_model_logloss": round(val_ll, 5),
        "val_logloss_gain_over_anchor": round(anchor_ll - val_ll, 5),
        "val_anchor_brier": round(anchor_brier, 5),
        "val_model_brier": round(val_brier, 5),
        "val_anchor_auc": round(anchor_auc, 5),
        "val_model_auc": round(val_auc, 5),
        "anchor_slope": round(slope_all, 5), "anchor_bias": round(bias_all, 5),
        "residual_std": round(float(np.std(res_val)), 4),
    }
    (out / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
