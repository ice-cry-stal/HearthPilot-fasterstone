"""Exchange one JSON object per line with an external decision provider."""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path


def _resolve_executable(exe, platform=None, cwd=None):
    """Resolve provider executables relative to their working directory."""
    plat = platform or sys.platform
    normalized = exe.replace("\\", "/")
    name = normalized.rsplit("/", 1)[-1].lower()
    if re.fullmatch(r"python(?:\d+(?:\.\d+)*)?(?:\.exe)?", name):
        candidate = Path(exe if plat == "win32" else normalized)
        if cwd is not None:
            candidate = Path(cwd) / candidate
        # Preserve a venv's Python symlink so Python can locate pyvenv.cfg.
        return os.path.abspath(candidate) if candidate.is_file() else sys.executable
    if cwd is not None and "/" in normalized:
        candidate = Path(cwd) / (exe if plat == "win32" else normalized)
        # A Windows dotnet shim should still resolve to native dotnet on Unix.
        if candidate.is_file() and (plat == "win32" or name != "dotnet.exe"):
            return str(candidate.resolve())
    if plat == "win32":
        if Path(exe).exists():
            return exe
        if name in ("dotnet", "dotnet.exe") or normalized.startswith("%") or "/" in normalized:
            roots = [Path.home() / ".dotnet"]
            if root := os.environ.get("DOTNET_ROOT"):
                roots.insert(0, Path(root))
            for root in roots:
                candidate = root / "dotnet.exe"
                if candidate.exists():
                    return str(candidate)
            found = shutil.which("dotnet")
            if found:
                return str(found)
        return exe
    if name == "dotnet.exe" or (name == "dotnet" and not Path(normalized).exists()):
        found = shutil.which("dotnet")
        if found:
            return found
        for candidate in (
            Path("/usr/local/share/dotnet/dotnet"),
            Path("/opt/homebrew/bin/dotnet"),
            Path("/opt/homebrew/opt/dotnet/libexec/dotnet"),
            Path.home() / ".dotnet" / "dotnet",
        ):
            if candidate.exists():
                return str(candidate)
        return "dotnet"
    return normalized


def extract_winrate(resp):
    resp = resp or {}
    return {
        "winProb": resp.get("winProb"),
        "neuralWinProb": resp.get("neuralWinProb"),
        "logit": resp.get("logit") if "logit" in resp else resp.get("neuralLogit"),
        "source": resp.get("source") or resp.get("type"),
        "candidates": [
            {
                "step": c.get("step"),
                "score": c.get("score"),
                "delta": c.get("delta"),
                "winProb": c.get("winProb"),
                "winrateDelta": c.get("winrateDelta"),
            }
            for c in (resp.get("candidates") or [])
        ],
    }


class DecisionClient:
    _STOP_TIMEOUT = 3

    def __init__(self, config, app_dir):
        self.model = config["model"]
        cwd_raw = os.path.expandvars(config["backend_cwd"])
        if sys.platform != "win32":
            cwd_raw = cwd_raw.replace("\\", "/")
        self.cwd = (app_dir / cwd_raw).resolve()
        args = config["backend_command"]
        if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
            raise ValueError("backend_command must be an array of strings")
        self.command = []
        for idx, arg in enumerate(args):
            for key in ("decks", "model", "blend", "floor"):
                if key in config:
                    arg = arg.replace("{" + key + "}", str(config[key]))
            expanded = os.path.expandvars(arg)
            if idx == 0:
                expanded = _resolve_executable(expanded, cwd=self.cwd)
            self.command.append(expanded)
        self.ready_info = {}
        self.proc = None
        self.lock = threading.Lock()
        self._process_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._stop_lock = threading.Lock()
        self._stopping = threading.Event()
        self.stderr = None

    @property
    def supports_winrate(self):
        return bool(self.ready_info.get("supportsWinrate"))

    def advise(self, payload):
        return self.request({**payload, "type": "advise"})

    def choose(self, payload):
        return self.request({**payload, "type": "choose"})

    def mulligan(self, payload):
        return self.request({**payload, "type": "mulligan"})

    def predict_winrate(self, payload):
        return self.request({**payload, "type": "winrate"})

    def start(self):
        with self.lock:
            self._start()

    def _start(self):
        self._close_process()
        self.ready_info = {}
        if not self.command:
            raise RuntimeError("backend_command is missing from config.json")
        self.stderr = tempfile.TemporaryFile(mode="w+b")
        try:
            with self._process_lock:
                if self._stopping.is_set():
                    raise RuntimeError("Decision provider is stopping")
                self.proc = subprocess.Popen(
                    self.command, cwd=self.cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=self.stderr, text=True, encoding="utf-8", bufsize=1,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            line = self.proc.stdout.readline()
            if not line:
                self.stderr.seek(0, os.SEEK_END)
                self.stderr.seek(max(0, self.stderr.tell() - 4096))
                message = self.stderr.read().decode("utf-8", errors="replace")
                raise RuntimeError(f"Decision provider did not start: {message.strip()}")
            info = json.loads(line)
            if not isinstance(info, dict) or info.get("status") != "ready":
                raise RuntimeError("Decision provider did not send its ready message")
            self.ready_info = info
        except Exception:
            self._close_process()
            raise

    def request(self, payload):
        with self.lock:
            if self.proc is None or self.proc.poll() is not None:
                self._start()
            with self._write_lock:
                if self._stopping.is_set():
                    raise RuntimeError("Decision provider is stopping")
                self.proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                self.proc.stdin.flush()
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError("Decision provider exited without a response")
            return json.loads(line)

    def stop(self):
        with self._stop_lock:
            with self._process_lock:
                self._stopping.set()
                proc = self.proc
            try:
                # Closing stdin and, if needed, killing the process must happen
                # before taking the request lock: readline may be waiting on us.
                if proc is not None and proc.poll() is None:
                    if self._write_lock.acquire(timeout=self._STOP_TIMEOUT):
                        try:
                            proc.stdin.close()
                        except OSError:
                            pass
                        finally:
                            self._write_lock.release()
                        try:
                            proc.wait(timeout=self._STOP_TIMEOUT)
                        except subprocess.TimeoutExpired:
                            pass
                    if proc.poll() is None:
                        proc.kill()
                with self.lock:
                    self._close_process()
            finally:
                self._stopping.clear()

    def _close_process(self):
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.kill()
            self.proc.wait()
            self.proc.stdin.close()
            self.proc.stdout.close()
            self.proc = None
        if self.stderr is not None:
            self.stderr.close()
            self.stderr = None
