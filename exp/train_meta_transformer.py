"""RTX 4090 CUDA: 2-Layer 4-Head Pre-LN Multi-Head Self-Attention Finalist Reranker (MetaTransformer).

Attends across [CLS] (dense + deck + oppPlayed) and every individual Hand, OwnBoard, and EnemyBoard card token,
solving fine-grained board trade & multi-card synergy blindness. Matches C# MetaTransformer.cs bit-accurately.
"""
import argparse
import json
import math
from pathlib import Path

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

from train_meta_net import (
    BOARD_V5_FIELDS,
    HAND_V5_FIELDS,
    auc_np,
    board_attributes,
    compute_hierarchical_matchup_offsets,
    compute_td_lambda_targets,
    effect_attributes,
    extract_aura4,
    extract_dense64,
    extract_global_rules12,
    hand_attributes,
    logloss_np,
    make_optimizer,
    predict_teacher_ensemble,
)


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


def load_turn1plus_samples(dirs, weights=None):
    samples, ys, seeds, rec_w, pair_keys, traj_ids = [], [], [], [], [], []
    game_uid = 0
    for idx, d in enumerate(dirs):
        w = weights[idx] if weights and idx < len(weights) else 1.0
        for line in (Path(d) / "games.jsonl").open(encoding="utf-8"):
            g = json.loads(line)
            if g["Winner"] < 0:
                continue
            seed = int(g["Seed"])
            game_uid += 1
            for s in g.get("Samples", []):
                if s.get("IsRoot"):
                    continue
                if int(s["Turn"]) < 1:
                    continue
                seat = int(s["Seat"])
                y = 1.0 if g["Winner"] == seat else 0.5 if g["Winner"] == 0 else 0.0
                samples.append(s)
                ys.append(y)
                seeds.append(seed)
                rec_w.append(w)
                pair_keys.append((s["OwnDeckLabel"], s["OppDeckLabel"]))
                traj_ids.append((game_uid, seat, int(s["Turn"])))
    return (
        samples,
        np.asarray(ys, dtype=np.float32),
        np.asarray(seeds, dtype=np.int64),
        np.asarray(rec_w, dtype=np.float32),
        pair_keys,
        traj_ids,
    )


def extract_dense(s, use_temporal=False, use_v5=False, use_v6=False):
    d64 = extract_dense64(s)
    r_score = float(np.clip(float(s.get("ReplyScore", 0.0)) / 100.0, -6.0, 6.0))
    r_diff = float(np.clip((float(s.get("ReplyScore", 0.0)) - float(s.get("BestReplyScore", 0.0))) / 100.0, -6.0, 6.0))
    safe_cnt = float(np.clip(float(s.get("SafeCount", 1)) / 10.0, -50.0, 50.0))
    base = d64 + [r_score, r_diff, safe_cnt]
    if use_temporal:
        t12 = s.get("Temporal12") or []
        base += [float(np.clip(t12[i], -10.0, 10.0)) for i in range(12)] if len(t12) >= 12 else [0.0] * 12
    if use_v6:
        base += extract_global_rules12(s)
    elif use_v5:
        base += extract_aura4(s)
    return base


def build_vocab(samples, min_freq=3, include_effects=False):
    counts = {}
    for s in samples:
        for c in s.get("Hand", []):
            counts[c["Id"]] = counts.get(c["Id"], 0) + 1
        for c in s.get("OwnBoard", []):
            counts[c["Id"]] = counts.get(c["Id"], 0) + 1
        for c in s.get("EnemyBoard", []):
            counts[c["Id"]] = counts.get(c["Id"], 0) + 1
        if include_effects:
            for key in ("OwnEffects", "EnemyEffects"):
                for c in s.get(key) or []:
                    counts[c["Id"]] = counts.get(c["Id"], 0) + 1
        for c in s.get("OwnDeck", []):
            counts[c["Id"]] = counts.get(c["Id"], 0) + int(c["Count"])
        for c in s.get("OppPlayed", []):
            counts[c["Id"]] = counts.get(c["Id"], 0) + int(c["Count"])
    vocab = {"<UNK>": 0}
    for cid in sorted(k for k, v in counts.items() if v >= min_freq):
        vocab[cid] = len(vocab)
    return vocab


