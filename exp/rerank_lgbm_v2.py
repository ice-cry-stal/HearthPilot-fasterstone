"""Option 1 v2: Card-Aware + Atom-Summary Residual LightGBM Ensemble on GoldenPilot.

Improvements over v1:
- Adds 30 deterministic atom summary features (board attack/HP/keywords, hand disc/playable,
  Turn, SafeCount, ReplyScore margin above BestReplyScore).
- Adds frequency-filtered Bag-of-Cards vocabularies built strictly on the training split
  (zero validation leakage): OppPlayed counts, EnemyBoard counts, and OwnExtra tokens/discovers.
- Supports multi-seed bagging (--bag-seeds K), extra-trees diversity (--extra-trees none|all|half),
  and dataset recency weighting (--recency-weights), exporting all K trees into a single JSON
  with LearningRate = 1.0 / K for bit-exact C# inference (MaxAbsError == 0).
"""
import argparse
import json
from collections import Counter
from pathlib import Path

import lightgbm as lgb
import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score


def sigmoid(z):
    return 1.0 / (1.0 + np.exp(-np.clip(z, -30.0, 30.0)))


def logloss(p, y, w=None):
    p = np.clip(p, 1e-6, 1.0 - 1e-6)
    loss = -(y * np.log(p) + (1.0 - y) * np.log(1.0 - p))
    return float(np.average(loss, weights=w))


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


ATOM_SUMMARY_NAMES = [
    "replyMargin", "turnNorm", "safeCountNorm",
    "ownCount", "ownSumAtk", "ownSumHp", "ownMaxAtk", "ownMaxHp", "ownTaunt", "ownShield", "ownDr", "ownLoc",
    "oppCount", "oppSumAtk", "oppSumHp", "oppMaxAtk", "oppMaxHp", "oppTaunt", "oppShield", "oppDr", "oppLoc",
    "diffAtk", "diffHp", "diffCount",
    "handCount", "handPlayable", "handSumCost", "handAvgCost", "handSumDisc", "handMaxDisc",
]


def load_raw(dirs, recency_weights=None):
    raw_samples, rs, ys, seeds, rec_w = [], [], [], [], []
    schema = None
    for idx, d in enumerate(dirs):
        dp = Path(d)
        if schema is None and (dp / "schema.json").exists():
            schema = json.loads((dp / "schema.json").read_text(encoding="utf-8"))
        rw = recency_weights[idx] if recency_weights and idx < len(recency_weights) else 1.0
        for line in (dp / "games.jsonl").open(encoding="utf-8"):
            g = json.loads(line)
            if g["Winner"] < 0:
                continue
            y = 1.0 if g["Winner"] == g["Seat"] else 0.5 if g["Winner"] == 0 else 0.0
            for s in g.get("Samples", []):
                raw_samples.append(s)
                rs.append(float(np.clip(s["ReplyScore"] / 100.0, -6.0, 6.0)))
                ys.append(y)
                seeds.append(g["Seed"])
                rec_w.append(rw)
    return raw_samples, np.asarray(rs, dtype=np.float64), np.asarray(ys, dtype=np.float64), np.asarray(seeds), np.asarray(rec_w, dtype=np.float64), schema


def build_v2_vocabs(train_samples, primary_ids, top_opp=80, top_ebd=60, top_own=40):
    c_opp, c_ebd, c_own = Counter(), Counter(), Counter()
    for s in train_samples:
        for a in s.get("OppPlayed", []):
            if a.get("Id"):
                c_opp[a["Id"]] += int(a["Count"])
        for m in s.get("EnemyBoard", []):
            if m.get("Id"):
                c_ebd[m["Id"]] += 1
        for m in s.get("OwnBoard", []):
            cid = m.get("Id")
            if cid and cid not in primary_ids:
                c_own[cid] += 1
        for c in s.get("Hand", []):
            cid = c.get("Id")
            if cid and cid not in primary_ids:
                c_own[cid] += 1
    opp_v = sorted([k for k, v in c_opp.most_common(top_opp) if v >= 20])
    ebd_v = sorted([k for k, v in c_ebd.most_common(top_ebd) if v >= 20])
    own_v = sorted([k for k, v in c_own.most_common(top_own) if v >= 15])
    return opp_v, ebd_v, own_v


