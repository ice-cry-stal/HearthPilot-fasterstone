"""Route 1 Closed-Loop Orchestrator: LLM Strategy Discovery + Simulator Verification.

Supports:
  1) `summarize`: Computes WR, valid/errors, paired delta & 95% CI vs baseline, and generic behavioral telemetry from `games.jsonl`.
  2) `eval`: Runs `meta_driver.py bench1` for a target deck with `--llm_plan`, then runs `summarize`.
  3) `propose`: Optional OpenAI-compatible local LLM call (`--llm-url`, `--llm-model`) to propose an updated LlmDeckPlan JSON from card-text dossier + telemetry.
"""
import argparse
import json
import math
import subprocess
import sys
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
COIN_IDS = {"GAME_005", "JAIL_504t", "JAIL_504t2", "JAIL_504t3", "CATA_200t"}
UPGRADED_COIN_IDS = {"JAIL_504t", "JAIL_504t2", "JAIL_504t3"}


def load_bench1_games(run_dir):
    rows = []
    p = Path(run_dir) / "games.jsonl"
    if not p.exists():
        return rows
    for line in p.open(encoding="utf-8"):
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def paired_ci(cand_rows, base_rows):
    def to_map(rows):
        m = {}
        for g in rows:
            w = int(g["Winner"])
            s = int(g["Seat"])
            if w < 0:
                continue
            m[(g.get("Primary", ""), int(g["Seed"]), s)] = 1.0 if w == s else (0.5 if w == 0 else 0.0)
        return m

    cm, bm = to_map(cand_rows), to_map(base_rows)
    common = sorted(set(cm) & set(bm))
    if not common:
        return None
    by_seed = {}
    for k in common:
        by_seed.setdefault((k[0], k[1]), []).append(cm[k] - bm[k])
    diffs = [sum(vs) / len(vs) for vs in by_seed.values()]
    n = len(diffs)
    mean = sum(diffs) / n
    var = sum((d - mean) ** 2 for d in diffs) / max(1, n - 1)
    se = math.sqrt(var / n)
    return {
        "paired_games": len(common),
        "paired_seeds": n,
        "base_wr": round(sum(bm[k] for k in common) / len(common), 5),
        "cand_wr": round(sum(cm[k] for k in common) / len(common), 5),
        "delta": round(mean, 5),
        "ci95_lo": round(mean - 1.96 * se, 5),
        "ci95_hi": round(mean + 1.96 * se, 5),
    }


def summarize_run(run_dir, deck_name="", baseline_dir=""):
    rows = load_bench1_games(run_dir)
    valid = [g for g in rows if int(g["Winner"]) >= 0]
    wins = [1.0 if int(g["Winner"]) == int(g["Seat"]) else (0.5 if int(g["Winner"]) == 0 else 0.0) for g in valid]
    wr = sum(wins) / max(1, len(wins))
    avg_turns = sum(int(g.get("Turns", 0)) for g in valid) / max(1, len(valid))

    # Behavioral telemetry across logged Samples (for primary seat)
    sample_games = 0
    turns_t10 = 0
    coins_t10 = 0
    aya_turns = 0
    aya_coins = 0
    aya_ge2 = 0
    aya_games_upg = 0
    upg_counts = {k: 0 for k in sorted(UPGRADED_COIN_IDS)}
    hand_turns = 0
    hand_freq = {}

    for g in valid:
        seat = int(g["Seat"])
        samps = [s for s in g.get("Samples", []) if int(s["Seat"]) == seat and int(s["Turn"]) >= 1]
        if not samps:
            continue
        sample_games += 1
        saw_upg = False
        for s in samps:
            hand_turns += 1
            hand = [c["Id"] for c in s.get("Hand", [])]
            for cid in set(hand):
                hand_freq[cid] = hand_freq.get(cid, 0) + 1
            c_cnt = sum(1 for cid in hand if cid in COIN_IDS)
            for cid in hand:
                if cid in upg_counts:
                    upg_counts[cid] += 1
                    saw_upg = True
            if int(s["Turn"]) <= 10:
                turns_t10 += 1
                coins_t10 += c_cnt
            if "JAIL_504" in hand:
                aya_turns += 1
                aya_coins += c_cnt
                if c_cnt >= 2:
                    aya_ge2 += 1
        if saw_upg:
            aya_games_upg += 1

    telemetry = {}
    if sample_games > 0:
        top_held = sorted(
            ((cid, round(cnt / max(1, hand_turns), 3)) for cid, cnt in hand_freq.items()),
            key=lambda x: -x[1],
        )[:12]
        telemetry = {
            "logged_games": sample_games,
            "avg_coins_turn_le_10": round(coins_t10 / max(1, turns_t10), 3),
            "holding_aya_turns": aya_turns,
            "avg_coins_holding_aya": round(aya_coins / max(1, aya_turns), 3),
            "holding_aya_ge2_coins": f"{aya_ge2}/{aya_turns}",
            "games_saw_upgraded_coin": f"{aya_games_upg}/{sample_games}",
            "upgraded_coin_hand_counts": upg_counts,
            "top_held_cards_per_turn": dict(top_held),
        }

    out = {
        "dir": str(run_dir),
        "deck": deck_name or (valid[0].get("Primary", "") if valid else ""),
        "games": len(rows),
        "valid": len(valid),
        "errors": len(rows) - len(valid),
        "winrate": round(wr, 5),
        "avg_turns": round(avg_turns, 2),
        "telemetry": telemetry,
    }
    if baseline_dir:
        out["paired_vs_base"] = paired_ci(rows, load_bench1_games(baseline_dir))
    return out