class TransformerDatasetGPU:
    def __init__(self, samples, y, rec_w, anchor_logit, vocab, dense_mean, dense_std,
                 use_temporal=False, v5_features=False, use_effects=False, use_v6=False):
        n = len(samples)
        extended_attrs = v5_features or use_v6
        h_attr_dim = 3 + (len(HAND_V5_FIELDS) if extended_attrs else 0)
        b_attr_dim = 7 + (len(BOARD_V5_FIELDS) if extended_attrs else 0)
        dense_raw = np.array([extract_dense(s, use_temporal, v5_features, use_v6) for s in samples], dtype=np.float32)
        dense_norm = (dense_raw - dense_mean) / dense_std

        max_tok = max(
            (
                1 + len(s.get("Hand", [])) + len(s.get("OwnBoard", [])) + len(s.get("EnemyBoard", []))
                + (len(s.get("OwnEffects") or []) + len(s.get("EnemyEffects") or []) if use_effects else 0)
                for s in samples
            ),
            default=2,
        )
        max_d = max((len(s.get("OwnDeck", [])) for s in samples), default=1)
        max_p = max((len(s.get("OppPlayed", [])) for s in samples), default=1)
        max_d, max_p = max(1, max_d), max(1, max_p)

        tok_id = np.zeros((n, max_tok), dtype=np.int64)
        tok_zone = np.zeros((n, max_tok), dtype=np.int64)
        tok_hattr = np.zeros((n, max_tok, h_attr_dim), dtype=np.float32)
        tok_battr = np.zeros((n, max_tok, b_attr_dim), dtype=np.float32)
        tok_eattr = np.zeros((n, max_tok, 7), dtype=np.float32) if use_effects else None
        tok_mask = np.zeros((n, max_tok), dtype=np.bool_)

        d_id = np.zeros((n, max_d), dtype=np.int64)
        d_wt = np.zeros((n, max_d), dtype=np.float32)
        p_id = np.zeros((n, max_p), dtype=np.int64)
        p_wt = np.zeros((n, max_p), dtype=np.float32)

        for i, s in enumerate(samples):
            tok_zone[i, 0] = 0
            tok_mask[i, 0] = True
            t = 1
            for c in s.get("Hand", []):
                tok_id[i, t] = vocab.get(c["Id"], 0)
                tok_zone[i, t] = 1
                tok_hattr[i, t] = hand_attributes(c, h_attr_dim, include_playable=True)
                tok_mask[i, t] = True
                t += 1
            for c in s.get("OwnBoard", []):
                tok_id[i, t] = vocab.get(c["Id"], 0)
                tok_zone[i, t] = 2
                tok_battr[i, t] = board_attributes(c, extended_attrs)
                tok_mask[i, t] = True
                t += 1
            for c in s.get("EnemyBoard", []):
                tok_id[i, t] = vocab.get(c["Id"], 0)
                tok_zone[i, t] = 3
                tok_battr[i, t] = board_attributes(c, extended_attrs)
                tok_mask[i, t] = True
                t += 1

            if use_effects:
                for zone, key in ((4, "OwnEffects"), (5, "EnemyEffects")):
                    for c in s.get(key) or []:
                        if int(c.get("Kind", 0)) >= 5:
                            continue
                        tok_id[i, t] = vocab.get(c["Id"], 0)
                        tok_zone[i, t] = zone
                        tok_eattr[i, t] = effect_attributes(c)
                        tok_mask[i, t] = True
                        t += 1

            for k, c in enumerate(s.get("OwnDeck", [])):
                d_id[i, k] = vocab.get(c["Id"], 0)
                d_wt[i, k] = float(c["Count"])
            for k, c in enumerate(s.get("OppPlayed", [])):
                p_id[i, k] = vocab.get(c["Id"], 0)
                p_wt[i, k] = float(c["Count"])

        self.y = torch.from_numpy(y)
        self.rec_w = torch.from_numpy(rec_w)
        self.anchor = torch.from_numpy(anchor_logit.astype(np.float32))
        self.dense = torch.from_numpy(dense_norm)
        self.tok_id = torch.from_numpy(tok_id)
        self.tok_zone = torch.from_numpy(tok_zone)
        self.tok_hattr = torch.from_numpy(tok_hattr)
        self.tok_battr = torch.from_numpy(tok_battr)
        self.tok_eattr = torch.from_numpy(tok_eattr) if tok_eattr is not None else None
        self.tok_mask = torch.from_numpy(tok_mask)
        self.d_id, self.d_wt = torch.from_numpy(d_id), torch.from_numpy(d_wt)
        self.p_id, self.p_wt = torch.from_numpy(p_id), torch.from_numpy(p_wt)

    def to(self, device):
        for attr in (
            "y", "rec_w", "anchor", "dense",
            "tok_id", "tok_zone", "tok_hattr", "tok_battr", "tok_mask",
            "d_id", "d_wt", "p_id", "p_wt",
        ):
            setattr(self, attr, getattr(self, attr).to(device, non_blocking=True))
        if self.tok_eattr is not None:
            self.tok_eattr = self.tok_eattr.to(device, non_blocking=True)
        return self

    def slice(self, idx):
        return (
            self.dense[idx],
            self.tok_id[idx], self.tok_zone[idx], self.tok_hattr[idx], self.tok_battr[idx], self.tok_mask[idx],
            self.d_id[idx], self.d_wt[idx], self.p_id[idx], self.p_wt[idx],
            self.anchor[idx], self.y[idx], self.rec_w[idx],
            self.tok_eattr[idx] if self.tok_eattr is not None else None,
        )


