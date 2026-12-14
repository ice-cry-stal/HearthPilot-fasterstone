"""Turn-end replay statistics per opponent deck: what each pilot left on the table when it ended its turn.

  python diag_stats.py runs/diag-legacy runs/diag-golden > runs/diag-stats.md
"""
import collections
import json
import os
import sys
from pathlib import Path

CARDS = {}
hs = Path(os.environ["TEMP"]) / "hsjson-zhCN.json"
if hs.exists():
    CARDS = {c["id"]: (c.get("name", c["id"]), c.get("type", ""), c.get("cost")) for c in json.load(hs.open(encoding="utf-8"))}


def name(card_id):
    n = CARDS.get(card_id)
    return f"{n[0]}({n[2]})" if n else card_id


def load(run):
    games = []
    for path in sorted(Path(run).glob("trace-*.jsonl")):
        for line in path.open(encoding="utf-8"):
            try:
                games.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return [g for g in games if g["Winner"] >= 0]


def stats(games, us):
    by = collections.defaultdict(lambda: collections.defaultdict(list))
    held = collections.defaultdict(collections.Counter)
    for g in games:
        d = by[g["Opponent"]]
        d["win"].append(1.0 if g["Winner"] == g["Seat"] else 0.0)
        d["len"].append(max((t["T"] for t in g["Turns"]), default=0))
        for t in g["Turns"]:
            if t["Us"] != us or t["Base"] < 2:
                continue
            d["left"].append(t["Left"])
            d["playable"].append(len(t["Playable"]))
            d["wasted"].append(1.0 if t["Playable"] and t["Left"] >= 2 else 0.0)
            d["attacks"].append(1.0 if t["Attacks"] > 0 else 0.0)
            d["hp"].append(1.0 if t["HeroPower"] else 0.0)
            d["played"].append(len(t["Played"]))
            for c in t["Playable"]:
                held[g["Opponent"]][c] += 1
    return by, held


def mean(xs):
    return sum(xs) / len(xs) if xs else float("nan")


def main():
    runs = sys.argv[1:]
    data = {run: load(run) for run in runs}
    print("## Opponent pilots at END_TURN (turns with >= 2 mana)\n")
    print("Columns: warrior win rate | mean game length (turns) | unspent mana | playable cards still held | "
          "turns ending with >= 2 mana unspent and a playable card | turns ending with an attack still available | "
          "turns ending with hero power unused | cards played per turn\n")
    tables = {run: stats(games, us=False) for run, games in data.items()}
    opps = sorted({o for by, _ in tables.values() for o in by}, key=lambda o: mean(tables[runs[0]][0][o]["win"]))
    header = "| deck | " + " | ".join(f"{Path(r).name}: win / len / left / held / wasted% / atk% / hp% / plays" for r in runs) + " |"
    print(header)
    print("|" + "---|" * (1 + len(runs)))
    for o in opps:
        cells = []
        for r in runs:
            d = tables[r][0][o]
            cells.append(f"{mean(d['win'])*100:.0f}% / {mean(d['len']):.1f} / {mean(d['left']):.2f} / {mean(d['playable']):.2f} / "
                         f"{mean(d['wasted'])*100:.0f}% / {mean(d['attacks'])*100:.0f}% / {mean(d['hp'])*100:.0f}% / {mean(d['played']):.2f}")
        print(f"| {o} | " + " | ".join(cells) + " |")
    print("\n## Cards most often still playable at END_TURN (opponent side)\n")
    for r in runs:
        print(f"### {Path(r).name}\n")
        for o in opps:
            top = tables[r][1][o].most_common(5)
            turns = len(tables[r][0][o]["left"])
            print(f"- {o}: " + ", ".join(f"{name(c)} {n / max(1, turns) * 100:.0f}%" for c, n in top))
        print()
    print("## Warrior (rule pilot) at END_TURN, pooled over opponents\n")
    for r in runs:
        by, _ = stats(data[r], us=True)
        pooled = collections.defaultdict(list)
        for d in by.values():
            for k, v in d.items():
                pooled[k] += v
        print(f"- {Path(r).name}: left {mean(pooled['left']):.2f}, held {mean(pooled['playable']):.2f}, "
              f"wasted {mean(pooled['wasted'])*100:.0f}%, attack left {mean(pooled['attacks'])*100:.0f}%, "
              f"hero power unused {mean(pooled['hp'])*100:.0f}%, plays {mean(pooled['played']):.2f}")


if __name__ == "__main__":
    main()
