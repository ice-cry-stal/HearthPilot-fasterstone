"""RTX 4090 CUDA: Universal 50-Deck MetaSearchNet Trainer.

Trains a perspective-symmetric, zero-floatMana card-embedding value network across all decks:
  64 dense features + Hand(mean,max) + OwnBoard(sqrtN,max) + EnemyBoard(sqrtN,max)
  + OwnDeck(mean) + OppPlayed(mean) -> LayerNorm -> Linear(224,128) -> ReLU -> Linear(128,64) -> ReLU -> 1

Matchup-centered objective: BCEWithLogits(m_offset(ownDeck, oppDeck) + V_meta(x), y),
strictly computed on train split with hierarchical Empirical Bayes shrinkage.
"""
import argparse
import json
import math
from pathlib import Path

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F


HAND_V5_FIELDS = (
    "ScriptData1Log", "HasScriptData1", "HandStatBoost", "HandKeywordScore",
    "HasAttachedOrStored", "HandStatsTotal",
)
BOARD_V5_FIELDS = ("Lifesteal", "Poisonous", "Reborn", "Windfury", "ElusiveStealth", "DeathVal", "EffectThreat")


def hand_attributes(card, h_attr_dim, include_playable=False):
    attrs = (card["Cost"], card["CostDelta"])
    if include_playable:
        attrs += (card["Playable"],)
    return attrs + tuple(card.get(key, 0.0) for key in HAND_V5_FIELDS[:h_attr_dim - len(attrs)])


def board_attributes(card, v5_features):
    attrs = (card["Atk"], card["Hp"], card["Taunt"], card["Shield"], card["Frozen"], card["Deathrattle"], card["IsLoc"])
    if v5_features:
        attrs += tuple(card.get(key, 0.0) for key in BOARD_V5_FIELDS)
    return attrs


def extract_aura4(sample):
    aura = sample.get("Aura4") or []
    return [float(np.clip(aura[i], -50.0, 50.0)) if i < len(aura) else 0.0 for i in range(4)]


def extract_dense64(sample):
    return [float(np.clip(v, -50.0, 50.0)) for v in sample["Dense64"][:64]]


def extract_global_rules12(sample):
    gr = sample.get("GlobalRules12")
    if gr is not None and len(gr) >= 12:
        return [float(np.clip(gr[i], -50.0, 50.0)) for i in range(12)]
    d64 = extract_dense64(sample)
    return [
        1.0, 1.0,
        float(np.clip(d64[21] / 3.0, 0.0, 2.0)),
        float(np.clip(d64[22] / 3.0, 0.0, 2.0)),
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
    ]


def effect_attributes(atom, kind_count=5):
    k = int(atom.get("Kind", 0))
    return tuple(float(k == kind) for kind in range(kind_count)) + (
        float(np.clip(float(atom.get("Val1", 0.0)), -10.0, 10.0)),
        float(np.clip(float(atom.get("Val2", 0.0)), -10.0, 10.0)),
    )


def extract_net_dense(sample, dense_dim):
    dense = extract_dense64(sample)
    if dense_dim == 76:
        dense += extract_global_rules12(sample)
    elif dense_dim >= 68:
        dense += extract_aura4(sample)
    return dense


def make_optimizer(model, lr, wd, emb_wd):
    params = model.parameters()
    if emb_wd > 0.0:
        embedding = model.card_emb.weight
        params = [
            {"params": [p for p in params if p is not embedding], "weight_decay": wd},
            {"params": [embedding], "weight_decay": emb_wd},
        ]
    return torch.optim.AdamW(params, lr=lr, weight_decay=wd)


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


def load_samples(dirs, weights=None):
    samples, ys, seeds, rec_w, pair_keys, traj_ids, dir_idxs = [], [], [], [], [], [], []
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
                seat = int(s["Seat"])
                y = 1.0 if g["Winner"] == seat else 0.5 if g["Winner"] == 0 else 0.0
                samples.append(s)
                ys.append(y)
                seeds.append(seed)
                rec_w.append(w)
                pair_keys.append((s["OwnDeckLabel"], s["OppDeckLabel"]))
                traj_ids.append((game_uid, seat, int(s["Turn"])))
                dir_idxs.append(idx)
    return (
        samples,
        np.asarray(ys, dtype=np.float32),
        np.asarray(seeds, dtype=np.int64),
        np.asarray(rec_w, dtype=np.float32),
        pair_keys,
        traj_ids,
        np.asarray(dir_idxs, dtype=np.int32),
    )