class PreLNBlock(nn.Module):
    def __init__(self, d_model=64, n_heads=4, ffn_dim=128, dropout=0.15):
        super().__init__()
        self.d_model = d_model
        self.n_heads = n_heads
        self.head_dim = d_model // n_heads
        self.ln1 = nn.LayerNorm(d_model, eps=1e-5)
        self.qkv = nn.Linear(d_model, 3 * d_model)
        self.out = nn.Linear(d_model, d_model)
        self.ln2 = nn.LayerNorm(d_model, eps=1e-5)
        self.ffn1 = nn.Linear(d_model, ffn_dim)
        self.ffn2 = nn.Linear(ffn_dim, d_model)
        self.drop = nn.Dropout(dropout)

    def forward(self, x, valid_mask):
        b, n, dm = x.shape
        h_in = self.ln1(x)
        qkv = self.qkv(h_in).view(b, n, 3, self.n_heads, self.head_dim)
        q = qkv[:, :, 0].transpose(1, 2)  # [B, H, N, Hd]
        k = qkv[:, :, 1].transpose(1, 2)
        v = qkv[:, :, 2].transpose(1, 2)
        att = torch.matmul(q, k.transpose(-2, -1)) * (1.0 / math.sqrt(self.head_dim))
        att = att.masked_fill(~valid_mask[:, None, None, :], -1e9)
        w = torch.softmax(att, dim=-1)
        w = self.drop(w)
        ctx = torch.matmul(w, v).transpose(1, 2).contiguous().view(b, n, dm)
        x = x + self.drop(self.out(ctx))

        h2 = self.ln2(x)
        x = x + self.drop(self.ffn2(self.drop(F.relu(self.ffn1(h2)))))
        return x


