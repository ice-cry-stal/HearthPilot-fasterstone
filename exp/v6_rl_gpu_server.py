"""Serve StonePPO checkpoints over a framed localhost RPC protocol."""

import argparse
from concurrent.futures import Future
import json
from queue import Empty, Queue
import socket
from socketserver import BaseRequestHandler, ThreadingTCPServer
import struct
from threading import Lock, Thread
from time import perf_counter


FRAME = struct.Struct("!I")
MAX_FRAME = 64 * 1024 * 1024
MAX_BATCH = 64
COALESCE_SEC = 0.0015


def recv_frame(stream):
    header = stream.read(FRAME.size)
    if not header:
        return None
    (size,) = FRAME.unpack(header)
    if not 0 < size <= MAX_FRAME:
        raise ValueError(f"Invalid RPC payload size: {size}")
    payload = stream.read(size)
    if len(payload) != size:
        raise EOFError("Truncated RPC payload")
    return json.loads(payload.decode("utf-8"))


def send_frame(sock, message):
    payload = json.dumps(message, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(payload) > MAX_FRAME:
        raise ValueError("RPC payload exceeds frame limit")
    sock.sendall(FRAME.pack(len(payload)) + payload)


def rpc(port, message):
    with socket.create_connection(("127.0.0.1", port), timeout=120) as sock, sock.makefile("rb") as stream:
        send_frame(sock, message)
        response = recv_frame(stream)
    if response is None or "error" in response:
        raise RuntimeError(f"StonePPO GPU RPC {message['op']} failed: {response}")
    return response


class Slot:
    def __init__(self, device, bf16):
        self.device, self.bf16 = device, bf16
        self.model = None
        self.requests = Queue()
        self.worker = Thread(target=self.run, name="stoneppo-inference")
        self.worker.start()

    def submit(self, request):
        future = Future()
        self.requests.put((request, future))
        return future

    def run(self):
        pending = None
        while True:
            request, future = pending or self.requests.get()
            pending = None
            if request is None:
                break
            batch = [(request, future)]
            op = request["op"]
            if op == "eval":
                deadline = perf_counter() + COALESCE_SEC
                while len(batch) < MAX_BATCH:
                    try:
                        item = self.requests.get(timeout=max(0, deadline - perf_counter()))
                    except Empty:
                        break
                    if item[0] is None or item[0]["op"] != "eval":
                        pending = item
                        break
                    batch.append(item)
            try:
                if op == "reload":
                    results = [self.reload(request["ckpt"])]
                elif op == "eval_values":
                    samples = request["samples"]
                    values, _ = self.evaluate(samples, None) if samples else ([], None)
                    results = [{"values": values}]
                else:
                    samples = [row["sample"] for row, _ in batch]
                    actions = [row["actions"] for row, _ in batch]
                    values, logits = self.evaluate(samples, actions if any(actions) else None)
                    results = [{"v": value, "logits": logits[i][:len(actions[i])] if actions[i] else []}
                               for i, value in enumerate(values)]
                for (_, future), result in zip(batch, results):
                    future.set_result(result)
            except Exception as error:
                for _, future in batch:
                    future.set_exception(error)

    def reload(self, path):
        import torch
        from train_v7_ppo import Architecture, V7StoneNet, parameter_count

        checkpoint = torch.load(path, map_location="cpu", weights_only=True)
        vocab = checkpoint["vocab"]
        model = V7StoneNet(len(vocab), Architecture(**checkpoint["architecture"]))
        model.load_state_dict(checkpoint["model"])
        self.model = model.to(self.device).eval()
        self.vocab, self.hero_ids = vocab, set(checkpoint.get("hero_ids", []))
        return {"ok": True, "params": parameter_count(model)}

    def evaluate(self, samples, actions):
        import torch
        from train_v7_ppo import forward_model, pack

        if self.model is None:
            raise ValueError("No checkpoint loaded in this slot")
        with torch.inference_mode():
            inputs = pack(samples, actions, self.vocab, self.hero_ids, self.device)
            values, logits = forward_model(self.model, inputs, self.bf16)
            return values.tolist(), logits.tolist() if logits is not None else None


class Handler(BaseRequestHandler):
    def handle(self):
        self.request.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        with self.request.makefile("rb") as stream:
            while True:
                try:
                    message = recv_frame(stream)
                except (ValueError, EOFError, struct.error):
                    return
                except OSError:
                    return
                if message is None:
                    return
                if isinstance(message, dict) and message.get("op") == "shutdown":
                    try:
                        send_frame(self.request, {"ok": True})
                    finally:
                        self.server.shutdown()
                    return
                try:
                    response = self.server.submit(message).result()
                except Exception as error:
                    response = {"error": f"{type(error).__name__}: {error}"}
                try:
                    send_frame(self.request, response)
                except (OSError, ValueError):
                    return


class GpuServer(ThreadingTCPServer):
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, port, device, bf16):
        self.device, self.bf16 = device, bf16
        self.lock = Lock()
        self.slots = {}
        self.closing = False
        super().__init__(("127.0.0.1", port), Handler)

    def submit(self, message):
        op = message["op"]
        number = message["slot"]
        if op not in ("reload", "eval", "eval_values") or type(number) is not int or number < 0:
            raise ValueError("Expected a known op and a nonnegative integer slot")
        with self.lock:
            if self.closing:
                raise RuntimeError("GPU server is shutting down")
            slot = self.slots.get(number)
            if slot is None:
                if op != "reload":
                    raise ValueError(f"No checkpoint loaded in slot {number}")
                slot = self.slots[number] = Slot(self.device, self.bf16)
            return slot.submit(message)

    def server_close(self):
        with self.lock:
            self.closing = True
            slots = list(self.slots.values())
            for slot in slots:
                slot.requests.put((None, None))
        super().server_close()
        for slot in slots:
            slot.worker.join()


def main():
    import torch

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--ckpt0")
    parser.add_argument("--bf16", action="store_true")
    args = parser.parse_args()
    if not torch.cuda.is_available():
        parser.error("A CUDA device is required")
    with GpuServer(args.port, torch.device("cuda"), args.bf16) as server:
        if args.ckpt0:
            server.submit({"op": "reload", "slot": 0, "ckpt": args.ckpt0}).result()
        print(f"READY {server.server_address[1]}", flush=True)
        server.serve_forever(poll_interval=0.05)


if __name__ == "__main__":
    main()