def build_vocab(samples, min_freq=3, include_effects=False):
    counts = {}
    for s in samples:
        for c in s.get("Hand", []):
            counts[c["Id"]] = counts.get(c["Id"], 0) + 1
        for c in s.get("OwnBoard", []):
            counts[c["Id"]] = counts.get(c["Id"], 0) + 1
        for c in s.get("EnemyBoard", []):
            counts[c["Id"]] = counts.get(c["Id"], 0) + 1
        for c in s.get("OwnDeck", []):
            counts[c["Id"]] = counts.get(c["Id"], 0) + int(c["Count"])
        for c in s.get("OppPlayed", []):
            counts[c["Id"]] = counts.get(c["Id"], 0) + int(c["Count"])
        if include_effects:
            for key in ("OwnEffects", "EnemyEffects"):
                for c in s.get(key) or []:
                    counts[c["Id"]] = counts.get(c["Id"], 0) + 1
    vocab = {"<UNK>": 0}
    for cid in sorted(k for k, v in counts.items() if v >= min_freq):
        vocab[cid] = len(vocab)
    return vocab


def compute_hierarchical_matchup_offsets(samples, ys, pair_keys, is_train):
    tr_idx = np.where(is_train)[0]
    p_global = float(np.mean(ys[tr_idx]))

    # Extract class index (42..52 own, 53..63 opp)
    class_stats = {}
    deck_stats = {}
    pair_stats = {}
    for i in tr_idx:
        s = samples[i]
        d64 = s["Dense64"]
        own_c = int(np.argmax(d64[42:53]))
        opp_c = int(np.argmax(d64[53:64]))
        y = float(ys[i])
        pk = pair_keys[i]

        for tbl, key in ((class_stats, (own_c, opp_c)), (deck_stats, pk[0]), (pair_stats, pk)):
            ws, cnt = tbl.get(key, (0.0, 0))
            tbl[key] = (ws + y, cnt + 1)

    m_offsets = np.zeros(len(samples), dtype=np.float32)
    for i, s in enumerate(samples):
        d64 = s["Dense64"]
        own_c = int(np.argmax(d64[42:53]))
        opp_c = int(np.argmax(d64[53:64]))
        pk = pair_keys[i]

        cw, cn = class_stats.get((own_c, opp_c), (0.0, 0))
        p_cls = (cw + 10.0 * p_global) / (cn + 10.0)

        dw, dn = deck_stats.get(pk[0], (0.0, 0))
        p_deck = (dw + 10.0 * p_global) / (dn + 10.0)
        prior_p = 0.5 * p_cls + 0.5 * p_deck

        pw, pn = pair_stats.get(pk, (0.0, 0))
        p_pair = float(np.clip((pw + 12.0 * prior_p) / (pn + 12.0), 0.03, 0.97))
        m_offsets[i] = math.log(p_pair / (1.0 - p_pair))
    return m_offsets