class MetaTransformer(nn.Module):
    def __init__(self, vocab_size, emb_dim=32, d_model=64, n_heads=4, ffn_dim=128, n_layers=2, dropout=0.15, dense_dim=67,
                 *, h_attr_dim=3, b_attr_dim=7, board_id_dropout=0.0, use_effects=False):
        super().__init__()
        self.emb_dim = emb_dim
        self.d_model = d_model
        self.n_heads = n_heads
        self.ffn_dim = ffn_dim
        self.board_id_dropout = board_id_dropout

        self.card_emb = nn.Embedding(vocab_size, emb_dim)
        nn.init.normal_(self.card_emb.weight, std=0.05)

        self.cls_proj = nn.Linear(dense_dim + 2 * emb_dim, d_model)
        self.hand_attr = nn.Linear(h_attr_dim, emb_dim)
        self.board_attr = nn.Linear(b_attr_dim, emb_dim)
        self.effect_attr = nn.Linear(7, emb_dim) if use_effects else None
        self.tok_proj = nn.Linear(emb_dim, d_model)
        n_zones = 6 if use_effects else 4
        self.zone_emb = nn.Embedding(n_zones, d_model)
        nn.init.normal_(self.zone_emb.weight, std=0.05)

        self.blocks = nn.ModuleList([PreLNBlock(d_model, n_heads, ffn_dim, dropout) for _ in range(n_layers)])
        self.ln_out = nn.LayerNorm(d_model, eps=1e-5)
        self.head = nn.Linear(d_model, 1)

    def _pool_bag(self, ids, weights):
        emb = self.card_emb(ids)
        w_exp = weights.unsqueeze(-1)
        total = weights.sum(dim=1, keepdim=True).clamp(min=1.0)
        return (emb * w_exp).sum(dim=1) / total

    def forward(self, dense, tok_id, tok_zone, tok_hattr, tok_battr, tok_mask, d_id, d_wt, p_id, p_wt, tok_eattr=None):
        d_mean = self._pool_bag(d_id, d_wt)
        p_mean = self._pool_bag(p_id, p_wt)
        cls_tok = self.cls_proj(torch.cat([dense, d_mean, p_mean], dim=-1)) + self.zone_emb.weight[0]

        is_board = (tok_zone == 2) | (tok_zone == 3)
        if self.training and self.board_id_dropout > 0.0:
            drop_mask = torch.rand_like(tok_id, dtype=torch.float32) < self.board_id_dropout
            tok_id = tok_id.masked_fill(is_board & drop_mask, 0)
        c_emb = self.card_emb(tok_id)
        is_hand = (tok_zone == 1).unsqueeze(-1)
        card_vec = torch.where(
            is_hand,
            c_emb + self.hand_attr(tok_hattr),
            torch.where(is_board.unsqueeze(-1), c_emb + self.board_attr(tok_battr), c_emb),
        )
        if self.effect_attr is not None and tok_eattr is not None:
            is_effect = (tok_zone == 4) | (tok_zone == 5)
            card_vec = torch.where(is_effect.unsqueeze(-1), c_emb + self.effect_attr(tok_eattr), card_vec)
        card_toks = self.tok_proj(card_vec) + self.zone_emb(tok_zone)
        x = torch.cat([cls_tok.unsqueeze(1), card_toks[:, 1:, :]], dim=1)

        for blk in self.blocks:
            x = blk(x, tok_mask)

        cls_out = self.ln_out(x[:, 0, :])
        return self.head(cls_out).squeeze(-1)


