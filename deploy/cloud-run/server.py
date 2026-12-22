"""Expose the local HearthPilot advisor over HTTP for a single Cloud Run instance."""

import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
import os
from pathlib import Path
import signal
import sys

from fastapi import FastAPI, HTTPException
import uvicorn


APP = Path(__file__).resolve().parent
CHECKPOINT = "hearthpilot-g12c2.pt"
CHECKSUM = "b577a22125df8bdd582575b5af383dd59bee7a1b5c4bdc362599fc34a386fb7c"
DECKS = "exp/decks-all.json"


def load_checkpoint(path):
    if not path.is_file():
        raise RuntimeError(f"HearthPilot checkpoint not found: {path}")
    with path.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != CHECKSUM:
            raise RuntimeError("HearthPilot checkpoint SHA-256 mismatch")


class Advisor:
    def __init__(self, checkpoint):
        self.checkpoint = checkpoint
        self.process = None
        self.lock = asyncio.Lock()

    async def read(self, timeout):
        line = await asyncio.wait_for(self.process.stdout.readline(), timeout)
        if not line:
            raise BrokenPipeError("HearthPilot advisor exited before responding")
        return json.loads(line)

    async def start(self):
        await self.stop()
        self.process = await asyncio.create_subprocess_exec(
            sys.executable, str(APP / "exp/autostone_advisor_bridge.py"),
            "--ckpt", str(self.checkpoint), "--worker", str(APP / "worker/Experiment.dll"),
            "--decks", str(APP / DECKS),
            "--device", "cpu", "--ev-rerank-top", "4", "--ev-prior-lambda", "0.002",
            cwd=APP / "exp", stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            limit=4 * 1024 * 1024, start_new_session=True,
        )
        try:
            if (await self.read(90)).get("status") != "ready":
                raise RuntimeError("HearthPilot advisor did not report ready")
        except (Exception, asyncio.CancelledError):
            await self.stop()
            raise

    async def stop(self):
        process, self.process = self.process, None
        if process is None or process.returncode is not None:
            return
        try:
            process.terminate()
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(process.wait(), 4)
        except TimeoutError:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await process.wait()

    async def respond(self, snapshot):
        message = json.dumps(snapshot, allow_nan=False).encode() + b"\n"
        async with self.lock:
            try:
                if self.process is None or self.process.returncode is not None:
                    await self.start()
                self.process.stdin.write(message)
                await asyncio.wait_for(self.process.stdin.drain(), 5)
                return await self.read(20)
            except (Exception, asyncio.CancelledError):
                await self.stop()
                raise


@asynccontextmanager
async def lifespan(app):
    checkpoint = APP / CHECKPOINT
    await asyncio.to_thread(load_checkpoint, checkpoint)
    advisor = Advisor(checkpoint)
    await advisor.start()
    app.state.advisor = advisor
    try:
        yield
    finally:
        await advisor.stop()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/healthz")
async def health():
    return {"ok": True}


@app.post("/decision")
async def decision(snapshot: dict):
    if snapshot.get("type", "advise") not in ("advise", "choose", "mulligan", "winrate", "ping"):
        raise HTTPException(400, "Unknown HearthPilot request type")
    try:
        return await app.state.advisor.respond(snapshot)
    except TimeoutError as error:
        raise HTTPException(504, "HearthPilot advisor timed out") from error
    except (OSError, ValueError) as error:
        raise HTTPException(502, "HearthPilot advisor unavailable") from error


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
