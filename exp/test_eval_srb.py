"""CPU-only checks for the SRB JSONL analyzer and legacy duel telemetry."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

if __package__:
    from .eval_autostone import summarize
    from .eval_srb import bootstrap, kendall_tau, outcome_vectors, paired_delta, paired_labels, split_of, valid_mean
else:
    from eval_autostone import summarize
    from eval_srb import bootstrap, kendall_tau, outcome_vectors, paired_delta, paired_labels, split_of, valid_mean


EXP = Path(__file__).resolve().parent


def write_jsonl(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


class SrbTest(unittest.TestCase):
    def test_truncated_outcome_vectors(self):
        row = dict(RootId="fixture", N=3, TruncPlies=2, TruncEval="v",
                   Candidates=[dict(CandId=0, Outcomes=[0.25, 0.5, -1])])
        self.assertEqual(valid_mean(outcome_vectors(row, {0})[0]), 0.375)
        with self.assertRaises(ValueError):
            outcome_vectors({**row, "TruncPlies": 0}, {0})
        row["TruncEval"] = "v_logit"
        row["Candidates"][0]["Outcomes"] = [-1, 1, -7]
        self.assertEqual(outcome_vectors(row, {0})[0], [5 / 12, 7 / 12, -1])
        self.assertEqual(valid_mean(outcome_vectors(row, {0})[0]), 0.5)

    def test_analyze_cli(self):
        roots, low_k, cpu, high_k = [], [], [], []
        for index in range(20):
            root_id = f"mock:{index}"
            roots.append({"RootId": root_id, "Candidates": [
                dict(CandId=cid, Stochastic=cid >= 2, S0_VLogit=0.1 * (cid % 2),
                     S0b_SearchQ=1 - cid % 2, S5_NeuralReply=1 - cid % 2)
                for cid in range(4)]})
            labels = [dict(CandId=cid, Outcomes=[1 - cid % 2] * 32) for cid in range(4)]
            low_k.append(dict(RootId=root_id, N=32, Candidates=labels))
            high_k.append(dict(RootId=root_id, N=32, Candidates=labels))
            cpu.append({"RootId": root_id, "Candidates": [
                dict(CandId=cid, S1_H=0.4 * (1 - cid % 2), S3_V63Static=1 - cid % 2,
                     S3_V63Deep=1 - cid % 2, S4_V63Minimax=1 - cid % 2)
                for cid in range(4)]})

        with tempfile.TemporaryDirectory() as folder:
            paths = {name: Path(folder, f"{name}.jsonl") for name in ("roots", "rollouts", "cpu", "bias")}
            for name, rows in zip(paths, (roots, low_k, cpu, high_k)):
                paths[name].write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
            out = Path(folder, "summary.json")
            process = subprocess.run([
                sys.executable, str(Path(__file__).with_name("eval_srb.py")), "--analyze",
                "--roots", str(paths["roots"]), "--rollouts", str(paths["rollouts"]),
                "--cpu-scores", str(paths["cpu"]), "--bias-rollouts", str(paths["bias"]), "--out", str(out),
            ], check=True, capture_output=True, text=True)
            summary = json.loads(out.read_text(encoding="utf-8"))

        self.assertIn("Gate 1 CONFIRMED", process.stdout)
        self.assertEqual(summary["lambda_star"], 0.5)
        self.assertEqual(summary["gate1"]["delta_spa"]["ci95"], [1, 1])
        self.assertEqual(summary["bias_check"]["deterministic"]["kendall_tau"]["value"], 1)
        for split in ("dev", "test"):
            for scope in ("deterministic", "stochastic"):
                data = summary["splits"][split][scope]
                self.assertEqual(data["roots"], sum(split_of(row["RootId"]) == split for row in roots))
                self.assertEqual(data["decidable_pair_rate"]["value"], 1)
                self.assertEqual(data["scorers"]["S0"]["spa"]["value"], 0)
                self.assertEqual(data["scorers"]["S0"]["top1_regret"]["ci95"], [1, 1])
                self.assertEqual(data["scorers"]["S0"]["kendall_tau"]["value"], -1)
                self.assertEqual(data["scorers"]["S2"]["spa_ge_005"]["value"], 1)
                self.assertIsNone(data["scorers"]["S2"]["spa_lt_005"]["value"])

    def test_paired_mask_and_ties(self):
        rows = [(0, False, [1, -1, 0.5], 0.75, {}),
                (1, False, [0, 1, -1], 0.5, {})]
        self.assertEqual(paired_labels(rows), [])
        self.assertAlmostEqual(kendall_tau({0: 0, 1: 1, 2: 2}, {0: 0, 1: 1, 2: 1}), (2 / 3) ** 0.5)

    def test_seed_clustered_bootstrap(self):
        rows = [(value, 1, seed) for seed, value in ((42, 0), (43, 1)) for _ in range(10)]
        clustered = bootstrap(rows, 1000)
        independent = bootstrap([row[:2] for row in rows], 1000)
        self.assertEqual(clustered, dict(value=0.5, ci95=[0, 1], n=20, roots=20, clusters=2))
        self.assertEqual(independent["value"], clustered["value"])
        self.assertEqual(independent["clusters"], 20)
        self.assertGreater(independent["ci95"][0], clustered["ci95"][0])
        self.assertLess(independent["ci95"][1], clustered["ci95"][1])
        paired = [({"spa": (0, n)}, {"spa": (x, n)}, seed) for x, n, seed in rows]
        self.assertEqual(paired_delta(paired, "spa", 1000), clustered)
        self.assertEqual(bootstrap([(1, 1, 42), (0, 3, 43)], 10)["value"], 0.25)

    def test_all_scope_disagreement_and_bias(self):
        dev_seed = next(seed for seed in range(100) if split_of(seed) == "dev")
        test_seed = next(seed for seed in range(100) if split_of(seed) == "test")
        legacy_test = next(f"mixed:{i}" for i in range(100) if split_of(f"mixed:{i}") == "test")
        legacy_dev = next(f"mixed:{i}" for i in range(100) if split_of(f"mixed:{i}") == "dev")
        cases = [(legacy_test, dev_seed, 0, 1, 0, 1),
                 (legacy_dev, dev_seed, 0, 1, 0, 1),
                 ("test:win", test_seed, 0, 1, 1, 0),
                 ("test:loss", test_seed, 1, 0, 1, 0),
                 ("test:tie", test_seed, 0, 0, 0, 1)]
        roots, primary, bias = [], [], []
        for root_id, seed, a0, a1, b0, b1 in cases:
            roots.append(dict(RootId=root_id, Seed=seed, Candidates=[
                dict(CandId=cid, Stochastic=cid == 1, S0_VLogit=1 - cid, S1_H=cid) for cid in (0, 1)
            ]))
            for rows, outcomes in ((primary, (a0, a1)), (bias, (b0, b1))):
                rows.append(dict(RootId=root_id, N=4, Candidates=[
                    dict(CandId=cid, Outcomes=[outcome] * 4) for cid, outcome in enumerate(outcomes)
                ]))
        with tempfile.TemporaryDirectory() as folder:
            root_path, rollout_path, bias_path, out = (Path(folder, name)
                                                       for name in ("roots", "rollouts", "bias", "summary"))
            for path, rows in ((root_path, roots), (rollout_path, primary), (bias_path, bias)):
                write_jsonl(path, rows)
            output = subprocess.run([
                sys.executable, str(EXP / "eval_srb.py"), "--analyze", "--scope", "all",
                "--roots", str(root_path), "--rollouts", str(rollout_path), "--bias-rollouts", str(bias_path),
                "--out", str(out), "--bootstrap", "100",
            ], check=True, capture_output=True, text=True)
            summary = json.loads(out.read_text(encoding="utf-8"))
        self.assertIn("cand1_minus_cand0", output.stdout)
        self.assertIn("sign agreement", output.stdout)
        self.assertEqual(summary["splits"]["dev"]["all"]["roots"], 2)
        self.assertEqual(summary["splits"]["test"]["all"]["roots"], 3)
        self.assertEqual(summary["splits"]["test"]["deterministic"]["roots"], 0)
        self.assertEqual(summary["gate1"]["comparisons"]["S1"]["delta_spa"]["n"], 2)
        stats = summary["disagreement"]
        self.assertEqual(stats["cand1_minus_cand0"],
                         dict(value=0.4, ci95=[0, 1], n=5, roots=5, clusters=2))
        self.assertEqual((stats["cand1_better"], stats["cand0_better"], stats["ties"]), (3, 1, 1))
        self.assertEqual((stats["decidable_cand1_better"], stats["decidable_cand0_better"]), (3, 1))
        agreement = summary["bias_check"]["all"]
        self.assertEqual(agreement["sign_agreement"]["value"], 0.75)
        self.assertEqual(agreement["sign_agreement"]["n"], 4)
        self.assertEqual(agreement["decidable_sign_agreement"]["value"], 0.75)

    def test_disagree_worker_smoke(self):
        worker = EXP / "bin" / "Release" / "net10.0" / "Experiment.dll"
        local_dotnet = Path.home() / ".dotnet" / ("dotnet.exe" if os.name == "nt" else "dotnet")
        dotnet = os.environ.get("SRB_DOTNET") or (str(local_dotnet) if local_dotnet.is_file() else shutil.which("dotnet"))
        if not worker.is_file() or not dotnet:
            self.skipTest("Build Experiment.csproj in Release with the .NET 10 SDK to run the worker smoke test.")

        def run(*args):
            result = subprocess.run(args, cwd=EXP.parent, capture_output=True, text=True, timeout=30, encoding="utf-8")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return result.stdout

        with tempfile.TemporaryDirectory() as folder:
            root_path, rollout_path, out = (Path(folder, name) for name in ("roots", "rollouts", "summary"))
            # A neural+h comparison exercises real search without loading any external model.
            sampled = run(sys.executable, str(EXP / "eval_srb.py"), "--stage", "disagree",
                          "--worker", str(worker), "--dotnet", dotnet, "--out", str(root_path),
                          "fixture=1", "seeds=5", "target_roots=1", "rollout_k=2",
                          "b_eot_eval=neural_h", "b_eot_h_lambda=1", "score_s5=0")
            self.assertEqual(json.loads(sampled)["errors"], 0)
            rows = [json.loads(line) for line in root_path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(rows), 1)
            root = rows[0]
            self.assertEqual(root["Seat"], (root["Seed"] - 6920000) % 2 + 1)
            self.assertEqual(root["StepIndex"], len(root["PrefixLegalIndices"]))
            self.assertEqual([c["CandId"] for c in root["Candidates"]], [0, 1])
            self.assertEqual(len({c["PlanKey"] for c in root["Candidates"]}), 2)
            rolled = run(dotnet, str(worker), "autostone-srb-rollout", "fixture=1", "n_rollouts=4",
                         f"in={root_path}", f"out={rollout_path}")
            self.assertEqual(json.loads(rolled.splitlines()[0])["errors"], 0)
            self.assertEqual(json.loads(rolled.splitlines()[-1])["rollout_errors"], 0)
            run(sys.executable, str(EXP / "eval_srb.py"), "--analyze", "--scope", "all", "--roots", str(root_path),
                "--rollouts", str(rollout_path), "--out", str(out), "--bootstrap", "100")
            summary = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(summary["disagreement"]["cand1_minus_cand0"]["clusters"], 1)

    def test_legacy_and_current_latency(self):
        first = dict(Seed=1, Seat=1, Winner=1, Steps=2, AvgDecisionMs=4)
        old = summarize({(1, 1): first})
        self.assertEqual(old["avgTurnMs"], 4)
        self.assertIsNone(old["maxTurnMs"])
        self.assertIsNone(old["maxDecisionMs"])
        second = dict(Seed=2, Seat=2, Winner=2, Steps=2, AvgDecisionMs=6, AvgTurnMs=12, TimedTurns=1,
                      MaxDecisionMs=7, MaxTurnMs=12)
        third = dict(Seed=3, Seat=1, Winner=-1, Steps=9, MaxDecisionMs=1000, MaxTurnMs=1000)
        current = summarize({(1, 1): first, (2, 2): second, (3, 1): third})
        self.assertEqual((current["avgDecisionMs"], current["avgTurnMs"]), (5, 12))
        self.assertEqual((current["maxDecisionMs"], current["maxTurnMs"]), (7, 12))


if __name__ == "__main__":
    unittest.main()
