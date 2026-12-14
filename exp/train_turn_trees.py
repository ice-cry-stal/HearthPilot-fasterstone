import argparse
import json
from pathlib import Path

import numpy as np
import sklearn
from sklearn.ensemble import GradientBoostingRegressor
from sklearn.tree import DecisionTreeRegressor


def export(model):
    if isinstance(model, DecisionTreeRegressor):
        initial, rate, estimators = 0.0, 1.0, [model]
    else:
        initial, rate, estimators = float(model.init_.constant_.item()), model.learning_rate, model.estimators_.ravel()
    trees = []
    for estimator in estimators:
        tree = estimator.tree_
        trees.append([
            {"Feature": int(feature), "Threshold": float(threshold), "Left": int(left),
             "Right": int(right), "Value": float(value.item())}
            for feature, threshold, left, right, value in zip(
                tree.feature, tree.threshold, tree.children_left, tree.children_right, tree.value
            )
        ])
    return {"Initial": initial, "LearningRate": rate, "Trees": trees}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("run", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    report = json.loads((args.run / "report.json").read_text(encoding="utf-8"))
    with (args.run / "rollouts.jsonl").open(encoding="utf-8") as rows:
        scenes = [json.loads(line) for line in rows]
    train_count = report["Train"]["Roots"]
    train, held_out = scenes[:train_count], scenes[train_count:]
    if len(held_out) != report["Test"]["Roots"] or {s["Seed"] for s in train} & {s["Seed"] for s in held_out}:
        raise ValueError("Unexpected train/test split.")
    features, labels, weights = [], [], []
    for scene in train:
        samples = [row for route in scene["Routes"] for row in route]
        for row in samples:
            features.append(row["Features"])
            labels.append(row["Win"])
            weights.append(1 / len(samples))
    models = {
        "single-tree": DecisionTreeRegressor(max_depth=4, min_samples_leaf=40, random_state=42),
        "gradient-boosted-trees": GradientBoostingRegressor(
            n_estimators=80, max_depth=2, min_samples_leaf=35, learning_rate=0.06, random_state=42
        ),
    }
    artifact = {"TrainingOutcomes": len(labels), "SklearnVersion": sklearn.__version__, "Models": {}}
    held_out_rows = np.asarray([row["Features"] for scene in held_out for route in scene["Routes"] for row in route])
    for name, model in models.items():
        model.fit(features, labels, sample_weight=weights)
        artifact["Models"][name] = export(model)
        artifact["Models"][name]["ReferencePredictions"] = np.clip(model.predict(held_out_rows), 0, 1).tolist()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(artifact, allow_nan=False), encoding="utf-8")


if __name__ == "__main__":
    main()
