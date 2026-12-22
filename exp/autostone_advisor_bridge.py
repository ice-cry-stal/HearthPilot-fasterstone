"""Serve an AutoStone checkpoint and relay the advisor worker's JSON lines."""

import argparse
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
from threading import Event, Thread


def resolve_dotnet():
    binary = "dotnet.exe" if sys.platform == "win32" else "dotnet"
    candidates = [
        Path.home() / ".dotnet" / binary,
        Path("/usr/local/share/dotnet/dotnet"),
        Path("/opt/homebrew/bin/dotnet"),
    ]
    if root := os.environ.get("DOTNET_ROOT"):
        candidates.insert(0, Path(root) / binary)
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate.resolve())
    if found := shutil.which("dotnet"):
        return found
    raise FileNotFoundError("dotnet not found. Set DOTNET_ROOT or install dotnet.")


def choose_device(requested, torch):
    if requested != "auto":
        return requested
    if torch.cuda.is_available():
        return "cuda"
    mps = getattr(torch.backends, "mps", None)
    if mps is not None and mps.is_available():
        try:
            torch.ones(1, device="mps").add_(1)
            torch.mps.synchronize()
            return "mps"
        except (RuntimeError, NotImplementedError):
            pass
    return "cpu"


def enable_windows_child_cleanup():
    import ctypes
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
            ("flags", wintypes.DWORD), ("min_working_set", ctypes.c_size_t),
            ("max_working_set", ctypes.c_size_t), ("active_process_limit", wintypes.DWORD),
            ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD),
            ("scheduling", wintypes.DWORD),
        ]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("basic", BasicLimits), ("io_counters", ctypes.c_uint64 * 6),
            ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
            ("peak_process_memory", ctypes.c_size_t), ("peak_job_memory", ctypes.c_size_t),
        ]

    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    api.CreateJobObjectW.restype = wintypes.HANDLE
    api.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    api.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    api.GetCurrentProcess.restype = wintypes.HANDLE
    api.CloseHandle.argtypes = (wintypes.HANDLE,)
    job = api.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    limits = ExtendedLimits()
    limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if (not api.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
            or not api.AssignProcessToJobObject(job, api.GetCurrentProcess())):
        error = ctypes.get_last_error()
        api.CloseHandle(job)
        raise ctypes.WinError(error)
    # The OS closes this non-inheritable handle on bridge exit. Joining before
    # Popen puts the child in the job from creation, including on TerminateProcess.


def relay(command, cwd, stop, port):
    with subprocess.Popen(command, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as child:
        def forward_requests():
            try:
                with child.stdin:
                    # Avoid a buffered read on sys.stdin in a daemon thread during interpreter shutdown.
                    while data := os.read(sys.stdin.fileno(), 65536):
                        child.stdin.write(data)
                        child.stdin.flush()
            except (OSError, ValueError):
                pass

        def forward_output(source, destination):
            try:
                while data := source.read1(65536):
                    destination.write(data)
                    destination.flush()
            except (OSError, ValueError):
                stop.set()

        readers = [
            Thread(target=forward_output, args=(child.stdout, sys.stdout.buffer), daemon=True),
            Thread(target=forward_output, args=(child.stderr, sys.stderr.buffer), daemon=True),
        ]
        try:
            print(f"AutoStone bridge port={port} worker_pid={child.pid}", file=sys.stderr, flush=True)
            for reader in readers:
                reader.start()
            Thread(target=forward_requests, daemon=True).start()
            while child.poll() is None and not stop.wait(0.05):
                pass
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
            for reader in readers:
                if reader.ident is not None:
                    reader.join()
        return 0 if stop.is_set() else child.returncode


def main():
    exp_dir = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ckpt", type=Path, required=True)
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--decks", type=Path, default=exp_dir / "standard-decks-v3722.json")
    parser.add_argument("--label", default="HearthPilot")
    parser.add_argument("--device", choices=("auto", "cuda", "mps", "cpu"), default="auto")
    parser.add_argument("--bf16", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--rollout-k", type=int, default=16)
    parser.add_argument("--gumbel-m", type=int, default=8)
    parser.add_argument("--lethal-k", type=int, default=64)
    parser.add_argument("--q-agg", default="world2max")
    parser.add_argument("--eot-eval", default="delta")
    parser.add_argument("--q-norm", default="minmax")
    parser.add_argument("--delta-v-beta", type=float, default=0.0)
    parser.add_argument("--lethal-ms", type=int, default=15)
    parser.add_argument("--mull-draws", type=int, default=16)
    parser.add_argument("--two-layer", type=int, default=None)
    parser.add_argument("--root-dedupe-pos", type=int, default=None)
    parser.add_argument("--anti-optimism", type=int, default=None)
    parser.add_argument("--exact-lethal", type=int, default=None)
    parser.add_argument("--ev-prior-lambda", type=float, default=None,
                        help="Weight of the policy prior in EV search.")
    parser.add_argument("--ev-rerank-top", type=int, default=None)
    parser.add_argument("--ev-worlds", type=int, default=None)
    parser.add_argument("--ev-rerank-rollout", type=int, choices=(0, 1), default=None)
    parser.add_argument("--end-turn-completion", type=int, choices=(0, 1), default=None)
    parser.add_argument("--deck-plans", type=str, default="")
    args = parser.parse_args()
    ckpt, dll = args.ckpt.resolve(), args.worker.resolve()
    deck_plans = (exp_dir / args.deck_plans).resolve() if args.deck_plans else None
    for path in (ckpt, dll, deck_plans):
        if path is not None and not path.is_file():
            parser.error(f"file not found: {path}")
    dotnet = resolve_dotnet()
    stop = Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    if sys.platform == "win32":
        enable_windows_child_cleanup()

    from autostone_gpu_server import AutoServer, InferenceWorker, torch

    device = choose_device(args.device, torch)
    if device == "cpu":
        torch.set_num_threads(int(os.environ.get("HEARTHPILOT_CPU_THREADS", "1")))
    bf16 = device == "cuda" if args.bf16 is None else args.bf16
    worker = InferenceWorker(device, bf16, compile_model=False)
    try:
        worker.reload(0, ckpt)
        if stop.is_set():
            return 0
        with AutoServer(("127.0.0.1", 0), worker) as server:
            port = server.server_address[1]
            listener = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            listener.start()
            try:
                settings = ("label", "rollout_k", "gumbel_m", "lethal_k", "q_agg", "eot_eval", "q_norm",
                            "delta_v_beta", "lethal_ms", "mull_draws")
                command = [dotnet, str(dll), "autostone-advisor-serve", f"model=gpu:127.0.0.1:{port}/0",
                           f"decks={args.decks.resolve()}", *(f"{key}={getattr(args, key)}" for key in settings)]
                optional_settings = ("two_layer", "root_dedupe_pos", "anti_optimism", "exact_lethal",
                                     "ev_prior_lambda", "ev_rerank_top", "ev_worlds", "ev_rerank_rollout", "end_turn_completion")
                for key in optional_settings:
                    value = getattr(args, key)
                    if value is not None:
                        command.append(f"{key}={value}")
                if deck_plans is not None:
                    command.append(f"deck_plans={deck_plans}")
                return relay(command, exp_dir, stop, port)
            finally:
                server.shutdown()
                listener.join()
    finally:
        worker.close()


if __name__ == "__main__":
    sys.exit(main())