def build_matrix(samples, opp_v, ebd_v, own_v):
    opp_idx = {k: i for i, k in enumerate(opp_v)}
    ebd_idx = {k: i for i, k in enumerate(ebd_v)}
    own_idx = {k: i for i, k in enumerate(own_v)}
    n_opp, n_ebd, n_own = len(opp_v), len(ebd_v), len(own_v)

    base_dim = 1 + len(samples[0]["Dense"]) + len(samples[0]["OwnDeckFlat"])
    total_dim = base_dim + 30 + n_opp + n_ebd + n_own
    x = np.zeros((len(samples), total_dim), dtype=np.float64)

    for i, s in enumerate(samples):
        r = float(np.clip(s["ReplyScore"] / 100.0, -6.0, 6.0))
        base = [r] + s["Dense"] + s["OwnDeckFlat"]
        x[i, :base_dim] = base
        x[i, base_dim:base_dim + 30] = extract_atom_summary(s)
        pos = base_dim + 30
        for a in s.get("OppPlayed", []):
            k = opp_idx.get(a.get("Id"))
            if k is not None:
                x[i, pos + k] += a["Count"]
        pos += n_opp
        for m in s.get("EnemyBoard", []):
            k = ebd_idx.get(m.get("Id"))
            if k is not None:
                x[i, pos + k] += 1.0
        pos += n_ebd
        for m in s.get("OwnBoard", []):
            k = own_idx.get(m.get("Id"))
            if k is not None:
                x[i, pos + k] += max(1.0, float(m["Atk"]))
        for c in s.get("Hand", []):
            k = own_idx.get(c.get("Id"))
            if k is not None:
                x[i, pos + k] += 1.0
    return x


def expand_draws(x, r, y, seeds, rec_w):
    w = rec_w.copy()
    draw = y == 0.5
    if draw.any():
        x = np.concatenate([x, x[draw]])
        r = np.concatenate([r, r[draw]])
        seeds = np.concatenate([seeds, seeds[draw]])
        w = np.concatenate([np.where(draw, 0.5 * rec_w, rec_w), 0.5 * rec_w[draw]])
        y = np.concatenate([np.where(draw, 0.0, y), np.ones(draw.sum())])
    return x, r, y, seeds, w


def fit_anchor(r, y, w):
    lr = LogisticRegression(C=100.0, max_iter=1000).fit(r.reshape(-1, 1), y, sample_weight=w)
    return float(lr.coef_[0, 0]), float(lr.intercept_[0])


def get_ctx_cols(schema):
    if not schema or "DenseNames" not in schema:
        return []
    cols = []
    for i, name in enumerate(schema["DenseNames"]):
        if name in ("turn", "first") or name.startswith("oppClass:") or name.startswith("post:"):
            cols.append(1 + i)
    return cols


def fit_ctx_anchor(r, x_ctx, y, w):
    feats = np.column_stack([r, x_ctx]) if x_ctx.shape[1] > 0 else r.reshape(-1, 1)
    lr = LogisticRegression(C=1.0, max_iter=1000).fit(feats, y, sample_weight=w)
    slope = float(lr.coef_[0, 0])
    ctx_w = lr.coef_[0, 1:] if x_ctx.shape[1] > 0 else np.zeros(0, dtype=np.float64)
    bias = float(lr.intercept_[0])
    return slope, bias, ctx_w


def export_trees(booster):
    trees = []
    for entry in booster.dump_model()["tree_info"]:
        nodes = []

        def visit(node):
            idx = len(nodes)
            nodes.append(None)
            if "leaf_value" in node:
                nodes[idx] = {"Feature": -1, "Threshold": 0.0, "Left": -1, "Right": -1, "Value": float(node["leaf_value"])}
            else:
                if node["decision_type"] != "<=" or node["missing_type"] == "Zero":
                    raise ValueError("Unsupported LightGBM split.")
                left = visit(node["left_child"])
                right = visit(node["right_child"])
                nodes[idx] = {"Feature": int(node["split_feature"]), "Threshold": float(node["threshold"]),
                              "Left": left, "Right": right, "Value": 0.0}
            return idx

        visit(entry["tree_structure"])
        trees.append(nodes)
    return trees


