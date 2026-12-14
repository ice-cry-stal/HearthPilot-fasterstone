"""Value-lab driver: parallel self-play, afterstate-value training, paired evaluation.

  python lab.py play  --first 100000 --seeds 4000 --policy rules --eps 0.25 --out runs/data-r0
  python lab.py train runs/data-r0 [more dirs] --out runs/model-v1
  python lab.py compare runs/eval-rules runs/eval-v1
"""
import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
DOTNET = os.environ.get("DOTNET_EXE") or "dotnet"
DLL = HERE / "bin" / "Release" / "net10.0" / "Experiment.dll"


def read_valid(path):
    games = []
    if path.exists():
        for line in path.open(encoding="utf-8"):
            try:
                games.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return games


def run_shard(args, index, first, count, out, results):
    """Run one seed range; if the engine kills the process, skip the seed it died on and continue."""
    import threading  # noqa: F401  (documented: runs in a worker thread)
    games, crashes, part, start = [], [], 0, first
    end = first + count
    while start < end:
        path = out / f"shard-{index:02d}.part{part}.jsonl"
        cmd = [DOTNET, str(Path(args.dll).resolve()), "lab-play", str(start), str(end - start), args.policy,
               args.opp, str(args.eps), str(path)]
        if args.margin is not None:
            cmd.append(f"margin={args.margin}")
        if args.worlds is not None:
            cmd.append(f"worlds={args.worlds}")
        if args.primary:
            cmd.append(f"primary={args.primary}")
        # A trace file per shard part: concurrent shards must not share one path.
        cmd += [f"trace={out / f'trace-{index:02d}.part{part}.jsonl'}" if o.startswith("trace=") else o for o in args.opt]
        with open(out / f"shard-{index:02d}.part{part}.log", "w", encoding="utf-8") as log:
            code = subprocess.call(cmd, cwd=HERE, stdout=log, stderr=subprocess.STDOUT)
        rows = read_valid(path)
        if code == 0:
            games += rows
            break
        seats = {}
        for g in rows:
            seats.setdefault(g["Seed"], []).append(g)
        complete = [s for s in sorted(seats) if len(seats[s]) == 2]
        games += [g for s in complete for g in seats[s]]
        crashed = (complete[-1] + 1) if complete else start
        crashes.append(crashed)
        start, part = crashed + 1, part + 1
    results[index] = (games, crashes)