def export_transformer(model, vocab, dense_mean, dense_std, anchor_slope, anchor_bias, path):
    st = {k: v.detach().cpu().numpy() for k, v in model.state_dict().items()}
    blocks = []
    for i in range(len(model.blocks)):
        px = f"blocks.{i}."
        blocks.append({
            "Ln1Gamma": st[px + "ln1.weight"].astype(float).tolist(),
            "Ln1Beta": st[px + "ln1.bias"].astype(float).tolist(),
            "QkvW": st[px + "qkv.weight"].ravel().astype(float).tolist(),
            "QkvB": st[px + "qkv.bias"].astype(float).tolist(),
            "OutW": st[px + "out.weight"].ravel().astype(float).tolist(),
            "OutB": st[px + "out.bias"].astype(float).tolist(),
            "Ln2Gamma": st[px + "ln2.weight"].astype(float).tolist(),
            "Ln2Beta": st[px + "ln2.bias"].astype(float).tolist(),
            "Ffn1W": st[px + "ffn1.weight"].ravel().astype(float).tolist(),
            "Ffn1B": st[px + "ffn1.bias"].astype(float).tolist(),
            "Ffn2W": st[px + "ffn2.weight"].ravel().astype(float).tolist(),
            "Ffn2B": st[px + "ffn2.bias"].astype(float).tolist(),
        })

    obj = {
        "AnchorSlope": float(anchor_slope),
        "AnchorBias": float(anchor_bias),
        "Blend": 0.6,
        "EmbDim": int(model.emb_dim),
        "DModel": int(model.d_model),
        "NHeads": int(model.n_heads),
        "FfnDim": int(model.ffn_dim),
        "LnEps": 1e-5,
        "Vocab": vocab,
        "CardEmb": st["card_emb.weight"].ravel().astype(float).tolist(),
        "DenseMean": dense_mean.astype(float).tolist(),
        "DenseStd": dense_std.astype(float).tolist(),
        "ClsProjW": st["cls_proj.weight"].ravel().astype(float).tolist(),
        "ClsProjB": st["cls_proj.bias"].astype(float).tolist(),
        "HandAttrW": st["hand_attr.weight"].ravel().astype(float).tolist(),
        "HandAttrB": st["hand_attr.bias"].astype(float).tolist(),
        "BoardAttrW": st["board_attr.weight"].ravel().astype(float).tolist(),
        "BoardAttrB": st["board_attr.bias"].astype(float).tolist(),
        "TokProjW": st["tok_proj.weight"].ravel().astype(float).tolist(),
        "TokProjB": st["tok_proj.bias"].astype(float).tolist(),
        "ZoneEmb": st["zone_emb.weight"].ravel().astype(float).tolist(),
        "Blocks": blocks,
        "LnOutGamma": st["ln_out.weight"].astype(float).tolist(),
        "LnOutBeta": st["ln_out.bias"].astype(float).tolist(),
        "HeadW": st["head.weight"].ravel().astype(float).tolist(),
        "HeadB": float(st["head.bias"][0]),
    }
    if model.effect_attr is not None:
        obj["EffectAttrW"] = st["effect_attr.weight"].ravel().astype(float).tolist()
        obj["EffectAttrB"] = st["effect_attr.bias"].astype(float).tolist()
    Path(path).write_text(json.dumps(obj), encoding="utf-8")


