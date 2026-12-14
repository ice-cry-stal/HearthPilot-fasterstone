import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from client.decision_client import DecisionClient, _resolve_executable, extract_winrate


class DecisionClientTests(unittest.TestCase):
    def test_winrate_support_uses_ready_message(self):
        client = DecisionClient({"model": "", "backend_cwd": ".", "backend_command": []}, Path("."))
        self.assertFalse(client.supports_winrate)
        client.ready_info["supportsWinrate"] = False
        self.assertFalse(client.supports_winrate)
        client.ready_info["supportsWinrate"] = True
        self.assertTrue(client.supports_winrate)

    def test_typed_requests_override_type_without_mutating_payload(self):
        client = DecisionClient({"model": "", "backend_cwd": ".", "backend_command": []}, Path("."))
        client.request = Mock()
        payload = {"type": "original", "turn": 5}
        methods = {
            "advise": client.advise, "choose": client.choose,
            "mulligan": client.mulligan, "winrate": client.predict_winrate,
        }
        for kind, method in methods.items():
            with self.subTest(kind=kind):
                self.assertIs(client.request.return_value, method(payload))
                client.request.assert_called_with({"type": kind, "turn": 5})
                self.assertEqual({"type": "original", "turn": 5}, payload)

    def test_extract_full_winrate(self):
        candidate = {
            "step": {"type": "END_TURN"}, "score": 42.0, "delta": -14.2,
            "winProb": 0.36, "winrateDelta": -0.033,
        }
        resp = {
            "type": "advise", "source": "model", "winProb": 0.393,
            "neuralWinProb": 0.38, "logit": None, "neuralLogit": -0.49,
            "candidates": [{**candidate, "ignored": True}],
        }
        self.assertEqual({
            "winProb": 0.393, "neuralWinProb": 0.38, "logit": None,
            "source": "model", "candidates": [candidate],
        }, extract_winrate(resp))
        del resp["logit"]
        self.assertEqual(-0.49, extract_winrate(resp)["logit"])

    def test_extract_legacy_or_empty_winrate(self):
        empty = {"winProb": None, "neuralWinProb": None, "logit": None, "source": None, "candidates": []}
        for resp in (None, {}, {"candidates": None}):
            self.assertEqual(empty, extract_winrate(resp))
        step = {"type": "END_TURN"}
        self.assertEqual({
            **empty, "source": "advise", "candidates": [
                {"step": step, "score": 10, "delta": 0, "winProb": None, "winrateDelta": None},
            ],
        }, extract_winrate({"type": "advise", "candidates": [{"step": step, "score": 10, "delta": 0}]}))

    def test_windows_dotnet_resolution_prefers_root_then_home_then_path(self):
        missing = "C:/nonexistent/dotnet.exe"
        home = Path("C:/mock-home")
        root = Path("C:/mock-root")
        home_exe = home / ".dotnet" / "dotnet.exe"
        root_exe = root / "dotnet.exe"
        path_exe = "C:/mock-path/dotnet.exe"
        existing = {home_exe, root_exe}
        with patch("client.decision_client.Path.home", return_value=home), \
                patch.dict("client.decision_client.os.environ", {"DOTNET_ROOT": str(root)}), \
                patch("client.decision_client.Path.exists", autospec=True, side_effect=existing.__contains__), \
                patch("client.decision_client.shutil.which", return_value=path_exe) as which:
            self.assertEqual(str(root_exe), _resolve_executable(missing, platform="win32"))
            self.assertEqual(str(root_exe), _resolve_executable("%USERPROFILE%/dotnet.exe", platform="win32"))
            self.assertEqual(str(home_exe), _resolve_executable(str(home_exe), platform="win32"))
            existing.remove(root_exe)
            self.assertEqual(str(home_exe), _resolve_executable(missing, platform="win32"))
            which.assert_not_called()
            existing.remove(home_exe)
            self.assertEqual(path_exe, _resolve_executable(missing, platform="win32"))
            which.assert_called_once_with("dotnet")
            which.return_value = None
            self.assertEqual(missing, _resolve_executable(missing, platform="win32"))

    def test_provider_runs_without_training_checkout(self):
        script = """
import json, sys
from pathlib import Path
print(json.dumps({"status": "ready", "model": sys.argv[1]}), flush=True)
for line in sys.stdin:
    request = json.loads(line)
    print(json.dumps({"ok": True, "type": request["type"], "cwd": Path.cwd().name}), flush=True)
"""
        with tempfile.TemporaryDirectory() as base:
            app = Path(base)
            (app / "provider").mkdir()
            config = {
                "decks": "standard-decks-top50.json",
                "model": "combo:0.5*a|0.5*b",
                "blend": .6,
                "floor": .15,
                "backend_cwd": "provider",
                "backend_command": [sys.executable, "-c", script, "{model}", "decks={decks}"],
            }
            client = DecisionClient(config, app)
            try:
                self.assertIn("decks=standard-decks-top50.json", client.command)
                result = client.request({"type": "advise"})
                self.assertEqual("combo:0.5*a|0.5*b", client.ready_info["model"])
                self.assertEqual({"ok": True, "type": "advise", "cwd": "provider"}, result)
            finally:
                client.stop()

    def test_python_resolves_relative_to_backend_cwd(self):
        with tempfile.TemporaryDirectory() as base:
            cwd = Path(base) / "exp"
            cwd.mkdir()
            python = Path(base) / ".venv" / "bin" / "python"
            python.parent.mkdir(parents=True)
            python.touch()
            for platform in ("linux", "win32"):
                with self.subTest(platform=platform):
                    self.assertEqual(str(python), _resolve_executable("../.venv/bin/python", platform, cwd))

    def test_missing_python_uses_current_interpreter(self):
        with patch("client.decision_client.shutil.which", return_value="C:/path/dotnet.exe") as which:
            for path in ("../missing/bin/python", "/not-present/bin/python3.12", "python", "python3", "python.exe"):
                with self.subTest(path=path):
                    self.assertEqual(sys.executable, _resolve_executable(path, "win32"))
            which.assert_not_called()

    def test_stop_unblocks_in_flight_request(self):
        script = """
import json, sys, time
print(json.dumps({"status": "ready"}), flush=True)
sys.stdin.readline()
print("received", file=sys.stderr, flush=True)
sys.stdin.read()
time.sleep(60)
"""
        with tempfile.TemporaryDirectory() as base:
            client = DecisionClient({"model": "", "backend_cwd": ".", "backend_command":
                                     [sys.executable, "-c", script]}, Path(base))
            client._STOP_TIMEOUT = 0.2
            client.start()
            proc = client.proc
            failures = []

            def request():
                try:
                    client.request({"type": "ping"})
                except RuntimeError as error:
                    failures.append(str(error))

            wrote = threading.Event()
            stdin = proc.stdin
            instrumented_stdin = Mock(wraps=stdin)

            def flush():
                stdin.flush()
                wrote.set()

            instrumented_stdin.flush.side_effect = flush
            with patch.object(proc, "stdin", instrumented_stdin):
                thread = threading.Thread(target=request, daemon=True)
                thread.start()
                try:
                    self.assertTrue(wrote.wait(5))
                finally:
                    client.stop()
                thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
            self.assertIsNotNone(proc.poll())
            self.assertEqual(["Decision provider exited without a response"], failures)
