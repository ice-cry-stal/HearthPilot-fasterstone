"""Option 1: Card-aware Residual LightGBM finalist reranker on GoldenPilot.

Fits a 1D logistic anchor on ReplyScore / 100, then trains LightGBM as a residual
using init_score = anchor_logit so trees focus purely on card-specific & matchup
interactions that GoldenPilot's heuristic misses.
"""
import argparse
import json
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


def load_data(dirs):
    xs, rs, ys, seeds, raw_samples = [], [], [], [], []
    schema = None
    for d in dirs:
        dp = Path(d)
        if schema is None and (dp / "schema.json").exists():
            schema = json.loads((dp / "schema.json").read_text(encoding="utf-8"))
        for line in (dp / "games.jsonl").open(encoding="utf-8"):
            g = json.loads(line)
            if g["Winner"] < 0:
                continue
            y = 1.0 if g["Winner"] == g["Seat"] else 0.5 if g["Winner"] == 0 else 0.0
            for s in g.get("Samples", []):
                r = s["ReplyScore"] / 100.0
                xs.append([r] + s["Dense"] + s["OwnDeckFlat"])
                rs.append(r)
                ys.append(y)
                seeds.append(g["Seed"])
                raw_samples.append(s)
    return np.asarray(xs, dtype=np.float64), np.asarray(rs, dtype=np.float64), np.asarray(ys, dtype=np.float64), np.asarray(seeds), raw_samples, schema


def expand_draws(x, r, y, seeds):
    w = np.ones(len(y), dtype=np.float64)
    draw = y == 0.5
    if draw.any():
        x = np.concatenate([x, x[draw]])
        r = np.concatenate([r, r[draw]])
        seeds = np.concatenate([seeds, seeds[draw]])
        w = np.concatenate([np.where(draw, 0.5, 1.0), np.full(draw.sum(), 0.5)])
        y = np.concatenate([np.where(draw, 0.0, y), np.ones(draw.sum())])
    return x, r, y, seeds, w


def fit_anchor(r, y, w):
    lr = LogisticRegression(C=100.0, max_iter=1000).fit(r.reshape(-1, 1), y, sample_weight=w)
    return float(lr.coef_[0, 0]), float(lr.intercept_[0])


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
    p.add_argument("--lr", type=float, default=0.03)
    p.add_argument("--leaves", type=int, default=15)
    p.add_argument("--min-leaf", type=int, default=80)
    p.add_argument("--l2", type=float, default=10.0)
    p.add_argument("--val-frac", type=float, default=0.15)
    args = p.parse_args()

    x_raw, r_raw, y_raw, seeds_raw, raw_samples, schema = load_data(args.data)
    x, r, y, seeds, w = expand_draws(x_raw, r_raw, y_raw, seeds_raw)

    # Deterministic seed split (shared identically with rerank_nn.py!)
    unique_seeds = np.sort(np.unique(seeds))
    rng = np.random.default_rng(2026)
    n_val = max(1, int(round(len(unique_seeds) * args.val_frac)))
    val_seeds = set(rng.choice(unique_seeds, size=n_val, replace=False).tolist())
    val = np.isin(seeds, list(val_seeds))
    tr = ~val

    slope, bias = fit_anchor(r[tr], y[tr], w[tr])
    init_tr = bias + slope * r[tr]
    init_val = bias + slope * r[val]

    const_p = np.average(y[tr], weights=w[tr])
    const_ll = logloss(np.full(val.sum(), const_p), y[val], w[val])
    anchor_p = sigmoid(init_val)
    anchor_ll = logloss(anchor_p, y[val], w[val])
    anchor_brier = float(np.average((anchor_p - y[val]) ** 2, weights=w[val]))
    anchor_auc = float(roc_auc_score(y[val], anchor_p, sample_weight=w[val])) if len(np.unique(y[val])) > 1 else 0.5

    params = {
        "objective": "binary", "metric": "binary_logloss",
        "learning_rate": args.lr, "num_leaves": args.leaves,
        "min_data_in_leaf": max(10, min(args.min_leaf, int(tr.sum() // 10))),
        "lambda_l2": args.l2, "feature_fraction": 0.75, "bagging_fraction": 0.8, "bagging_freq": 1,
        "max_bin": 255, "num_threads": 16, "seed": 42, "verbosity": -1, "boost_from_average": False
    }
    dtr = lgb.Dataset(x[tr], label=y[tr], weight=w[tr], init_score=init_tr)
    dval = lgb.Dataset(x[val], label=y[val], weight=w[val], init_score=init_val, reference=dtr)
    booster = lgb.train(params, dtr, num_boost_round=1500, valid_sets=[dval],
                        callbacks=[lgb.early_stopping(80, verbose=False)])
    best_iter = max(1, booster.best_iteration)
    res_val = booster.predict(x[val], num_iteration=best_iter, raw_score=True)
    val_p = sigmoid(init_val + res_val)
    val_ll = logloss(val_p, y[val], w[val])
    val_brier = float(np.average((val_p - y[val]) ** 2, weights=w[val]))
    val_auc = float(roc_auc_score(y[val], val_p, sample_weight=w[val])) if len(np.unique(y[val])) > 1 else 0.5

    # Refit on all data with chosen best_iter
    full_slope, full_bias = fit_anchor(r, y, w)
    init_full = full_bias + full_slope * r
    final = lgb.train(params, lgb.Dataset(x, label=y, weight=w, init_score=init_full), num_boost_round=best_iter)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    export_obj = {
        "AnchorSlope": full_slope,
        "AnchorBias": full_bias,
        "Blend": 1.0,
        "UseReplyFeature": True,
        "ExpectedInputs": int(x.shape[1]),
        "Initial": 0.0,
        "LearningRate": 1.0,
        "Trees": export_trees(final)
    }
    (out / "lgbm-rerank.json").write_text(json.dumps(export_obj), encoding="utf-8")

    # Save 64 reference samples & predictions for exact C# parity verification
    ref_n = min(64, len(raw_samples))
    ref_logits = (full_bias + full_slope * r_raw[:ref_n] + final.predict(x_raw[:ref_n], raw_score=True)).tolist()
    with (out / "verify-samples.jsonl").open("w", encoding="utf-8") as f:
        for s in raw_samples[:ref_n]:
            f.write(json.dumps(s, ensure_ascii=False) + "\n")
    (out / "verify-refs.json").write_text(json.dumps(ref_logits), encoding="utf-8")

    names = ["replyScore"] + (schema["DenseNames"] + schema["OwnDeckNames"] if schema else [f"f{i}" for i in range(x.shape[1] - 1)])
    gain = final.feature_importance("gain")
    top_feats = [(names[i], round(float(gain[i]), 2)) for i in np.argsort(-gain)[:20] if gain[i] > 0]

    report = {
        "model": "option1_residual_lgbm",
        "rows": int(len(y_raw)), "seeds": int(len(unique_seeds)), "val_rows": int(val.sum()),
        "best_iteration": int(best_iter),
        "val_constant_logloss": round(const_ll, 5),
        "val_anchor_logloss": round(anchor_ll, 5),
        "val_model_logloss": round(val_ll, 5),
        "val_logloss_gain_over_anchor": round(anchor_ll - val_ll, 5),
        "val_anchor_brier": round(anchor_brier, 5),
        "val_model_brier": round(val_brier, 5),
        "val_anchor_auc": round(anchor_auc, 5),
        "val_model_auc": round(val_auc, 5),
        "anchor_slope": round(full_slope, 5), "anchor_bias": round(full_bias, 5),
        "residual_std": round(float(np.std(res_val)), 4),
        "top_features": top_feats
    }
    (out / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
