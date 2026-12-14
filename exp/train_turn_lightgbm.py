import argparse
import json
import time
from pathlib import Path

import lightgbm as lgb
import numpy as np


def load_split(directory, name):
    x, y, w, seeds = [], [], [], set()
    for path in sorted(directory.glob(f"{name}-*.jsonl")):
        report = json.loads(Path(str(path) + ".report.json").read_text(encoding="utf-8"))
        source_seeds = set(range(report["FirstSeed"], report["FirstSeed"] + report["GameCount"]))
        if seeds & source_seeds or not report["VisibleEffects"]:
            raise ValueError(f"Incompatible or repeated seeds in {path.name}.")
        seeds.update(source_seeds)
        with path.open(encoding="utf-8") as rows:
            for line in rows:
                scene = json.loads(line)
                if scene["Seed"] not in source_seeds:
                    raise ValueError(f"Scene outside shard seed range in {path.name}.")
                outcomes = [row for route in scene["Routes"] for row in route]
                for row in outcomes:
                    x.append(row["Features"])
                    y.append(row["Win"])
                    w.append(1 / len(outcomes))
    if not x:
        raise ValueError(f"No rows in split {name}.")
    return np.asarray(x, dtype=np.float64), np.asarray(y), np.asarray(w), seeds


def export(booster):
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
    return {"Initial": 0, "LearningRate": 1, "Trees": trees, "DoubleInput": True, "SigmoidOutput": True}


def binary_dataset(split, reference=None):
    features, labels, weights, _ = split
    drawn = labels == 0.5
    if np.any(drawn):
        if not np.isin(labels, (0, 0.5, 1)).all():
            raise ValueError("Unexpected game result.")
        # Two opposite half-weight labels have the original draw's binary log loss.
        draw_weights = weights[drawn] / 2
        weights = weights.copy()
        weights[drawn] = draw_weights
        labels = labels.copy()
        labels[drawn] = 0
        features = np.concatenate((features, features[drawn]))
        labels = np.concatenate((labels, np.ones(drawn.sum())))
        weights = np.concatenate((weights, draw_weights))
    return lgb.Dataset(features, label=labels, weight=weights, reference=reference)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("data", type=Path, nargs="?")
    parser.add_argument("output", type=Path, nargs="?")
    parser.add_argument("--verify-gpu", action="store_true")
    parser.add_argument("--backend", choices=("cuda", "gpu"), default="cuda")
    parser.add_argument("--platform", type=int, default=-1)
    parser.add_argument("--device", type=int, default=0)
    args = parser.parse_args()
    params = {"device_type": args.backend, "gpu_device_id": args.device,
              "objective": "binary", "metric": "binary_logloss", "max_bin": 63, "num_threads": 8,
              "num_leaves": 15, "min_data_in_leaf": 60, "learning_rate": 0.05, "lambda_l2": 2.0,
              "seed": 42, "verbosity": 1}
    if args.backend == "gpu":
        params["gpu_platform_id"] = args.platform
    if args.verify_gpu:
        rng = np.random.default_rng(42)
        x = rng.normal(size=(4096, 33))
        y = (x[:, 0] + x[:, 1] > 0).astype(float)
        lgb.train(params, lgb.Dataset(x, label=y), num_boost_round=4)
        return
    if args.data is None or args.output is None:
        parser.error("Supply data and output paths for training.")
    train, validation, test = [load_split(args.data, split) for split in ("train", "validation", "test")]
    sets = [split[3] for split in (train, validation, test)]
    if sets[0] & sets[1] or sets[0] & sets[2] or sets[1] & sets[2]:
        raise ValueError("Seeds must be disjoint across splits.")
    start = time.perf_counter()
    training = binary_dataset(train)
    valid = binary_dataset(validation, reference=training)
    booster = lgb.train(params, training, num_boost_round=500, valid_sets=[valid],
                        callbacks=[lgb.early_stopping(35), lgb.log_evaluation(25)])
    predictions = booster.predict(test[0], num_iteration=booster.best_iteration)
    args.output.mkdir(parents=True, exist_ok=True)
    booster.save_model(args.output / "lightgbm.txt", num_iteration=booster.best_iteration)
    report = {"LightGBMVersion": lgb.__version__, "DeviceType": booster.params["device_type"],
              "BestIteration": booster.best_iteration, "Inputs": train[0].shape[1],
              "Splits": {name: {"Seeds": len(split[3]), "Outcomes": len(split[0])}
                         for name, split in zip(("Train", "Validation", "Test"), (train, validation, test))},
              "TestBrier": float(np.mean((predictions - test[1]) ** 2)),
              "TrainingSeconds": time.perf_counter() - start, "Params": params}
    (args.output / "training.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    (args.output / "lightgbm-engine.json").write_text(json.dumps({
        "Model": export(booster), "ReferencePredictions": predictions.tolist()
    }, allow_nan=False), encoding="utf-8")
    print(json.dumps(report), flush=True)


if __name__ == "__main__":
    main()