class MetaTensorDatasetGPU:
    def __init__(self, samples, y, rec_w, m_offset, vocab, dense_mean, dense_std,
                 *, h_attr_dim=2, b_attr_dim=7, use_effects=False):
        self.use_effects = use_effects
        n = len(samples)
        dense_dim = len(dense_mean)
        dense_raw = np.array([extract_net_dense(s, dense_dim) for s in samples], dtype=np.float32)
        dense_norm = (dense_raw - dense_mean) / dense_std

        max_h = max((len(s.get("Hand", [])) for s in samples), default=1)
        max_o = max((len(s.get("OwnBoard", [])) for s in samples), default=1)
        max_e = max((len(s.get("EnemyBoard", [])) for s in samples), default=1)
        max_d = max((len(s.get("OwnDeck", [])) for s in samples), default=1)
        max_p = max((len(s.get("OppPlayed", [])) for s in samples), default=1)
        max_h, max_o, max_e, max_d, max_p = map(lambda x: max(1, x), (max_h, max_o, max_e, max_d, max_p))

        h_id = np.zeros((n, max_h), dtype=np.int64)
        h_attr = np.zeros((n, max_h, h_attr_dim), dtype=np.float32)
        h_mask = np.zeros((n, max_h), dtype=np.float32)

        o_id = np.zeros((n, max_o), dtype=np.int64)
        o_attr = np.zeros((n, max_o, b_attr_dim), dtype=np.float32)
        o_mask = np.zeros((n, max_o), dtype=np.float32)

        e_id = np.zeros((n, max_e), dtype=np.int64)
        e_attr = np.zeros((n, max_e, b_attr_dim), dtype=np.float32)
        e_mask = np.zeros((n, max_e), dtype=np.float32)

        d_id = np.zeros((n, max_d), dtype=np.int64)
        d_wt = np.zeros((n, max_d), dtype=np.float32)

        p_id = np.zeros((n, max_p), dtype=np.int64)
        p_wt = np.zeros((n, max_p), dtype=np.float32)

        for i, s in enumerate(samples):
            for k, c in enumerate(s.get("Hand", [])):
                h_id[i, k] = vocab.get(c["Id"], 0)
                h_attr[i, k] = hand_attributes(c, h_attr_dim)
                h_mask[i, k] = 1.0
            for k, c in enumerate(s.get("OwnBoard", [])):
                o_id[i, k] = vocab.get(c["Id"], 0)
                o_attr[i, k] = board_attributes(c, b_attr_dim == 14)
                o_mask[i, k] = 1.0
            for k, c in enumerate(s.get("EnemyBoard", [])):
                e_id[i, k] = vocab.get(c["Id"], 0)
                e_attr[i, k] = board_attributes(c, b_attr_dim == 14)
                e_mask[i, k] = 1.0
            for k, c in enumerate(s.get("OwnDeck", [])):
                d_id[i, k] = vocab.get(c["Id"], 0)
                d_wt[i, k] = float(c["Count"])
            for k, c in enumerate(s.get("OppPlayed", [])):
                p_id[i, k] = vocab.get(c["Id"], 0)
                p_wt[i, k] = float(c["Count"])

        self.y = torch.from_numpy(y)
        self.rec_w = torch.from_numpy(rec_w)
        self.m_offset = torch.from_numpy(m_offset)
        self.dense = torch.from_numpy(dense_norm)
        self.h_id, self.h_attr, self.h_mask = torch.from_numpy(h_id), torch.from_numpy(h_attr), torch.from_numpy(h_mask)
        self.o_id, self.o_attr, self.o_mask = torch.from_numpy(o_id), torch.from_numpy(o_attr), torch.from_numpy(o_mask)
        self.e_id, self.e_attr, self.e_mask = torch.from_numpy(e_id), torch.from_numpy(e_attr), torch.from_numpy(e_mask)
        self.d_id, self.d_wt = torch.from_numpy(d_id), torch.from_numpy(d_wt)
        self.p_id, self.p_wt = torch.from_numpy(p_id), torch.from_numpy(p_wt)

        if use_effects:
            def pack_effects(key):
                max_effects = max(1, max((len(s.get(key) or []) for s in samples), default=0))
                ids = np.zeros((n, max_effects), dtype=np.int64)
                attrs = np.zeros((n, max_effects, 7), dtype=np.float32)
                mask = np.zeros((n, max_effects), dtype=np.float32)
                for i, s in enumerate(samples):
                    for k, atom in enumerate(s.get(key) or []):
                        if int(atom.get("Kind", 0)) >= 5:
                            continue
                        ids[i, k] = vocab.get(atom["Id"], 0)
                        attrs[i, k] = effect_attributes(atom)
                        mask[i, k] = 1.0
                return torch.from_numpy(ids), torch.from_numpy(attrs), torch.from_numpy(mask)

            self.oef_id, self.oef_attr, self.oef_mask = pack_effects("OwnEffects")
            self.eef_id, self.eef_attr, self.eef_mask = pack_effects("EnemyEffects")

    def to(self, device):
        attrs = (
            "y", "rec_w", "m_offset", "dense",
            "h_id", "h_attr", "h_mask",
            "o_id", "o_attr", "o_mask",
            "e_id", "e_attr", "e_mask",
            "d_id", "d_wt", "p_id", "p_wt",
        )
        if self.use_effects:
            attrs += ("oef_id", "oef_attr", "oef_mask", "eef_id", "eef_attr", "eef_mask")
        for attr in attrs:
            setattr(self, attr, getattr(self, attr).to(device, non_blocking=True))
        return self

    def slice(self, idx):
        inputs = (
            self.dense[idx],
            self.h_id[idx], self.h_attr[idx], self.h_mask[idx],
            self.o_id[idx], self.o_attr[idx], self.o_mask[idx],
            self.e_id[idx], self.e_attr[idx], self.e_mask[idx],
            self.d_id[idx], self.d_wt[idx],
            self.p_id[idx], self.p_wt[idx],
        )
        if self.use_effects:
            inputs += (
                self.oef_id[idx], self.oef_attr[idx], self.oef_mask[idx],
                self.eef_id[idx], self.eef_attr[idx], self.eef_mask[idx],
            )
        return (*inputs, self.m_offset[idx], self.y[idx], self.rec_w[idx])