def play(args):
    import threading
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    shards = min(args.procs, args.seeds)
    per = -(-args.seeds // shards)
    start = time.time()
    results, threads = {}, []
    for i in range(shards):
        first = args.first + i * per
        count = min(per, args.first + args.seeds - first)
        if count <= 0:
            break
        t = threading.Thread(target=run_shard, args=(args, i, first, count, out, results))
        t.start()
        threads.append(t)
    for t in threads:
        t.join()
    games = [g for rows, _ in results.values() for g in rows]
    crashes = sorted(s for _, cs in results.values() for s in cs)
    codes = crashes
    with (out / "games.jsonl").open("w", encoding="utf-8") as merged:
        for game in sorted(games, key=lambda g: (g["Seed"], g["Seat"])):
            merged.write(json.dumps(game) + "\n")
    meta = {"first": args.first, "seeds": args.seeds, "policy": args.policy, "opp": args.opp, "eps": args.eps,
            "margin": args.margin, "worlds": args.worlds, "primary": args.primary, "dll": str(args.dll), "opt": args.opt,
            "games": len(games),
            "errors": sum(g["Winner"] < 0 for g in games), "crashed_seeds": codes, "seconds": time.time() - start}
    (out / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    print(json.dumps(meta))
    summarize([out])


def load_games(dirs):
    games = []
    for d in dirs:
        games += [json.loads(line) for line in (Path(d) / "games.jsonl").open(encoding="utf-8")]
    return [g for g in games if g["Winner"] >= 0]


def win(g):
    return 1.0 if g["Winner"] == g["Seat"] else 0.5 if g["Winner"] == 0 else 0.0


def summarize(dirs):
    games = load_games(dirs)
    by = {}
    for g in games:
        by.setdefault(g["Opponent"], []).append(win(g))
    total = sum(map(win, games)) / max(1, len(games))
    print(f"games={len(games)} winrate={total:.4f}")
    for opp, ws in sorted(by.items()):
        print(f"  {opp}: {sum(ws) / len(ws):.4f} over {len(ws)}")


def compare(args):
    import numpy as np
    base = {(g["Seed"], g["Seat"]): win(g) for g in load_games([args.base])}
    cand = {(g["Seed"], g["Seat"]): win(g) for g in load_games([args.cand])}
    keys = sorted(set(base) & set(cand))
    seeds = sorted({k[0] for k in keys})
    diff = np.array([np.mean([cand[k] - base[k] for k in keys if k[0] == s]) for s in seeds])
    rng = np.random.default_rng(383)
    boot = rng.choice(diff, size=(10000, len(diff))).mean(axis=1)
    lo, hi = np.percentile(boot, [2.5, 97.5])
    b = np.mean([base[k] for k in keys]); c = np.mean([cand[k] for k in keys])
    print(f"paired games={len(keys)} seeds={len(seeds)} base={b:.4f} cand={c:.4f} "
          f"diff={diff.mean():+.4f} 95%CI=[{lo:+.4f}, {hi:+.4f}]  changed={sum(base[k] != cand[k] for k in keys)}")
    opps = {}
    for g in load_games([args.base]):
        opps[(g["Seed"], g["Seat"])] = g["Opponent"]
    for opp in sorted(set(opps.values())):
        ks = [k for k in keys if opps[k] == opp]
        print(f"  {opp}: base={np.mean([base[k] for k in ks]):.4f} cand={np.mean([cand[k] for k in ks]):.4f} n={len(ks)}")


def dataset(dirs, min_rank=0):
    import numpy as np
    xs, ys, groups, ranks = [], [], [], []
    for g in load_games(dirs):
        y = win(g)
        for s in g["States"]:
            if s["Rank"] < min_rank:
                continue
            xs.append(s["F"]); ys.append(y); groups.append(g["Seed"]); ranks.append(s["Rank"])
    # Older runs logged fewer inputs; newer features are appended class flags, so zero is their true value there.
    width = max(map(len, xs))
    xs = [row + [0.0] * (width - len(row)) for row in xs]
    return np.asarray(xs), np.asarray(ys), np.asarray(groups), np.asarray(ranks)


def export(booster, inputs):
    trees = []
    for entry in booster.dump_model()["tree_info"]:
        nodes = []

        def visit(node):
            index = len(nodes)
            nodes.append(None)
            if "leaf_value" in node:
                nodes[index] = {"Feature": -1, "Threshold": 0, "Left": -1, "Right": -1, "Value": node["leaf_value"]}
            else:
                if node["decision_type"] != "<=" or node["missing_type"] == "Zero":
                    raise ValueError("Unsupported LightGBM split.")
                left, right = visit(node["left_child"]), visit(node["right_child"])
                nodes[index] = {"Feature": node["split_feature"], "Threshold": node["threshold"],
                                "Left": left, "Right": right, "Value": 0}
            return index

        visit(entry["tree_structure"])
        trees.append(nodes)
    return {"Inputs": inputs,
            "Model": {"Initial": 0, "LearningRate": 1, "Trees": trees, "DoubleInput": True, "SigmoidOutput": True}}


def train(args):
    import lightgbm as lgb
    import numpy as np
    x, y, groups, ranks = dataset(args.data)
    # Draws count as half a win: duplicate with both labels at half weight.
    w = np.ones(len(y))
    draw = y == 0.5
    if draw.any():
        x = np.concatenate([x, x[draw]]); groups = np.concatenate([groups, groups[draw]])
        w = np.concatenate([np.where(draw, .5, 1.), np.full(draw.sum(), .5)])
        y = np.concatenate([np.where(draw, 0., y), np.ones(draw.sum())])
    seeds = np.unique(groups)
    rng = np.random.default_rng(7)
    valid_seeds = set(rng.choice(seeds, size=max(1, len(seeds) // 8), replace=False).tolist())
    valid = np.isin(groups, list(valid_seeds))
    params = {"objective": "binary", "metric": "binary_logloss", "learning_rate": args.lr, "num_leaves": args.leaves,
              "min_data_in_leaf": args.min_leaf, "lambda_l2": 5.0, "feature_fraction": 0.8, "bagging_fraction": 0.8,
              "bagging_freq": 1, "max_bin": 255, "num_threads": 16, "seed": 42, "verbosity": -1}
    dtrain = lgb.Dataset(x[~valid], label=y[~valid], weight=w[~valid])
    dvalid = lgb.Dataset(x[valid], label=y[valid], weight=w[valid], reference=dtrain)
    booster = lgb.train(params, dtrain, num_boost_round=3000, valid_sets=[dvalid],
                        callbacks=[lgb.early_stopping(100, verbose=False)])
    best = booster.best_iteration
    p = booster.predict(x[valid], num_iteration=best)
    base = np.average(y[~valid], weights=w[~valid])
    ll = lambda q: -np.average(y[valid] * np.log(q) + (1 - y[valid]) * np.log(1 - q), weights=w[valid])
    # Refit on everything with the chosen number of rounds.
    final = lgb.train(params, lgb.Dataset(x, label=y, weight=w), num_boost_round=best)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    final.save_model(str(out / "lightgbm.txt"))
    (out / "lightgbm-engine.json").write_text(json.dumps(export(final, x.shape[1])), encoding="utf-8")
    names = None
    names_path = HERE / f"feature-names-{args.primary}.json"
    if names_path.exists():
        names = json.loads(names_path.read_text(encoding="utf-8"))
    gain = final.feature_importance("gain")
    top = sorted(range(len(gain)), key=lambda i: -gain[i])[:20]
    report = {"rows": int(len(y)), "seeds": int(len(seeds)), "best_iteration": best,
              "valid_logloss": float(ll(p)), "constant_logloss": float(ll(np.full(len(p), base))),
              "valid_brier": float(np.average((p - y[valid]) ** 2, weights=w[valid])),
              "top_features": [(names[i] if names else i, round(float(gain[i]), 1)) for i in top]}
    (out / "training.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("play")
    p.add_argument("--first", type=int, required=True)
    p.add_argument("--seeds", type=int, required=True)
    p.add_argument("--policy", default="rules")
    p.add_argument("--opp", default="rules")
    p.add_argument("--eps", type=float, default=0.0)
    p.add_argument("--margin", type=float)
    p.add_argument("--worlds", type=int)
    p.add_argument("--primary", type=int, default=0)
    p.add_argument("--opt", action="append", default=[], help="extra key=value passed to lab-play")
    p.add_argument("--dll", default=str(DLL))
    p.add_argument("--procs", type=int, default=28)
    p.add_argument("--out", required=True)
    t = sub.add_parser("train")
    t.add_argument("data", nargs="+")
    t.add_argument("--out", required=True)
    t.add_argument("--lr", type=float, default=0.03)
    t.add_argument("--leaves", type=int, default=31)
    t.add_argument("--min-leaf", type=int, default=200)
    t.add_argument("--primary", type=int, default=0)
    c = sub.add_parser("compare")
    c.add_argument("base")
    c.add_argument("cand")
    s = sub.add_parser("summary")
    s.add_argument("dirs", nargs="+")
    args = parser.parse_args()
    {"play": play, "train": train, "compare": compare, "summary": lambda a: summarize(a.dirs)}[args.cmd](args)


if __name__ == "__main__":
    main()