@torch.no_grad()
def eval_tf(model, ds, batch_size=1024):
    model.eval()
    n = ds.y.shape[0]
    preds = []
    for start in range(0, n, batch_size):
        idx = torch.arange(start, min(start + batch_size, n), device=ds.y.device)
        d, tid, tzn, tha, tba, tmk, di, dw, pi, pw, _, _, _, tea = ds.slice(idx)
        preds.append(model(d, tid, tzn, tha, tba, tmk, di, dw, pi, pw, tok_eattr=tea))
    return torch.cat(preds, dim=0).cpu().numpy()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dirs", nargs="+")
    ap.add_argument("--out", required=True)
    ap.add_argument("--weights", default="")
    ap.add_argument("--td-lambda", type=float, default=0.65)
    ap.add_argument("--teacher", required=True)
    ap.add_argument("--use-temporal", action="store_true")
    ap.add_argument("--seeds", type=int, default=3)
    ap.add_argument("--emb-dim", type=int, default=32)
    ap.add_argument("--d-model", type=int, default=64)
    ap.add_argument("--n-heads", type=int, default=4)
    ap.add_argument("--ffn-dim", type=int, default=128)
    ap.add_argument("--layers", type=int, default=2)
    ap.add_argument("--dropout", type=float, default=0.15)
    ap.add_argument("--epochs", type=int, default=30)
    ap.add_argument("--batch", type=int, default=256)
    ap.add_argument("--lr", type=float, default=1e-3)
    ap.add_argument("--wd", type=float, default=2e-2)
    ap.add_argument("--v5-features", action="store_true")
    ap.add_argument("--v6-features", action="store_true")
    ap.add_argument("--board-id-dropout", type=float, default=0.0)
    ap.add_argument("--emb-wd", type=float, default=0.0)
    args = ap.parse_args()
    if not 0.0 <= args.board_id_dropout <= 1.0:
        ap.error("--board-id-dropout must be between 0 and 1")

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    weights = [float(x) for x in args.weights.split(",")] if args.weights else None
    use_v6 = use_effects = args.v6_features
    if use_v6:
        args.use_temporal = True
    dense_dim = 67 + (12 if args.use_temporal else 0)
    if use_v6:
        dense_dim += 12
    elif args.v5_features:
        dense_dim += 4
    print(f"MetaTransformer using device={device}, dirs={args.dirs}, weights={weights}, use_temporal={args.use_temporal} (dense_dim={dense_dim}), layers={args.layers}, d_model={args.d_model}, n_heads={args.n_heads}, dropout={args.dropout}")

    samples, ys, seeds, rec_w, pair_keys, traj_ids = load_turn1plus_samples(args.dirs, weights)
    print(f"Loaded {len(samples)} Turn>=1 samples across {len(set(seeds.tolist()))} seeds.")

    is_train = np.array([(int(s) % 20) < 17 for s in seeds], dtype=bool)
    m_offsets = compute_hierarchical_matchup_offsets(samples, ys, pair_keys, is_train)

    y_train_all = ys
    if args.td_lambda > 0.0:
        p_teacher = predict_teacher_ensemble(args.teacher, samples, m_offsets, device)
        y_train_all = compute_td_lambda_targets(ys, p_teacher, traj_ids, args.td_lambda)
        print(f"TD(lambda={args.td_lambda}) corr with outcome = {np.corrcoef(y_train_all, ys)[0,1]:.4f}")

    tr_idx = np.where(is_train)[0]
    va_idx = np.where(~is_train)[0]
    tr_samples = [samples[i] for i in tr_idx]
    va_samples = [samples[i] for i in va_idx]
    y_tr, y_va = y_train_all[tr_idx], ys[va_idx]
    w_tr, w_va = rec_w[tr_idx], rec_w[va_idx]
    m_tr, m_va = m_offsets[tr_idx], m_offsets[va_idx]

    r_tr = np.array([np.clip(float(s.get("ReplyScore", 0.0)) / 100.0, -6.0, 6.0) for s in tr_samples])
    r_va = np.array([np.clip(float(s.get("ReplyScore", 0.0)) / 100.0, -6.0, 6.0) for s in va_samples])
    slope, bias = fit_1d_anchor(r_tr, ys[tr_idx])
    print(f"Fitted ReplyScore anchor: slope={slope:.4f}, bias={bias:.4f}")

    anc_tr = bias + slope * r_tr
    anc_va = bias + slope * r_va
    # Combine matchup offset + ReplyScore anchor smoothly (matchup centered residual)
    base_logit_tr = m_tr + slope * (r_tr - np.mean(r_tr))
    base_logit_va = m_va + slope * (r_va - np.mean(r_tr))
    p_base_va = 1.0 / (1.0 + np.exp(-np.clip(base_logit_va, -20.0, 20.0)))
    base_ll_va = logloss_np(p_base_va, y_va)
    base_auc_va = auc_np(y_va, base_logit_va)
    print(f"Val [Matchup+ReplyAnchor] baseline LogLoss={base_ll_va:.5f}, AUC={base_auc_va:.5f}")

    vocab = build_vocab(tr_samples, min_freq=3, include_effects=use_effects)
    dense_tr_raw = np.array([extract_dense(s, args.use_temporal, args.v5_features, use_v6) for s in tr_samples], dtype=np.float32)
    dense_mean = dense_tr_raw.mean(axis=0)
    dense_std = np.maximum(dense_tr_raw.std(axis=0), 1e-4)
    if use_v6:
        dense_std[79:91] = np.maximum(dense_std[79:91], 0.5)

    ds_tr = TransformerDatasetGPU(
        tr_samples, y_tr, w_tr, base_logit_tr, vocab, dense_mean, dense_std,
        use_temporal=args.use_temporal, v5_features=args.v5_features, use_effects=use_effects, use_v6=use_v6,
    ).to(device)
    ds_va = TransformerDatasetGPU(
        va_samples, y_va, w_va, base_logit_va, vocab, dense_mean, dense_std,
        use_temporal=args.use_temporal, v5_features=args.v5_features, use_effects=use_effects, use_v6=use_v6,
    ).to(device)

    val_preds = []
    seed_metrics = []
    bce_none = nn.BCEWithLogitsLoss(reduction="none")

    for s_idx in range(args.seeds):
        torch.manual_seed(200 + s_idx * 101)
        np.random.seed(200 + s_idx * 101)

        model = MetaTransformer(
            len(vocab), args.emb_dim, args.d_model, args.n_heads, args.ffn_dim, args.layers, args.dropout,
            dense_dim=dense_dim, h_attr_dim=ds_tr.tok_hattr.shape[-1], b_attr_dim=ds_tr.tok_battr.shape[-1],
            board_id_dropout=args.board_id_dropout, use_effects=use_effects,
        ).to(device)
        opt = make_optimizer(model, args.lr, args.wd, args.emb_wd)
        sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=args.epochs)

        best_ll = float("inf")
        best_state = None
        n_tr = ds_tr.y.shape[0]

        for epoch in range(1, args.epochs + 1):
            model.train()
            perm = torch.randperm(n_tr, device=device)
            for start in range(0, n_tr, args.batch):
                idx = perm[start:start + args.batch]
                d, tid, tzn, tha, tba, tmk, di, dw, pi, pw, anc, yb, wb, tea = ds_tr.slice(idx)
                opt.zero_grad(set_to_none=True)
                res = model(d, tid, tzn, tha, tba, tmk, di, dw, pi, pw, tok_eattr=tea)
                loss = (bce_none(anc + res, yb) * wb).mean()
                loss.backward()
                torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
                opt.step()
            sched.step()

            res_va = eval_tf(model, ds_va)
            p_va = 1.0 / (1.0 + np.exp(-np.clip(base_logit_va + res_va, -20.0, 20.0)))
            va_ll = logloss_np(p_va, y_va)
            if va_ll < best_ll:
                best_ll = va_ll
                best_state = {k: v.detach().cpu().clone() for k, v in model.state_dict().items()}

        model.load_state_dict(best_state)
        model.to(device)
        res_va = eval_tf(model, ds_va)
        p_va = 1.0 / (1.0 + np.exp(-np.clip(base_logit_va + res_va, -20.0, 20.0)))
        va_ll = logloss_np(p_va, y_va)
        va_auc = auc_np(y_va, base_logit_va + res_va)
        print(f"[TF seed {s_idx}] Val LogLoss={va_ll:.5f} (dLL={base_ll_va - va_ll:+.5f}), Val AUC={va_auc:.5f}, std(res)={np.std(res_va):.4f}")
        seed_metrics.append({"seed": s_idx, "val_logloss": va_ll, "val_auc": va_auc, "res_std": float(np.std(res_va))})
        val_preds.append(res_va)
        export_transformer(model, vocab, dense_mean, dense_std, slope, bias, out / f"tf-s{s_idx}.json")

    res_ens = np.mean(val_preds, axis=0)
    p_ens = 1.0 / (1.0 + np.exp(-np.clip(base_logit_va + res_ens, -20.0, 20.0)))
    ens_ll = logloss_np(p_ens, y_va)
    ens_auc = auc_np(y_va, base_logit_va + res_ens)
    print(f"[TF ENSEMBLE {args.seeds} seeds] Val LogLoss={ens_ll:.5f} (dLL vs base={base_ll_va - ens_ll:+.5f}), Val AUC={ens_auc:.5f}, std={np.std(res_ens):.4f}")

    verify_n = min(100, len(va_samples))
    with (out / "verify-samples.jsonl").open("w", encoding="utf-8") as f:
        for s in va_samples[:verify_n]:
            f.write(json.dumps(s) + "\n")
    (out / "verify-s0-refs.json").write_text(json.dumps([float(x) for x in val_preds[0][:verify_n]]), encoding="utf-8")
    (out / "verify-ens-refs.json").write_text(json.dumps([float(x) for x in res_ens[:verify_n]]), encoding="utf-8")

    summary = {
        "train_samples": len(tr_samples),
        "val_samples": len(va_samples),
        "vocab_size": len(vocab),
        "anchor_slope": slope,
        "anchor_bias": bias,
        "base_val_logloss": base_ll_va,
        "base_val_auc": base_auc_va,
        "ens_val_logloss": ens_ll,
        "ens_val_auc": ens_auc,
        "ens_res_std": float(np.std(res_ens)),
        "seeds": seed_metrics,
    }
    (out / "train-summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
