"""Fit SoloStone's LearnedValue residual on GoldenPilot self-play positions.

logit P(win) = a * H + sum_i b_i * f_i, H = DeckPlanEvaluator score at the planner's end-of-turn leaf, f = the 33
LearnedValue features (f_0 = 1). DeckPlanEvaluator then adds blend * (sum_i b_i f_i) / a to every position it scores.

  python gv_fit.py runs/gv-data --out runs/gv-model
"""
import argparse
import json
from pathlib import Path

import numpy as np
from sklearn.linear_model import LogisticRegression


def load(dirs):
    x, y, seeds = [], [], []
    for d in dirs:
        for line in (Path(d) / "games.jsonl").open(encoding="utf-8"):
            g = json.loads(line)
            if g["Winner"] < 0:
                continue
            win = 1.0 if g["Winner"] == g["Seat"] else 0.5 if g["Winner"] == 0 else 0.0
            for s in g["States"]:
                if s["Rank"] == -5:
                    x.append([s["Static"]] + s["F"]); y.append(win); seeds.append(g["Seed"])
    return np.asarray(x), np.asarray(y), np.asarray(seeds)


def logloss(p, y):
    p = np.clip(p, 1e-6, 1 - 1e-6)
    return float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p)))


def fit(x, y, columns, c):
    # Draws as two half-weight rows; standardise for the solver, then map back to raw units.
    xs, ys, ws = x[:, columns], y, np.ones(len(y))
    draw = ys == .5
    if draw.any():
        xs = np.concatenate([xs, xs[draw]]); ws = np.concatenate([np.where(draw, .5, 1.), np.full(draw.sum(), .5)])
        ys = np.concatenate([np.where(draw, 0., ys), np.ones(draw.sum())])
    mu, sd = xs.mean(axis=0), xs.std(axis=0)
    sd[sd == 0] = 1
    model = LogisticRegression(C=c, max_iter=5000).fit((xs - mu) / sd, ys, sample_weight=ws)
    raw = model.coef_[0] / sd
    intercept = model.intercept_[0] - float(np.sum(model.coef_[0] * mu / sd))
    return raw, intercept


def predict(x, columns, raw, intercept):
    return 1 / (1 + np.exp(-(x[:, columns] @ raw + intercept)))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("data", nargs="+")
    parser.add_argument("--out", required=True)
    parser.add_argument("--c", type=float, default=1.0)
    parser.add_argument("--blend", type=float, default=1.0)
    args = parser.parse_args()
    x, y, seeds = load(args.data)
    rng = np.random.default_rng(11)
    unique = np.unique(seeds)
    valid = np.isin(seeds, rng.choice(unique, size=len(unique) // 8, replace=False))
    h_only = [0]
    full = [0] + list(range(2, x.shape[1]))  # column 1 is f_0 = 1 (the intercept carries it)
    report = {"positions": int(len(y)), "games_seeds": int(len(unique)), "valid_positions": int(valid.sum()),
              "constant_logloss": logloss(np.full(valid.sum(), y[~valid].mean()), y[valid])}
    for name, cols in (("h_only", h_only), ("h_plus_features", full)):
        raw, b0 = fit(x[~valid], y[~valid], cols, args.c)
        report[f"{name}_logloss"] = logloss(predict(x[valid], cols, raw, b0), y[valid])
    raw, b0 = fit(x, y, full, args.c)  # refit on everything
    a = float(raw[0])
    if not a > 0:
        raise SystemExit(f"H coefficient must be positive, got {a}")
    b = [b0] + [float(v) for v in raw[1:]]  # b_0 multiplies f_0 = 1
    names = json.loads(Path("feature-names-0.json").read_text(encoding="utf-8"))[:33]
    correction = (x[:, 1:] @ np.asarray(b)) / a
    report.update({"a": a, "correction_evaluator_units": {"p5": float(np.percentile(correction, 5)),
                   "p50": float(np.median(correction)), "p95": float(np.percentile(correction, 95))},
                   "h_spread_p5_p95": [float(np.percentile(x[:, 0], 5)), float(np.percentile(x[:, 0], 95))],
                   "largest_terms": sorted(((names[i], round(b[i] / a, 3)) for i in range(1, 33)), key=lambda t: -abs(t[1]))[:10]})
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "value.json").write_text(json.dumps({"A": a, "B": b, "Blend": args.blend}), encoding="utf-8")
    (out / "fit.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