class MetaSearchNet(nn.Module):
    def __init__(self, vocab_size, emb_dim=20, dense_dim=64, h1=128, h2=64, dropout=0.15,
                 *, h_attr_dim=2, b_attr_dim=7, board_id_dropout=0.0, use_effects=False):
        super().__init__()
        self.emb_dim = emb_dim
        self.dense_dim = dense_dim
        self.board_id_dropout = board_id_dropout
        self.card_emb = nn.Embedding(vocab_size, emb_dim)
        nn.init.normal_(self.card_emb.weight, std=0.05)

        self.hand_attr = nn.Linear(h_attr_dim, emb_dim)
        self.board_attr = nn.Linear(b_attr_dim, emb_dim)
        self.effect_attr = nn.Linear(7, emb_dim) if use_effects else None

        total_in = dense_dim + (10 if use_effects else 8) * emb_dim
        self.ln = nn.LayerNorm(total_in, eps=1e-5)
        self.fc1 = nn.Linear(total_in, h1)
        self.fc2 = nn.Linear(h1, h2)
        self.fc3 = nn.Linear(h2, 1)
        self.drop = nn.Dropout(dropout)

    def _pool_mean_max(self, ids, attrs, mask, layer):
        emb = self.card_emb(ids) + layer(attrs)
        m_exp = mask.unsqueeze(-1)
        cnt = mask.sum(dim=1, keepdim=True)
        has = (cnt > 0).to(emb.dtype)
        mean_pool = (emb * m_exp).sum(dim=1) / cnt.clamp(min=1.0)
        masked_max = emb.masked_fill(m_exp == 0, -1e9).max(dim=1).values * has
        return mean_pool, masked_max

    def _pool_sqrt_max(self, ids, attrs, mask, layer):
        emb = self.card_emb(ids) + layer(attrs)
        m_exp = mask.unsqueeze(-1)
        cnt = mask.sum(dim=1, keepdim=True)
        has = (cnt > 0).to(emb.dtype)
        sqrt_pool = (emb * m_exp).sum(dim=1) / torch.sqrt(cnt.clamp(min=1.0))
        masked_max = emb.masked_fill(m_exp == 0, -1e9).max(dim=1).values * has
        return sqrt_pool, masked_max

    def _pool_weighted_mean(self, ids, weights):
        emb = self.card_emb(ids)
        w_exp = weights.unsqueeze(-1)
        total = weights.sum(dim=1, keepdim=True).clamp(min=1.0)
        return (emb * w_exp).sum(dim=1) / total

    def _pool_effect_mean(self, ids, attrs, mask):
        emb = self.card_emb(ids) + self.effect_attr(attrs)
        count = mask.sum(dim=1, keepdim=True).clamp(min=1.0)
        return (emb * mask.unsqueeze(-1)).sum(dim=1) / count

    def forward(self, dense, h_id, h_attr, h_mask, o_id, o_attr, o_mask, e_id, e_attr, e_mask, d_id, d_wt, p_id, p_wt,
                oef_id=None, oef_attr=None, oef_mask=None, eef_id=None, eef_attr=None, eef_mask=None):
        if self.training and self.board_id_dropout > 0.0:
            o_id = o_id.masked_fill(torch.rand_like(o_id, dtype=torch.float32) < self.board_id_dropout, 0)
            e_id = e_id.masked_fill(torch.rand_like(e_id, dtype=torch.float32) < self.board_id_dropout, 0)
        h_mean, h_max = self._pool_mean_max(h_id, h_attr, h_mask, self.hand_attr)
        o_sqrt, o_max = self._pool_sqrt_max(o_id, o_attr, o_mask, self.board_attr)
        e_sqrt, e_max = self._pool_sqrt_max(e_id, e_attr, e_mask, self.board_attr)
        d_mean = self._pool_weighted_mean(d_id, d_wt)
        p_mean = self._pool_weighted_mean(p_id, p_wt)

        inputs = [dense, h_mean, h_max, o_sqrt, o_max, e_sqrt, e_max, d_mean, p_mean]
        if self.effect_attr is not None:
            inputs.append(self._pool_effect_mean(oef_id, oef_attr, oef_mask))
            inputs.append(self._pool_effect_mean(eef_id, eef_attr, eef_mask))
        x = self.ln(torch.cat(inputs, dim=-1))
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
    if model.effect_attr is not None:
        obj["EffectAttrW"] = st["effect_attr.weight"].ravel().astype(float).tolist()
        obj["EffectAttrB"] = st["effect_attr.bias"].astype(float).tolist()
    Path(path).write_text(json.dumps(obj), encoding="utf-8")


@torch.no_grad()
def eval_dataset(model, ds, batch_size=2048):
    model.eval()
    n = ds.y.shape[0]
    preds = []
    for start in range(0, n, batch_size):
        idx = torch.arange(start, min(start + batch_size, n), device=ds.y.device)
        *inputs, _, _, _ = ds.slice(idx)
        preds.append(model(*inputs))
    return torch.cat(preds, dim=0).cpu().numpy()


