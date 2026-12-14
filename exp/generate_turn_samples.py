import argparse
import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    parser.add_argument("coach_run", type=Path)
    parser.add_argument("--train", type=int, default=768)
    parser.add_argument("--validation", type=int, default=96)
    parser.add_argument("--test", type=int, default=96)
    parser.add_argument("--workers", type=int, default=12)
    parser.add_argument("--shard-size", type=int, default=48)
    parser.add_argument("--dotnet", type=Path, default=os.environ.get("DOTNET_EXE") or "dotnet")
    args = parser.parse_args()
    sizes = {"train": args.train, "validation": args.validation, "test": args.test}
    starts = {"train": 5_000_000, "validation": 6_000_000, "test": 7_000_000}
    if args.workers < 1 or not 8 <= args.shard_size <= 1000 or args.shard_size % 8:
        parser.error("Use a positive worker count and a shard size divisible by eight.")
    if any(not 0 < size < 1_000_000 or size % 8 for size in sizes.values()):
        parser.error("Each split must have a positive number of games divisible by eight and below one million.")
    args.output.mkdir(parents=True, exist_ok=True)
    jobs = [(split, starts[split] + offset, min(args.shard_size, size - offset))
            for split, size in sizes.items() for offset in range(0, size, args.shard_size)]
    jobs = sorted(jobs, key=lambda job: job[2], reverse=True)

    def sample(job):
        split, seed, count = job
        output = args.output / f"{split}-{seed}.jsonl"
        report_path = Path(str(output) + ".report.json")
        if not (output.is_file() and report_path.is_file()):
            command = [args.dotnet, "bin/Release/net10.0/Experiment.dll", "turn-value-sample",
                       str(seed), str(count), "standard-decks.json", args.coach_run, output]
            log = output.with_suffix(".log")
            with log.open("w", encoding="utf-8") as stream:
                result = subprocess.run(command, stdout=stream, stderr=subprocess.STDOUT, check=False)
            if result.returncode:
                raise RuntimeError(f"{output.name} failed with exit {result.returncode}. See {log}.")
        report = json.loads(report_path.read_text(encoding="utf-8"))
        if (report["FirstSeed"], report["GameCount"], report["VisibleEffects"]) != (seed, count, True):
            raise ValueError(f"Incompatible shard {output.name}.")
        return split, report

    totals = {split: {"Games": 0, "Roots": 0, "Outcomes": 0, "FailedWorlds": 0} for split in sizes}
    with ThreadPoolExecutor(args.workers) as pool:
        for index, future in enumerate(as_completed([pool.submit(sample, job) for job in jobs]), 1):
            split, report = future.result()
            t = totals[split]
            t["Games"] += report["GameCount"]
            t["Roots"] += report["Samples"]["Roots"]
            t["Outcomes"] += report["Samples"]["Outcomes"]
            t["FailedWorlds"] += report["FailedWorlds"]
            print(f"{index}/{len(jobs)} shards, {split}: {t['Games']}/{sizes[split]} games, {t['Outcomes']} outcomes", flush=True)
    (args.output / "dataset.json").write_text(json.dumps(totals, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