def main():
    p = argparse.ArgumentParser()
    p.add_argument("data", nargs="+")
    p.add_argument("--out", required=True)
    p.add_argument("--lr", type=float, default=0.025)
    p.add_argument("--leaves", type=int, default=23)
    p.add_argument("--min-leaf", type=int, default=100)
    p.add_argument("--l2", type=float, default=15.0)
    p.add_argument("--colsample", type=float, default=0.7)
    p.add_argument("--subsample", type=float, default=0.8)
    p.add_argument("--bag-seeds", type=int, default=5)
    p.add_argument("--extra-trees", choices=["none", "all", "half"], default="none")
    p.add_argument("--recency-weights", default="")
    p.add_argument("--val-frac", type=float, default=0.15)
    p.add_argument("--max-depth", type=int, default=-1)
    p.add_argument("--drop-meta", action="store_true")
    p.add_argument("--matchup-baseline", action="store_true")
    args = p.parse_args()

    rw_list = [float(x) for x in args.recency_weights.split(",") if x.strip()] if args.recency_weights else None
    raw_samples, r_raw, y_raw, seeds_raw, rec_raw, schema = load_raw(args.data, rw_list)
    primary_ids = set()
    if schema and "OwnDeckNames" in schema:
        primary_ids = {x[5:] for x in schema["OwnDeckNames"] if x.startswith("hand:")}

    # Exact deterministic seed split shared across ALL experiments!
    unique_seeds = np.sort(np.unique(seeds_raw))
    rng = np.random.default_rng(2026)
    n_val = max(1, int(round(len(unique_seeds) * args.val_frac)))
    val_seeds = set(rng.choice(unique_seeds, size=n_val, replace=False).tolist())
    val_mask_raw = np.isin(seeds_raw, list(val_seeds))
    tr_samples_raw = [s for s, m in zip(raw_samples, ~val_mask_raw) if m]

    # Strict train-only vocab during CV/validation
    opp_v_tr, ebd_v_tr, own_v_tr = build_v2_vocabs(tr_samples_raw, primary_ids)
    x_tr_mat = build_matrix(raw_samples, opp_v_tr, ebd_v_tr, own_v_tr)
    base_dim = 1 + len(raw_samples[0]["Dense"]) + len(raw_samples[0]["OwnDeckFlat"])
    if args.drop_meta:
        # Zero out trajectory/branch-count meta features (replyMargin, safeCountNorm) while preserving ExpectedInputs for C# parity
        x_tr_mat[:, [base_dim, base_dim + 2]] = 0.0
    x, r, y, seeds, w = expand_draws(x_tr_mat, r_raw, y_raw, seeds_raw, rec_raw)
    val = np.isin(seeds, list(val_seeds))
    tr = ~val

    ctx_cols = get_ctx_cols(schema) if args.matchup_baseline else []
    slope_1d, bias_1d = fit_anchor(r[tr], y[tr], w[tr])
    if ctx_cols:
        slope, bias, ctx_w = fit_ctx_anchor(r[tr], x[tr][:, ctx_cols], y[tr], w[tr])
        init_tr = bias + slope * r[tr] + x[tr][:, ctx_cols] @ ctx_w
        init_val = bias + slope * r[val] + x[val][:, ctx_cols] @ ctx_w
    else:
        slope, bias = slope_1d, bias_1d
        init_tr = bias + slope * r[tr]
        init_val = bias + slope * r[val]

    const_p = np.average(y[tr], weights=w[tr])
    const_ll = logloss(np.full(val.sum(), const_p), y[val], w[val])
    anchor_p = sigmoid(bias_1d + slope_1d * r[val])
    anchor_ll = logloss(anchor_p, y[val], w[val])
    anchor_brier = float(np.average((anchor_p - y[val]) ** 2, weights=w[val]))
    anchor_auc = float(roc_auc_score(y[val], anchor_p, sample_weight=w[val])) if len(np.unique(y[val])) > 1 else 0.5
    ctx_anchor_ll = logloss(sigmoid(init_val), y[val], w[val])

    val_res_sum = np.zeros(val.sum(), dtype=np.float64)
    best_iters = []
    et_flags = []
    for k in range(args.bag_seeds):
        use_et = (args.extra_trees == "all") or (args.extra_trees == "half" and k % 2 == 1)
        et_flags.append(use_et)
        params = {
            "objective": "binary", "metric": "binary_logloss",
            "learning_rate": args.lr, "num_leaves": args.leaves,
            "max_depth": args.max_depth,
            "min_data_in_leaf": max(10, min(args.min_leaf, int(tr.sum() // 10))),
            "lambda_l2": args.l2,
            "feature_fraction": args.colsample, "bagging_fraction": args.subsample, "bagging_freq": 1,
            "extra_trees": use_et,
            "max_bin": 255, "num_threads": 8,
            "seed": 42 + k * 97, "feature_fraction_seed": 100 + k * 53, "bagging_seed": 200 + k * 71,
            "verbosity": -1, "boost_from_average": False,
        }
        dtr = lgb.Dataset(x[tr], label=y[tr], weight=w[tr], init_score=init_tr)
        dval = lgb.Dataset(x[val], label=y[val], weight=w[val], init_score=init_val, reference=dtr)
        booster = lgb.train(params, dtr, num_boost_round=1800, valid_sets=[dval],
                            callbacks=[lgb.early_stopping(80, verbose=False)])
        bi = max(1, booster.best_iteration)
        best_iters.append(bi)
        val_res_sum += booster.predict(x[val], num_iteration=bi, raw_score=True)

    res_val = val_res_sum / args.bag_seeds
    val_p = sigmoid(init_val + res_val)
    val_ll = logloss(val_p, y[val], w[val])
    val_brier = float(np.average((val_p - y[val]) ** 2, weights=w[val]))
    val_auc = float(roc_auc_score(y[val], val_p, sample_weight=w[val])) if len(np.unique(y[val])) > 1 else 0.5

    # Refit K bagged boosters on 100% of data with full vocab
    opp_v, ebd_v, own_v = build_v2_vocabs(raw_samples, primary_ids)
    x_full_mat = build_matrix(raw_samples, opp_v, ebd_v, own_v)
    if args.drop_meta:
        x_full_mat[:, [base_dim, base_dim + 2]] = 0.0
    x_all, r_all, y_all, _, w_all = expand_draws(x_full_mat, r_raw, y_raw, seeds_raw, rec_raw)
    if ctx_cols:
        full_slope, full_bias, full_ctx_w = fit_ctx_anchor(r_all, x_all[:, ctx_cols], y_all, w_all)
        init_full = full_bias + full_slope * r_all + x_all[:, ctx_cols] @ full_ctx_w
    else:
        full_slope, full_bias = fit_anchor(r_all, y_all, w_all)
        init_full = full_bias + full_slope * r_all

    all_trees = []
    ref_res_sum = np.zeros(min(64, len(raw_samples)), dtype=np.float64)
    for k in range(args.bag_seeds):
        use_et = et_flags[k]
        params = {
            "objective": "binary", "metric": "binary_logloss",
            "learning_rate": args.lr, "num_leaves": args.leaves,
            "max_depth": args.max_depth,
            "min_data_in_leaf": max(10, min(args.min_leaf, int(len(y_all) // 10))),
            "lambda_l2": args.l2,
            "feature_fraction": args.colsample, "bagging_fraction": args.subsample, "bagging_freq": 1,
            "extra_trees": use_et,
            "max_bin": 255, "num_threads": 8,
            "seed": 42 + k * 97, "feature_fraction_seed": 100 + k * 53, "bagging_seed": 200 + k * 71,
            "verbosity": -1, "boost_from_average": False,
        }
        final_b = lgb.train(params, lgb.Dataset(x_all, label=y_all, weight=w_all, init_score=init_full),
                            num_boost_round=best_iters[k])
        all_trees.extend(export_trees(final_b))
        ref_res_sum += final_b.predict(x_full_mat[:len(ref_res_sum)], raw_score=True)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    export_obj = {
        "AnchorSlope": full_slope,
        "AnchorBias": full_bias,
        "Blend": 1.0,
        "UseReplyFeature": True,
        "FeatureVersion": 2,
        "OppPlayedVocab": opp_v,
        "EnemyBoardVocab": ebd_v,
        "OwnExtraVocab": own_v,
        "ExpectedInputs": int(x_all.shape[1]),
        "Initial": 0.0,
        "LearningRate": 1.0 / args.bag_seeds,
        "Trees": all_trees,
    }
    (out / "lgbm-rerank.json").write_text(json.dumps(export_obj), encoding="utf-8")

    # 64 exact reference predictions for C# verification
    ref_n = len(ref_res_sum)
    ref_logits = (full_bias + full_slope * r_raw[:ref_n] + ref_res_sum / args.bag_seeds).tolist()
    with (out / "verify-samples.jsonl").open("w", encoding="utf-8") as f:
        for s in raw_samples[:ref_n]:
            f.write(json.dumps(s, ensure_ascii=False) + "\n")
    (out / "verify-refs.json").write_text(json.dumps(ref_logits), encoding="utf-8")

    # Save val predictions for downstream ensemble blending on identical val split
    np.savez(out / "val-preds.npz", init_val=init_val, res_val=res_val, y_val=y[val], w_val=w[val])

    base_names = ["replyScore"] + (schema["DenseNames"] + schema["OwnDeckNames"] if schema else [f"f{i}" for i in range(x_full_mat.shape[1] - 1 - 30 - len(opp_v) - len(ebd_v) - len(own_v))])
    names = base_names + ATOM_SUMMARY_NAMES + [f"oppPlayed:{k}" for k in opp_v] + [f"oppBoard:{k}" for k in ebd_v] + [f"ownExtra:{k}" for k in own_v]
    gain = final_b.feature_importance("gain")
    top_feats = [(names[i] if i < len(names) else f"f{i}", round(float(gain[i]), 2)) for i in np.argsort(-gain)[:25] if gain[i] > 0]

    report = {
        "model": f"option1_v2_lgbm_bag{args.bag_seeds}_et_{args.extra_trees}",
        "rows": int(len(y_raw)), "seeds": int(len(unique_seeds)), "val_rows": int(val.sum()),
        "n_features": int(x_all.shape[1]),
        "vocabs": {"opp_played": len(opp_v), "enemy_board": len(ebd_v), "own_extra": len(own_v)},
        "bag_seeds": args.bag_seeds, "extra_trees": args.extra_trees,
        "best_iterations": best_iters, "total_trees": len(all_trees),
        "val_constant_logloss": round(const_ll, 5),
        "val_anchor_logloss": round(anchor_ll, 5),
        "val_ctx_anchor_logloss": round(ctx_anchor_ll, 5),
        "val_model_logloss": round(val_ll, 5),
        "val_logloss_gain_over_anchor": round(anchor_ll - val_ll, 5),
        "val_logloss_gain_over_ctx_anchor": round(ctx_anchor_ll - val_ll, 5),
        "drop_meta": args.drop_meta, "matchup_baseline": args.matchup_baseline, "max_depth": args.max_depth,
        "val_anchor_brier": round(anchor_brier, 5),
        "val_model_brier": round(val_brier, 5),
        "val_anchor_auc": round(anchor_auc, 5),
        "val_model_auc": round(val_auc, 5),
        "anchor_slope": round(full_slope, 5), "anchor_bias": round(full_bias, 5),
        "residual_std": round(float(np.std(res_val)), 4),
        "top_features": top_feats,
    }
    (out / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
