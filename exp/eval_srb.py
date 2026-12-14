"""Run AutoStone SRB worker stages and analyze paired sibling rollouts."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from itertools import combinations
import json
import math
from pathlib import Path
import random
from statistics import mean, median, stdev
import subprocess


EXP = Path(__file__).resolve().parent
LAMBDAS = (0.1, 0.25, 0.5, 1.0, 1.5, 2.0, 3.0, 4.0)
SCOPES = dict(deterministic=False, stochastic=True, all=None)
SCORE_FIELDS = dict(S0="S0_VLogit", S0b="S0b_SearchQ", S1="S1_H", S3="S3_V63Static",
                    S3_deep="S3_V63Deep", S4="S4_V63Minimax", S5="S5_NeuralReply", S6_Delta="S6_Delta")
SCORERS = ("S0", "S0b", "S1", "S2", "S3", "S3_deep", "S4", "S5", "S6_Delta")


def read_jsonl(paths, key="RootId"):
    rows = {}
    for path in paths or ():
        with open(path, encoding="utf-8-sig") as source:
            for line_number, line in enumerate(source, 1):
                if not line.strip():
                    continue
                row = json.loads(line)
                row_id = row[key]
                if row_id in rows:
                    raise ValueError(f"{path}:{line_number}: duplicate {key} {row_id!r}")
                rows[row_id] = row
    return rows


def candidates(row):
    items = row.get("Candidates", ())
    indexed = {candidate["CandId"]: candidate for candidate in items}
    if len(indexed) != len(items):
        raise ValueError(f"Duplicate CandId in root {row.get('RootId')!r}")
    return indexed


def outcome_vectors(row, ids):
    vectors = {}
    truncated = row.get("TruncPlies", 0) > 0
    signed = truncated and row.get("TruncEval") == "v_logit"

    def valid(x):
        if signed:
            return x == -7 or -6 <= x <= 6
        if truncated:
            return x == -1 or 0 <= x <= 1
        return x in (-1, 0, 0.5, 1)

    for cid, candidate in candidates(row).items():
        outcomes = candidate["Outcomes"]
        if cid not in ids or len(outcomes) != row["N"] or not all(map(valid, outcomes)):
            raise ValueError(f"Invalid rollout vector for {row['RootId']}/{cid}")
        # Affine rescaling preserves comparisons of signed means and paired gaps.
        vectors[cid] = [-1 if x == -7 else (x + 6) / 12 for x in outcomes] if signed else outcomes
    return vectors


def valid_mean(outcomes):
    valid = [x for x in outcomes if x >= 0]
    return mean(valid) if valid else None


def split_of(root_id=None, seed=None):
    key = seed if seed is not None else root_id
    return "test" if sha256(str(key).encode("utf-8")).digest()[0] & 1 else "dev"


def cluster_of(root_id, root):
    seed = root.get("Seed")
    return ("seed", seed) if seed is not None else ("root", root_id)


def finite(value):
    return value is not None and math.isfinite(value)


def join(roots, rollouts, cpu, delta=None):
    for source in (rollouts, cpu, delta or {}):
        if extra := source.keys() - roots.keys():
            raise ValueError(f"Results refer to unknown roots (e.g. {next(iter(extra))!r})")
    for root_id, root in sorted(roots.items(), key=lambda item: str(item[0])):
        plans = candidates(root)
        labels = outcome_vectors(rollouts[root_id], plans) if root_id in rollouts else {}
        scores = candidates(cpu.get(root_id, {}))
        if scores.keys() - plans.keys():
            raise ValueError(f"CPU score contains unknown candidates in {root_id!r}")
        delta_candidates = candidates(delta.get(root_id, {})) if delta is not None else {}
        if delta_candidates.keys() - plans.keys():
            raise ValueError(f"Delta score contains unknown candidates in {root_id!r}")
        data = []
        for cid, plan in plans.items():
            vector = labels.get(cid, ())
            winrate = valid_mean(vector)
            if winrate is not None:
                fields = {**plan, **scores.get(cid, {})}
                values = {name: fields.get(field) for name, field in SCORE_FIELDS.items() if name != "S6_Delta"}
                if delta is not None:
                    values["S6_Delta"] = delta_candidates.get(cid, {}).get("S6_Delta")
                data.append((cid, plan["Stochastic"], vector, winrate, values))
        yield cluster_of(root_id, root), data


def paired_labels(items):
    pairs = []
    for a, b in combinations(items, 2):
        diff = [x - y for x, y in zip(a[2], b[2]) if x >= 0 and y >= 0]
        if len(diff) < 2:
            continue
        gap = mean(diff)
        decidable = abs(gap) > 1.96 * stdev(diff) / math.sqrt(len(diff))
        pairs.append((a[0], b[0], gap, decidable))
    return pairs


def sign(value):
    return (value > 0) - (value < 0)


def kendall_tau(labels, scores):
    """Kendall tau-b, undefined when either ranking is constant."""
    concordance = labels_ordered = scores_ordered = 0
    for a, b in combinations(labels.keys() & scores.keys(), 2):
        left = sign(labels[a] - labels[b])
        right = sign(scores[a] - scores[b])
        concordance += left * right
        labels_ordered += bool(left)
        scores_ordered += bool(right)
    denom = math.sqrt(labels_ordered * scores_ordered)
    return concordance / denom if denom else None


def scorer_values(items, scorer, weight):
    scores = {}
    for cid, _, _, _, values in items:
        if scorer == "S2":
            if finite(values["S0"]) and finite(values["S1"]):
                scores[cid] = values["S0"] + weight * values["S1"]
        elif finite(values[scorer]):
            scores[cid] = values[scorer]
    return scores


def measurements(labels, pairs, scores):
    spa = [0.0, 0.0, 0.0]
    counts = [0, 0, 0]
    eligible = 0
    for a, b, gap, decidable in pairs:
        if a not in scores or b not in scores:
            continue
        eligible += 1
        if not decidable:
            continue
        direction = sign(scores[a] - scores[b]) * sign(gap)
        hit = (1 + direction) / 2
        bucket = 1 if abs(gap) >= 0.05 else 2
        spa[0] += hit
        spa[bucket] += hit
        counts[0] += 1
        counts[bucket] += 1
    if len(scores) >= 2:
        top = max(scores, key=lambda cid: (scores[cid], -cid))
        regret = max(labels[cid] for cid in scores) - labels[top]
        tau = kendall_tau(labels, scores)
    else:
        regret = tau = None
    return dict(spa=(spa[0], counts[0]), spa_ge_005=(spa[1], counts[1]),
                spa_lt_005=(spa[2], counts[2]), decidable_pair_rate=(counts[0], eligible),
                top1_regret=(regret or 0.0, int(regret is not None)),
                kendall_tau=(tau or 0.0, int(tau is not None)))


def ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def ci95(draws):
    if not draws:
        return [None, None]
    draws.sort()
    return [draws[math.floor(0.025 * (len(draws) - 1))],
            draws[math.ceil(0.975 * (len(draws) - 1))]]


def bootstrap(data, iterations, seed=1703):
    """Resample seed totals. Legacy inputs may omit the cluster from each row."""
    data = list(data)
    totals = {}
    for index, row in enumerate(data):
        x, n = row[:2]
        key = ("cluster", row[2]) if len(row) == 3 else ("row", index)
        cluster_x, cluster_n = totals.get(key, (0, 0))
        totals[key] = (cluster_x + x, cluster_n + n)
    clusters = list(totals.values())
    n = sum(row[1] for row in data)
    value = ratio(sum(row[0] for row in data), n)
    rng = random.Random(seed)
    draws = []
    if value is not None:
        for _ in range(iterations):
            sample = rng.choices(clusters, k=len(clusters))
            estimate = ratio(sum(x for x, _ in sample), sum(n for _, n in sample))
            if estimate is not None:
                draws.append(estimate)
    return dict(value=value, ci95=ci95(draws), n=n,
                roots=sum(row[1] > 0 for row in data), clusters=sum(n > 0 for _, n in clusters))


def paired_delta(rows, metric, iterations):
    matched = [(row[1][metric][0] - row[0][metric][0], row[0][metric][1], *row[2:])
               for row in rows if row[0][metric][1] > 0]
    return bootstrap(matched, iterations, seed=1741)


def group_data(joined, split, stochastic):
    groups = []
    for cluster, data in joined:
        if split_of(cluster[1]) != split:
            continue
        items = [item for item in data if stochastic is None or item[1] == stochastic]
        if len(items) >= 2:
            groups.append((items, {item[0]: item[3] for item in items}, paired_labels(items), cluster))
    return groups


def tune_lambda(groups):
    trials = []
    for weight in LAMBDAS:
        rows = [measurements(labels, pairs, scorer_values(items, "S2", weight))
                for items, labels, pairs, _ in groups]
        spa = ratio(sum(row["spa"][0] for row in rows), sum(row["spa"][1] for row in rows))
        regret = ratio(sum(row["top1_regret"][0] for row in rows),
                       sum(row["top1_regret"][1] for row in rows))
        trials.append(dict(weight=weight, spa=spa, top1_regret=regret))
    eligible = [trial for trial in trials if trial["spa"] is not None or trial["top1_regret"] is not None]
    best = max(eligible, key=lambda t: (t["spa"] if t["spa"] is not None else -1,
                                        -(t["top1_regret"] if t["top1_regret"] is not None else math.inf)),
               default=None)
    return (None if best is None else best["weight"]), trials


def evaluate(groups, weight, iterations, include_delta=False):
    metrics = {}
    for scorer in SCORERS:
        if scorer == "S6_Delta" and not include_delta:
            continue
        rows = [(measurements(labels, pairs, scorer_values(items, scorer, weight)), cluster)
                for items, labels, pairs, cluster in groups if scorer != "S2" or weight is not None]
        metrics[scorer] = {name: bootstrap([(*row[name], cluster) for row, cluster in rows], iterations)
                           for name in measurements({}, (), {})}
    coverage = bootstrap([(sum(pair[3] for pair in pairs), len(pairs), cluster)
                          for _, _, pairs, cluster in groups], iterations)
    return dict(roots=len(groups), decidable_pair_rate=coverage, scorers=metrics)


def disagreement(groups, iterations):
    if not groups or any(labels.keys() != {0, 1} for _, labels, _, _ in groups):
        return None
    gaps = []
    result = dict(cand1_better=0, cand0_better=0, ties=0,
                  decidable_cand1_better=0, decidable_cand0_better=0)
    for _, labels, pairs, cluster in groups:
        gap = labels[1] - labels[0]
        gaps.append((gap, 1, cluster))
        result["cand1_better" if gap > 0 else "cand0_better" if gap < 0 else "ties"] += 1
        for a, _, paired_gap, decidable in pairs:
            if decidable:
                result["decidable_cand1_better" if (a == 1) == (paired_gap > 0)
                       else "decidable_cand0_better"] += 1
    return dict(cand1_minus_cand0=bootstrap(gaps, iterations), **result)


def gate_one(groups, test, weight, iterations, online_nonsignificant, include_delta=False):
    comparisons = {}
    for scorer in ("S1", "S2", "S3", "S3_deep", "S4", "S5") + (("S6_Delta",) if include_delta else ()):
        if scorer == "S2" and weight is None:
            continue
        rows = []
        for items, labels, pairs, cluster in groups:
            baseline = scorer_values(items, "S0", weight)
            other = scorer_values(items, scorer, weight)
            common = baseline.keys() & other.keys()
            rows.append((measurements(labels, pairs, {cid: baseline[cid] for cid in common}),
                         measurements(labels, pairs, {cid: other[cid] for cid in common}), cluster))
        comparisons[scorer] = dict(delta_spa=paired_delta(rows, "spa", iterations),
                                   delta_top1_regret=paired_delta(rows, "top1_regret", iterations))
    best_spa = max((s for s in comparisons if comparisons[s]["delta_spa"]["value"] is not None),
                   key=lambda s: comparisons[s]["delta_spa"]["value"], default=None)
    best_regret = min((s for s in comparisons if comparisons[s]["delta_top1_regret"]["value"] is not None),
                      key=lambda s: comparisons[s]["delta_top1_regret"]["value"], default=None)
    spa = comparisons[best_spa]["delta_spa"] if best_spa else None
    regret = comparisons[best_regret]["delta_top1_regret"] if best_regret else None
    rate = test["decidable_pair_rate"]["value"]
    if rate is None or rate < 0.30:
        verdict = "LOW_DECIDABLE_RATE"
    elif ((spa and spa["value"] >= 0.03 and spa["ci95"][0] > 0)
          or (regret and regret["ci95"][1] < 0)):
        verdict = "CONFIRMED"
    elif spa and abs(spa["value"]) < 0.02 and online_nonsignificant:
        verdict = "REFUTED"
    else:
        verdict = "GRAY_ZONE"
    return dict(verdict=verdict, best_spa_scorer=best_spa, delta_spa=spa,
                best_regret_scorer=best_regret, delta_top1_regret=regret,
                stage2_all_nonsignificant=online_nonsignificant, comparisons=comparisons)


def monotonicity(paths):
    groups = {}
    for row in read_jsonl(paths).values():
        for case in row["Cases"]:
            for perturbation in (case["perturbation"], "all"):
                groups.setdefault((case["scorer"], perturbation), []).append(case)
    summary = []
    for (scorer, perturbation), cases in sorted(groups.items()):
        for scope, subset in (("raw", cases), ("H-verified", [c for c in cases if c["h_verified"]])):
            summary.append(dict(scorer=scorer, perturbation=perturbation, scope=scope, n=len(subset),
                                wrong_dir_rate=mean(c["wrong_direction"] for c in subset) if subset else None,
                                median_abs_delta=median(c["abs_delta"] for c in subset) if subset else None))
    return summary


def bias_check(roots, rollouts, bias, iterations):
    if extra := bias.keys() - roots.keys():
        raise ValueError(f"Bias results refer to unknown roots (e.g. {next(iter(extra))!r})")
    result = {}
    for scope, stochastic in SCOPES.items():
        taus, signs, decidable_signs = [], [], []
        for root_id in sorted(bias.keys() & rollouts.keys(), key=str):
            plans = candidates(roots[root_id])
            a = outcome_vectors(rollouts[root_id], plans)
            b = outcome_vectors(bias[root_id], plans)
            ids = [cid for cid in a.keys() & b.keys() if stochastic is None or plans[cid]["Stochastic"] == stochastic]
            labels = {cid: p for cid in ids if (p := valid_mean(a[cid])) is not None}
            scores = {cid: p for cid in ids if (p := valid_mean(b[cid])) is not None}
            tau = kendall_tau(labels, scores)
            cluster = cluster_of(root_id, roots[root_id])
            taus.append((tau or 0.0, int(tau is not None), cluster))
            # Decidability is measured on the primary rollout, using matched games.
            common = sorted(labels.keys() & scores.keys())
            pairs = paired_labels([(cid, plans[cid]["Stochastic"], a[cid], labels[cid], {}) for cid in common])
            decidable = {(i, j) for i, j, _, decided in pairs if decided}
            hits = count = decisive_hits = decisive_count = 0
            for i, j in combinations(common, 2):
                left, right = sign(labels[i] - labels[j]), sign(scores[i] - scores[j])
                if not left or not right:
                    continue
                hits += left == right
                count += 1
                if (i, j) in decidable:
                    decisive_hits += left == right
                    decisive_count += 1
            signs.append((hits, count, cluster))
            decidable_signs.append((decisive_hits, decisive_count, cluster))
        stats = bootstrap(taus, iterations)
        value = stats["value"]
        result[scope] = dict(kendall_tau=stats, sign_agreement=bootstrap(signs, iterations),
                             decidable_sign_agreement=bootstrap(decidable_signs, iterations),
                             recommend_search_labels=None if value is None else value < 0.5)
    return result


def fmt(value):
    return "n/a" if value is None else f"{value:.4f}"


def analyze(args):
    roots = read_jsonl(args.roots)
    rollouts = read_jsonl(args.rollouts)
    cpu = read_jsonl(args.cpu_scores)
    delta = read_jsonl(args.delta_scores) if args.delta_scores else None
    joined = list(join(roots, rollouts, cpu, delta))
    groups = {(split, scope): group_data(joined, split, stochastic)
              for split in ("dev", "test") for scope, stochastic in SCOPES.items()}
    weight, trials = tune_lambda(groups["dev", args.scope])
    splits = {split: {scope: evaluate(groups[split, scope], weight, args.bootstrap, delta is not None)
                      for scope in SCOPES}
              for split in ("dev", "test")}
    gate = gate_one(groups["test", args.scope], splits["test"][args.scope], weight, args.bootstrap,
                    args.stage2_all_nonsignificant, delta is not None)
    seeds = sorted({r["Seed"] for r in roots.values() if "Seed" in r})
    summary = dict(roots=len(roots), rollout_roots=len(rollouts), cpu_score_roots=len(cpu),
                   seed_range=[seeds[0], seeds[-1]] if seeds else None, unique_seeds=len(seeds),
                   bootstrap_iterations=args.bootstrap, lambda_star=weight, lambda_dev_trials=trials,
                   scope=args.scope, splits=splits, gate1=gate)
    active = groups["dev", args.scope] + groups["test", args.scope]
    if stats := disagreement(active, args.bootstrap):
        summary["disagreement"] = stats
        delta = stats["cand1_minus_cand0"]
        lo, hi = map(fmt, delta["ci95"])
        print(f"Disagreement {args.scope} | cand1_minus_cand0 {fmt(delta['value'])} | 95% CI [{lo}, {hi}] | "
              f"cand1 better {stats['cand1_better']} | cand0 better {stats['cand0_better']} | ties {stats['ties']} | "
              f"decidable cand1 better {stats['decidable_cand1_better']} | "
              f"decidable cand0 better {stats['decidable_cand0_better']}")
    print(f"Dev lambda {fmt(weight)} | Gate 1 {gate['verdict']}")
    if delta := gate["delta_spa"]:
        lo, hi = map(fmt, delta["ci95"])
        print(f"Test {gate['best_spa_scorer']} - S0 | paired delta SPA {fmt(delta['value'])} | 95% CI [{lo}, {hi}]")
    for split, scopes in splits.items():
        for scope, stats in scopes.items():
            print(f"{split} / {scope} | roots {stats['roots']} | "
                  f"decidable {fmt(stats['decidable_pair_rate']['value'])}")
            print(f"{'Scorer':<10} {'SPA':>9} {'Regret':>9} {'Kendall tau':>12}")
            for scorer, metrics in stats["scorers"].items():
                values = [fmt(metrics[k]["value"]) for k in ("spa", "top1_regret", "kendall_tau")]
                print(f"{scorer:<10} {values[0]:>9} {values[1]:>9} {values[2]:>12}")
    if args.bias_rollouts:
        summary["bias_check"] = bias_check(roots, rollouts, read_jsonl(args.bias_rollouts), args.bootstrap)
        for scope, result in summary["bias_check"].items():
            print(f"Rollout bias {scope} | Kendall tau {fmt(result['kendall_tau']['value'])} | "
                  f"sign agreement {fmt(result['sign_agreement']['value'])} | "
                  f"decidable sign agreement {fmt(result['decidable_sign_agreement']['value'])}")
    for mode, paths in (("neural", args.mono_neural), ("cpu", args.mono_cpu)):
        if paths:
            rows = monotonicity(paths)
            summary[f"monotonicity_{mode}"] = rows
            print(f"Monotonicity {mode} | scorer / perturbation / scope / n / wrong_dir_rate / median_|delta|")
            for row in rows:
                print(f"{row['scorer']} / {row['perturbation']} / {row['scope']} / {row['n']} / "
                      f"{fmt(row['wrong_dir_rate'])} / {fmt(row['median_abs_delta'])}")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def run_stage(args, worker_args):
    if any("=" not in arg for arg in worker_args):
        raise ValueError("Worker options must be key=value")
    options = dict(arg.split("=", 1) for arg in worker_args)
    if len(options) != len(worker_args):
        raise ValueError("Duplicate worker option")
    if args.procs > 1 and {"shard_idx", "shard_count"} & options.keys():
        raise ValueError("Explicit shard options require --procs 1")
    if not args.out:
        raise ValueError("--out is required")
    if "out" in options:
        raise ValueError("Use --out to set the worker output")

    def launch(index):
        shard = dict(options)
        path = args.out
        if args.procs > 1:
            shard.update(shard_idx=index, shard_count=args.procs)
            path = path.with_name(f"{path.stem}-{index:03d}{path.suffix}")
        cmd = [str(args.dotnet), str(args.worker), f"autostone-srb-{args.stage}", f"out={path.resolve()}",
               *(f"{key}={value}" for key, value in shard.items())]
        return subprocess.run(cmd, check=False).returncode

    with ThreadPoolExecutor(max_workers=args.procs) as executor:
        return int(any(list(executor.map(launch, range(args.procs)))))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--analyze", action="store_true")
    modes.add_argument("--stage", choices=("sample", "disagree", "rollout", "score-cpu", "score-delta", "monotonicity"))
    parser.add_argument("--out", type=Path, required=True)
    for name in ("roots", "rollouts", "cpu-scores", "delta-scores", "bias-rollouts", "mono-neural", "mono-cpu"):
        parser.add_argument(f"--{name}", nargs="+", type=Path)
    parser.add_argument("--stage2-all-nonsignificant", action="store_true")
    parser.add_argument("--scope", choices=("deterministic", "all"), default="deterministic")
    parser.add_argument("--bootstrap", type=int, default=1000)
    parser.add_argument("--dotnet", default="dotnet")
    parser.add_argument("--worker", type=Path)
    parser.add_argument("--procs", type=int, default=1)
    args, worker_args = parser.parse_known_args()
    if args.bootstrap < 1 or args.procs < 1:
        parser.error("--bootstrap and --procs must be positive")
    try:
        if args.analyze:
            if worker_args or not args.roots or not args.rollouts:
                parser.error("--analyze requires --roots and --rollouts")
            analyze(args)
            return 0
        if args.worker is None:
            folder = "Release/net10.0" if args.stage in ("disagree", "score-delta") else "snap-v8-10"
            args.worker = EXP / "bin" / folder / "Experiment.dll"
        return run_stage(args, worker_args)
    except (OSError, ValueError, KeyError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    raise SystemExit(main())
