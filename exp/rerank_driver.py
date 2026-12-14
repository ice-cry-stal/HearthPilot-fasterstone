"""Parallel driver & paired comparator for clean GoldenPilot reranking experiments.

  python rerank_driver.py play --dll bin/snap-rerank/Experiment.dll --policy golden --eps 0.2 --log 1 --first 1400000 --seeds 1500 --out runs/rr-data
  python rerank_driver.py compare runs/rr-eval-base runs/rr-eval-lgbm
"""
import argparse
import json
import os
import subprocess
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
DOTNET = os.environ.get("DOTNET_EXE") or "dotnet"


def read_valid(path):
    rows = []
    if path.exists():
        for line in path.open(encoding="utf-8"):
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return rows


def run_shard(args, index, first, count, out, results):
    games, crashes, part, start = [], [], 0, first
    end = first + count
    while start < end:
        path = out / f"shard-{index:02d}.part{part}.jsonl"
        cmd = [
            DOTNET, str(Path(args.dll).resolve()), "rerank-play",
            str(start), str(end - start), args.policy, str(args.eps), str(path),
            f"log={args.log}", f"floor={args.floor}", f"primary={args.primary}",
            f"decks={args.decks}",
        ]
        if args.blend is not None:
            cmd.append(f"blend={args.blend}")
        if args.search:
            cmd.extend([
                f"search={args.search}",
                f"hmix={args.hmix}",
                f"nscale={args.nscale}",
                f"sreply={args.sreply}",
            ])
        if index == 0 and part == 0:
            cmd.append(f"schema={out / 'schema.json'}")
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


def win(g):
    return 1.0 if g["Winner"] == g["Seat"] else 0.5 if g["Winner"] == 0 else 0.0


def play(args):
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    shards = min(args.procs, args.seeds)
    per = -(-args.seeds // shards)
    t0 = time.time()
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
    games = sorted((g for rows, _ in results.values() for g in rows), key=lambda g: (g["Seed"], g["Seat"]))
    crashes = sorted(s for _, cs in results.values() for s in cs)
    with (out / "games.jsonl").open("w", encoding="utf-8") as merged:
        for g in games:
            merged.write(json.dumps(g, ensure_ascii=False) + "\n")
    valid = [g for g in games if g["Winner"] >= 0]
    total_samples = sum(len(g.get("Samples", [])) for g in valid)
    total_reranked = sum(g.get("Reranked", 0) for g in valid)
    total_changed = sum(g.get("ChangedTop1", 0) for g in valid)
    wr = sum(map(win, valid)) / max(1, len(valid))
    meta = {
        "first": args.first, "seeds": args.seeds, "policy": args.policy, "blend": args.blend,
        "eps": args.eps, "log": args.log, "floor": args.floor, "primary": args.primary,
        "dll": str(args.dll), "games": len(games), "valid": len(valid),
        "errors": sum(g["Winner"] < 0 for g in games), "crashed_seeds": crashes,
        "winrate": round(wr, 5), "samples": total_samples,
        "reranked": total_reranked, "changed_top1": total_changed,
        "seconds": round(time.time() - t0, 2)
    }
    (out / "meta.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(meta, ensure_ascii=False))


def load_games(path):
    return [g for g in (json.loads(l) for l in (Path(path) / "games.jsonl").open(encoding="utf-8")) if g["Winner"] >= 0]


def compare(args):
    import numpy as np
    base_rows = load_games(args.base)
    cand_rows = load_games(args.cand)
    base = {(g["Seed"], g["Seat"]): win(g) for g in base_rows}
    cand = {(g["Seed"], g["Seat"]): win(g) for g in cand_rows}
    opps = {(g["Seed"], g["Seat"]): g["Opponent"] for g in base_rows}
    keys = sorted(set(base) & set(cand))
    seeds = sorted({k[0] for k in keys})
    diff = np.array([np.mean([cand[k] - base[k] for k in keys if k[0] == s]) for s in seeds])
    rng = np.random.default_rng(383)
    boot = rng.choice(diff, size=(10000, len(diff))).mean(axis=1)
    lo, hi = np.percentile(boot, [2.5, 97.5])
    b = np.mean([base[k] for k in keys])
    c = np.mean([cand[k] for k in keys])
    print(f"paired games={len(keys)} seeds={len(seeds)} base={b:.4f} cand={c:.4f} "
          f"diff={diff.mean():+.4f} 95%CI=[{lo:+.4f}, {hi:+.4f}]  changed={sum(base[k] != cand[k] for k in keys)}")
    for opp in sorted(set(opps.values())):
        ks = [k for k in keys if opps[k] == opp]
        if ks:
            b_o = np.mean([base[k] for k in ks])
            c_o = np.mean([cand[k] for k in ks])
            print(f"  {opp:12s}: base={b_o:.4f} cand={c_o:.4f} ({c_o - b_o:+.4f}) n={len(ks)}")


def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("play")
    sp.add_argument("--dll", required=True)
    sp.add_argument("--first", type=int, required=True)
    sp.add_argument("--seeds", type=int, required=True)
    sp.add_argument("--policy", default="golden")
    sp.add_argument("--blend", type=float)
    sp.add_argument("--eps", type=float, default=0.0)
    sp.add_argument("--log", type=int, default=0)
    sp.add_argument("--floor", type=float, default=0.02)
    sp.add_argument("--primary", type=int, default=0)
    sp.add_argument("--decks", default="standard-decks.json")
    sp.add_argument("--search", default="")
    sp.add_argument("--hmix", type=float, default=1.0)
    sp.add_argument("--nscale", type=float, default=35.0)
    sp.add_argument("--sreply", type=int, default=1)
    sp.add_argument("--procs", type=int, default=28)
    sp.add_argument("--out", required=True)
    sc = sub.add_parser("compare")
    sc.add_argument("base")
    sc.add_argument("cand")
    args = p.parse_args()
    {"play": play, "compare": compare}[args.cmd](args)


if __name__ == "__main__":
    main()