@torch.no_grad()
def predict_teacher_ensemble(teacher_spec, samples, m_offsets, device):
    paths = [p.strip() for p in teacher_spec.split("|") if p.strip()]
    logits_sum = np.zeros(len(samples), dtype=np.float64)
    dummy_y = np.zeros(len(samples), dtype=np.float32)
    dummy_w = np.ones(len(samples), dtype=np.float32)
    for p in paths:
        obj = json.loads(Path(p).read_text(encoding="utf-8"))
        vocab = obj["Vocab"]
        d_mean = np.asarray(obj["DenseMean"], dtype=np.float32)
        d_std = np.asarray(obj["DenseStd"], dtype=np.float32)
        dense_dim = len(d_mean)
        emb_dim = int(obj["EmbDim"])
        h_attr_dim = len(obj["HandAttrW"]) // emb_dim
        b_attr_dim = len(obj["BoardAttrW"]) // emb_dim
        use_effects = bool(obj.get("EffectAttrW"))
        if dense_dim not in (64, 68, 76) or len(d_std) != dense_dim:
            raise ValueError(f"Unsupported teacher dense width in {p}: {dense_dim}")
        if h_attr_dim not in (2, 4, 8) or b_attr_dim not in (7, 14):
            raise ValueError(f"Unsupported teacher attribute widths in {p}: {h_attr_dim}, {b_attr_dim}")
        h1_len = len(obj["B1"])
        h2_len = len(obj["B2"])
        net = MetaSearchNet(
            len(vocab), emb_dim, dense_dim, h1_len, h2_len, dropout=0.0,
            h_attr_dim=h_attr_dim, b_attr_dim=b_attr_dim, use_effects=use_effects,
        ).to(device)
        total_in = dense_dim + (10 if use_effects else 8) * emb_dim
        sd = {
            "card_emb.weight": torch.tensor(obj["CardEmb"], dtype=torch.float32).view(len(vocab), emb_dim),
            "hand_attr.weight": torch.tensor(obj["HandAttrW"], dtype=torch.float32).view(emb_dim, h_attr_dim),
            "hand_attr.bias": torch.tensor(obj["HandAttrB"], dtype=torch.float32),
            "board_attr.weight": torch.tensor(obj["BoardAttrW"], dtype=torch.float32).view(emb_dim, b_attr_dim),
            "board_attr.bias": torch.tensor(obj["BoardAttrB"], dtype=torch.float32),
            "ln.weight": torch.tensor(obj["LnGamma"], dtype=torch.float32),
            "ln.bias": torch.tensor(obj["LnBeta"], dtype=torch.float32),
            "fc1.weight": torch.tensor(obj["W1"], dtype=torch.float32).view(h1_len, total_in),
            "fc1.bias": torch.tensor(obj["B1"], dtype=torch.float32),
            "fc2.weight": torch.tensor(obj["W2"], dtype=torch.float32).view(h2_len, h1_len),
            "fc2.bias": torch.tensor(obj["B2"], dtype=torch.float32),
            "fc3.weight": torch.tensor(obj["W3"], dtype=torch.float32).view(1, h2_len),
            "fc3.bias": torch.tensor([obj["B3"]], dtype=torch.float32),
        }
        if use_effects:
            sd["effect_attr.weight"] = torch.tensor(obj["EffectAttrW"], dtype=torch.float32).view(emb_dim, 7)
            sd["effect_attr.bias"] = torch.tensor(obj["EffectAttrB"], dtype=torch.float32)
        net.load_state_dict(sd)
        ds = MetaTensorDatasetGPU(
            samples, dummy_y, dummy_w, m_offsets, vocab, d_mean, d_std,
            h_attr_dim=h_attr_dim, b_attr_dim=b_attr_dim, use_effects=use_effects,
        ).to(device)
        logits_sum += eval_dataset(net, ds)
        del ds, net
    v_teacher = logits_sum / len(paths)
    return 1.0 / (1.0 + np.exp(-np.clip(m_offsets + v_teacher, -15.0, 15.0)))


def compute_td_lambda_targets(ys, p_teacher, traj_ids, lam):
    groups = {}
    for idx, (gid, seat, turn) in enumerate(traj_ids):
        groups.setdefault((gid, seat), []).append((turn, idx))
    targets = np.copy(ys).astype(np.float32)
    for key, seq in groups.items():
        seq.sort(key=lambda x: (x[0], x[1]))
        idxs = [x[1] for x in seq]
        g_val = float(ys[idxs[-1]])
        targets[idxs[-1]] = g_val
        for k in range(len(idxs) - 2, -1, -1):
            next_idx = idxs[k + 1]
            p_next = float(np.clip(p_teacher[next_idx], 0.02, 0.98))
            g_val = (1.0 - lam) * p_next + lam * g_val
            targets[idxs[k]] = g_val
    return targets