def propose_with_llm(dossier_path, feedback_json, llm_url, llm_model, out_path):
    dossier = Path(dossier_path).read_text(encoding="utf-8")
    prompt = (
        "You are a Hearthstone strategy scientist. Read the exact card texts in this deck dossier "
        "and recent simulator telemetry, and output ONLY valid JSON matching the LlmPlanBundle schema "
        "(Decks -> deckName -> Rationale, HoldSynergyRules, ChargeHoldRules, HandTokenValueRules, HeroAttackRules, DiscoverRules, MulliganRules).\n\n"
        f"Dossier:\n{dossier}\n\nRecent Telemetry:\n{feedback_json}\n"
    )
    body = json.dumps({
        "model": llm_model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.2,
    }).encode("utf-8")
    req = urllib.request.Request(
        llm_url.rstrip("/") + "/chat/completions",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    content = data["choices"][0]["message"]["content"]
    Path(out_path).write_text(content, encoding="utf-8")
    print(f"Wrote proposed LLM plan to {out_path}")


def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)

    ss = sub.add_parser("summarize")
    ss.add_argument("dir")
    ss.add_argument("--deck", default="")
    ss.add_argument("--baseline", default="")

    se = sub.add_parser("eval")
    se.add_argument("--dll", required=True)
    se.add_argument("--decks", default="standard-decks-top50.json")
    se.add_argument("--deck_idx", type=int, required=True)
    se.add_argument("--deck_name", default="")
    se.add_argument("--baseline", default="")
    se.add_argument("--plan", default="")
    se.add_argument("--first", type=int, default=4600000)
    se.add_argument("--seeds", type=int, default=100)
    se.add_argument("--meta", default="")
    se.add_argument("--tf", default="")
    se.add_argument("--tf_blend", type=float, default=0.85)
    se.add_argument("--hmix", type=float, default=0.35)
    se.add_argument("--nscale", type=float, default=55.0)
    se.add_argument("--sreply", default="minimax")
    se.add_argument("--mull", type=int, default=1)
    se.add_argument("--budget", default="medium")
    se.add_argument("--log", type=int, default=1)
    se.add_argument("--procs", type=int, default=24)
    se.add_argument("--out", required=True)

    sp = sub.add_parser("propose")
    sp.add_argument("--dossier", required=True)
    sp.add_argument("--feedback", default="{}")
    sp.add_argument("--llm-url", required=True)
    sp.add_argument("--llm-model", required=True)
    sp.add_argument("--out", required=True)

    args = p.parse_args()
    if args.cmd == "summarize":
        print(json.dumps(summarize_run(args.dir, args.deck, args.baseline), indent=2, ensure_ascii=False))
    elif args.cmd == "eval":
        cmd = [
            sys.executable, str(HERE / "meta_driver.py"), "bench1",
            "--dll", args.dll, "--decks", args.decks,
            "--primary_idx", str(args.deck_idx),
            "--first", str(args.first), "--seeds", str(args.seeds),
            "--log", str(args.log), "--hmix", str(args.hmix), "--nscale", str(args.nscale),
            "--sreply", args.sreply, "--mull", str(args.mull),
            "--tf_blend", str(args.tf_blend), "--budget", args.budget,
            "--procs", str(args.procs), "--out", args.out,
        ]
        if args.meta:
            cmd.extend(["--meta", args.meta])
        if args.tf:
            cmd.extend(["--tf", args.tf])
        if args.plan:
            cmd.extend(["--llm_plan", args.plan])
        subprocess.check_call(cmd, cwd=HERE)
        rep = summarize_run(args.out, args.deck_name, args.baseline)
        (Path(args.out) / "route1-summary.json").write_text(json.dumps(rep, indent=2, ensure_ascii=False), encoding="utf-8")
        print(json.dumps(rep, indent=2, ensure_ascii=False))
    elif args.cmd == "propose":
        propose_with_llm(args.dossier, args.feedback, args.llm_url, args.llm_model, args.out)


if __name__ == "__main__":
    main()