def validate_init_features(obj, init_path, dense_dim, h_attr_dim, b_attr_dim, use_effects):
    old_dense_dim = len(obj["DenseMean"])
    old_effects = obj.get("EffectAttrW") or []
    if old_dense_dim == 76 or old_effects or use_effects:
        emb_dim = int(obj["EmbDim"])
        if (
            not use_effects or old_dense_dim != dense_dim
            or len(obj["HandAttrW"]) != emb_dim * h_attr_dim
            or len(obj["BoardAttrW"]) != emb_dim * b_attr_dim
            or len(old_effects) != emb_dim * 7
            or len(obj.get("EffectAttrB") or []) != emb_dim
        ):
            raise ValueError(f"V6 feature shape mismatch in {init_path}")


def apply_init_weights(model, init_path, vocab):
    obj = json.loads(Path(init_path).read_text(encoding="utf-8"))
    emb_dim = int(obj["EmbDim"])
    h1_len = len(obj["B1"])
    h2_len = len(obj["B2"])
    if emb_dim != model.emb_dim or h1_len != model.fc1.out_features or h2_len != model.fc2.out_features:
        raise ValueError(
            f"Init shape mismatch in {init_path}: emb={emb_dim} vs {model.emb_dim}, h1={h1_len} vs {model.fc1.out_features}, h2={h2_len} vs {model.fc2.out_features}"
        )
    use_effects = model.effect_attr is not None
    validate_init_features(
        obj, init_path, model.dense_dim, model.hand_attr.in_features, model.board_attr.in_features, use_effects,
    )
    old_vocab = obj["Vocab"]
    old_emb = np.asarray(obj["CardEmb"], dtype=np.float32).reshape(len(old_vocab), emb_dim)
    with torch.no_grad():
        for cid, new_id in vocab.items():
            old_id = old_vocab.get(cid)
            if old_id is not None:
                model.card_emb.weight.data[new_id].copy_(torch.from_numpy(old_emb[old_id]))
        # Keep the shared columns when moving between hand and board projection widths.
        for layer, key in ((model.hand_attr, "HandAttrW"), (model.board_attr, "BoardAttrW")):
            old = torch.tensor(obj[key], dtype=torch.float32).reshape(emb_dim, -1)
            shared_cols = min(old.shape[1], layer.in_features)
            layer.weight.zero_()
            layer.weight[:, :shared_cols].copy_(old[:, :shared_cols])
        old_dense_dim = len(obj["DenseMean"])
        new_dense_dim = model.dense_dim
        shared_dense = min(old_dense_dim, new_dense_dim)
        pooled_width = (10 if use_effects else 8) * emb_dim
        old_total_in = old_dense_dim + pooled_width
        new_total_in = new_dense_dim + pooled_width

        def remap_input(old, fill):
            new = old.new_full((*old.shape[:-1], new_total_in), fill)
            new[..., :shared_dense] = old[..., :shared_dense]
            new[..., new_dense_dim:] = old[..., old_dense_dim:]
            return new

        sd = {
            "hand_attr.bias": torch.tensor(obj["HandAttrB"], dtype=torch.float32),
            "board_attr.bias": torch.tensor(obj["BoardAttrB"], dtype=torch.float32),
            "ln.weight": remap_input(torch.tensor(obj["LnGamma"], dtype=torch.float32), 1.0),
            "ln.bias": remap_input(torch.tensor(obj["LnBeta"], dtype=torch.float32), 0.0),
            "fc1.weight": remap_input(torch.tensor(obj["W1"], dtype=torch.float32).view(h1_len, old_total_in), 0.0),
            "fc1.bias": torch.tensor(obj["B1"], dtype=torch.float32),
            "fc2.weight": torch.tensor(obj["W2"], dtype=torch.float32).view(h2_len, h1_len),
            "fc2.bias": torch.tensor(obj["B2"], dtype=torch.float32),
            "fc3.weight": torch.tensor(obj["W3"], dtype=torch.float32).view(1, h2_len),
            "fc3.bias": torch.tensor([obj["B3"]], dtype=torch.float32),
        }
        if use_effects:
            sd["effect_attr.weight"] = torch.tensor(obj["EffectAttrW"], dtype=torch.float32).view(emb_dim, 7)
            sd["effect_attr.bias"] = torch.tensor(obj["EffectAttrB"], dtype=torch.float32)
        dev = model.card_emb.weight.device
        for k, t in sd.items():
            param = dict(model.named_parameters())[k]
            param.data.copy_(t.to(dev))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dirs", nargs="+")
    ap.add_argument("--out", required=True)
    ap.add_argument("--weights", default="")
    ap.add_argument("--td-lambda", type=float, default=0.0)
    ap.add_argument("--teacher", default="")
    ap.add_argument("--init-from", default="")
    ap.add_argument("--val-first-only", action="store_true")
    ap.add_argument("--norm-std", type=float, default=0.0)
    ap.add_argument("--turn0-weight", type=float, default=1.0)
    ap.add_argument("--seeds", type=int, default=3)
    ap.add_argument("--emb-dim", type=int, default=20)
    ap.add_argument("--h1", type=int, default=128)
    ap.add_argument("--h2", type=int, default=64)
    ap.add_argument("--epochs", type=int, default=35)
    ap.add_argument("--batch", type=int, default=512)
    ap.add_argument("--lr", type=float, default=1.5e-3)
    ap.add_argument("--dropout", type=float, default=0.15)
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
    init_paths = [p.strip() for p in args.init_from.split("|") if p.strip()] if args.init_from else []
    print(f"Using device={device}, dirs={args.dirs}, weights={weights}, td_lambda={args.td_lambda}, norm_std={args.norm_std}, init_from={len(init_paths)}, val_first_only={args.val_first_only}")

    samples, ys, seeds, rec_w, pair_keys, traj_ids, dir_idxs = load_samples(args.dirs, weights)
    print(f"Loaded {len(samples)} bilateral samples across {len(set(seeds.tolist()))} unique seeds.")

    is_train = np.array([(int(s) % 20) < 17 for s in seeds], dtype=bool)
    is_val = (~is_train) & (dir_idxs == 0) if args.val_first_only else (~is_train)
    m_offsets = compute_hierarchical_matchup_offsets(samples, ys, pair_keys, is_train)

    y_train_all = ys
    if args.td_lambda > 0.0:
        if not args.teacher:
            raise ValueError("--teacher is required when --td-lambda > 0")
        p_teacher = predict_teacher_ensemble(args.teacher, samples, m_offsets, device)
        y_train_all = compute_td_lambda_targets(ys, p_teacher, traj_ids, args.td_lambda)
        print(f"Computed TD(lambda={args.td_lambda}) targets using teacher; corr(y_td, y_outcome)={np.corrcoef(y_train_all, ys)[0,1]:.4f}")

    tr_idx = np.where(is_train)[0]
    va_idx = np.where(is_val)[0]

    tr_samples = [samples[i] for i in tr_idx]
    va_samples = [samples[i] for i in va_idx]
    y_tr, y_va = y_train_all[tr_idx], ys[va_idx]
    is_t0_tr = np.array([int(s["Turn"]) == 0 for s in tr_samples], dtype=bool)
    is_t0_va = np.array([int(s["Turn"]) == 0 for s in va_samples], dtype=bool)
    w_tr = rec_w[tr_idx] * np.where(is_t0_tr, args.turn0_weight, 1.0).astype(np.float32)
    w_va = rec_w[va_idx]
    m_tr, m_va = m_offsets[tr_idx], m_offsets[va_idx]

    p_base_va = 1.0 / (1.0 + np.exp(-m_va))
    base_ll_va = logloss_np(p_base_va, y_va)
    base_auc_va = auc_np(y_va, m_va)
    print(f"Train={len(tr_samples)}, Val={len(va_samples)} | Val m_offset-only LogLoss={base_ll_va:.5f}, AUC={base_auc_va:.5f}")

    use_effects = args.v6_features
    dense_dim = 76 if use_effects else 68 if args.v5_features else 64
    h_attr_dim = 8 if args.v5_features or use_effects else 2
    b_attr_dim = 14 if args.v5_features or use_effects else 7
    vocab = build_vocab(tr_samples, min_freq=3, include_effects=use_effects)
    print(f"Vocab size={len(vocab)}")

    if init_paths:
        init_obj0 = json.loads(Path(init_paths[0]).read_text(encoding="utf-8"))
        old_dense_dim = len(init_obj0["DenseMean"])
        if old_dense_dim not in (64, 68, 76) or len(init_obj0["DenseStd"]) != old_dense_dim:
            raise ValueError(f"Unexpected DenseMean/Std length in {init_paths[0]}")
        validate_init_features(init_obj0, init_paths[0], dense_dim, h_attr_dim, b_attr_dim, use_effects)
        dense_mean = np.asarray(init_obj0["DenseMean"][:dense_dim], dtype=np.float32)
        dense_std = np.asarray(init_obj0["DenseStd"][:dense_dim], dtype=np.float32)
        if old_dense_dim < dense_dim:
            aura_tr_raw = np.array([extract_aura4(s) for s in tr_samples], dtype=np.float32)
            dense_mean = np.concatenate((dense_mean, aura_tr_raw.mean(axis=0)))
            dense_std = np.concatenate((dense_std, np.maximum(aura_tr_raw.std(axis=0), 1e-4)))
    else:
        dense_tr_raw = np.array([extract_net_dense(s, dense_dim) for s in tr_samples], dtype=np.float32)
        dense_mean = dense_tr_raw.mean(axis=0)
        dense_std = np.maximum(dense_tr_raw.std(axis=0), 1e-4)
        if dense_dim == 76:
            dense_std[64:76] = np.maximum(dense_std[64:76], 0.5)

    ds_tr = MetaTensorDatasetGPU(
        tr_samples, y_tr, w_tr, m_tr, vocab, dense_mean, dense_std,
        h_attr_dim=h_attr_dim, b_attr_dim=b_attr_dim, use_effects=use_effects,
    ).to(device)
    ds_va = MetaTensorDatasetGPU(
        va_samples, y_va, w_va, m_va, vocab, dense_mean, dense_std,
        h_attr_dim=h_attr_dim, b_attr_dim=b_attr_dim, use_effects=use_effects,
    ).to(device)

    val_preds_seeds = []
    seed_metrics = []
    bce_none = nn.BCEWithLogitsLoss(reduction="none")

    for s_idx in range(args.seeds):
        torch.manual_seed(100 + s_idx * 101)
        np.random.seed(100 + s_idx * 101)

        model = MetaSearchNet(
            len(vocab), args.emb_dim, dense_dim, args.h1, args.h2, args.dropout,
            h_attr_dim=h_attr_dim, b_attr_dim=b_attr_dim,
            board_id_dropout=args.board_id_dropout, use_effects=use_effects,
        ).to(device)
        if init_paths:
            apply_init_weights(model, init_paths[s_idx % len(init_paths)], vocab)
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
                *inputs, m_off, yb, wb = ds_tr.slice(idx)
                opt.zero_grad(set_to_none=True)
                v = model(*inputs)
                loss = (bce_none(m_off + v, yb) * wb).mean()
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
        if args.norm_std > 0.0:
            cur_std = float(np.std(v_va))
            if cur_std > 1e-6:
                scale = float(args.norm_std / cur_std)
                model.fc3.weight.data.mul_(scale)
                model.fc3.bias.data.mul_(scale)
                v_va = eval_dataset(model, ds_va)
        p_va = 1.0 / (1.0 + np.exp(-np.clip(m_va + v_va, -20.0, 20.0)))
        va_ll = logloss_np(p_va, y_va)
        va_auc = auc_np(y_va, m_va + v_va)
        raw_auc = auc_np(y_va, v_va)
        print(f"[seed {s_idx}] Val LogLoss={va_ll:.5f} (dLL={base_ll_va - va_ll:+.5f}), Val AUC={va_auc:.5f}, Raw V_meta AUC={raw_auc:.5f}, std={np.std(v_va):.4f}")
        seed_metrics.append({"seed": s_idx, "val_logloss": va_ll, "val_auc": va_auc, "raw_auc": raw_auc, "v_std": float(np.std(v_va))})
        val_preds_seeds.append(v_va)
        export_model(model, vocab, dense_mean, dense_std, out / f"meta-s{s_idx}.json")

    v_ens = np.mean(val_preds_seeds, axis=0)
    p_ens = 1.0 / (1.0 + np.exp(-np.clip(m_va + v_ens, -20.0, 20.0)))
    ens_ll = logloss_np(p_ens, y_va)
    ens_auc = auc_np(y_va, m_va + v_ens)
    ens_raw_auc = auc_np(y_va, v_ens)
    print(f"[ENSEMBLE {args.seeds} seeds] Val LogLoss={ens_ll:.5f} (dLL vs base={base_ll_va - ens_ll:+.5f}), Val AUC={ens_auc:.5f}, Raw V_meta AUC={ens_raw_auc:.5f}, std={np.std(v_ens):.4f}")
    if np.any(is_t0_va):
        t0_base_ll = logloss_np(p_base_va[is_t0_va], y_va[is_t0_va])
        t0_ens_ll = logloss_np(p_ens[is_t0_va], y_va[is_t0_va])
        t0_auc = auc_np(y_va[is_t0_va], m_va[is_t0_va] + v_ens[is_t0_va])
        t0_raw_auc = auc_np(y_va[is_t0_va], v_ens[is_t0_va])
        print(f"  [Turn=0 Mulligan Val n={int(np.sum(is_t0_va))}] LogLoss={t0_ens_ll:.5f} (base={t0_base_ll:.5f}, dLL={t0_base_ll - t0_ens_ll:+.5f}), AUC={t0_auc:.5f}, Raw AUC={t0_raw_auc:.5f}")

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
