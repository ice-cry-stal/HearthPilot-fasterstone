"""Static AutoStone TCP server for mixed v6.2 and legacy checkpoints."""

import argparse
from collections import OrderedDict
import struct
import json
import math
from pathlib import Path
import sys

import numpy as np
import torch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import autostone_gpu_server as wire
from train_autostone import AutoConfig
from v62.eot_mask import mask_v62_eot_jsonl
from v62.encoder import V62Encoder, collate_steps
from v62.model import V62Config, V62RawPolicyModel
from v62.encoder_v2 import (V622Encoder, build_wire_lookup, collate_steps_v2,
                            encode_wire_batch_v2, estimate_wire_seq_len)
from v62.model_v2 import V622Config, V622Model
from v62.tokenizer import V62Tokenizer


def load_v62(path, tokenizer, heads=None):
    checkpoint = torch.load(path, map_location="cpu", weights_only=False)
    state = next((checkpoint[k] for k in ("model", "state_dict", "model_state_dict")
                  if k in checkpoint), checkpoint)
    config = checkpoint.get("config", checkpoint.get("cfg", checkpoint.get("model_config")))
    if config is None and "reader.card_queries" in state:
        vocab, width = state["reader.tok_emb.weight"].shape
        action_weight = state.get("numeric.action.proj.weight")
        if action_weight is None:
            action_weight = state["numeric.action.proj.0.weight"]
        categorical = action_weight.shape[1] == 26
        config = V622Config(vocab_size=vocab, d_model=width, n_heads=heads or max(1, width // 64),
                            categorical=categorical, version="v6.2.3" if categorical else "v6.2.2",
                            q_head="q_head.0.weight" in state,
                            n_card_tokens=len(state["reader.card_queries"]),
                            ptr_dim=state["ent_codes"].shape[1], max_entities=len(state["ent_codes"]),
                            max_refs=len(state["ref_codes"]) if "ref_codes" in state else 192,
                            ffn_dim=state["game_blocks.0.down.weight"].shape[1],
                            n_reader_layers=sum(k.startswith("reader.") and k.endswith(".qkv.weight") for k in state),
                            n_game_layers=sum(k.startswith("game_blocks.") and k.endswith(".qkv.weight") for k in state))
    if config is None:
        # Head count is absent from raw weights. Standard v6.2 uses 64-wide heads.
        vocab, width = state["tok_emb.weight"].shape
        modern = "ref_codes" in state
        suffix = "_codes" if modern else "_emb.weight"
        config = V62Config(version="v6.2.1" if modern else "v6.2.0",
                           ptr_dim=state["ref_codes"].shape[1] if modern else V62Config.ptr_dim,
                           vocab_size=vocab, d_model=width, n_heads=heads or max(1, width // 64),
                           n_layers=sum(k.endswith(".qkv.weight") for k in state),
                           ffn_dim=state["blocks.0.down.weight"].shape[1],
                           max_refs=len(state["ref" + suffix]), max_entities=len(state["ent" + suffix]))
    elif isinstance(config, dict):
        config = (V622Config if config.get("version") in ("v6.2.2", "v6.2.3") else V62Config)(**config)
    if config.version not in ("v6.2.0", "v6.2.1", "v6.2.2", "v6.2.3"):
        raise ValueError(f"Unsupported model version: {config.version}")
    tok = tokenizer or checkpoint.get("tokenizer", checkpoint.get("tokenizer_path"))
    if isinstance(tok, str) and tok.lstrip().startswith("{"):
        tok = json.loads(tok)
    if isinstance(tok, dict):
        tok = V62Tokenizer(**tok)
    elif isinstance(tok, (str, Path)):
        source = Path(tok)
        if not tokenizer and not source.is_absolute() and not source.is_file():
            source = Path(path).parent / source
        tok = V62Tokenizer.load(source)
    if not isinstance(tok, V62Tokenizer):
        raise ValueError("Provide --tokenizer for weights without a tokenizer")
    model = V622Model(config) if config.version in ("v6.2.2", "v6.2.3") else V62RawPolicyModel(config)
    model.load_state_dict(state)
    return model.eval(), tok


def _v62_row_key(model_id, opcode_is_val, row, max_events):
    # Wire fields have fixed dtypes and widths for a given model.
    n_ev = min(len(row["ev_src"]), max_events)
    start = len(row["ev_src"]) - n_ev
    header = struct.pack("<6I", len(row["tok_ids"]), len(row["deck"]), len(row["played"]),
                         n_ev, 0 if opcode_is_val else len(row["act_ids"]),
                         np.size(row.get("tok_comp_ids", ())))
    parts = [header]
    for name in ("dense", "tok_ids", "tok_zone", "tok_slot", "tok_attrs", "tok_comp_ids",
                 "tok_comp_roles", "deck", "deck_counts", "played", "played_counts"):
        if name in row:
            parts.append(np.asarray(row[name]).tobytes())
    for name in ("ev_src", "ev_tgt", "ev_meta", "ev_delta"):
        parts.append(np.asarray(row[name][start:]).tobytes())
    if not opcode_is_val:
        for name in ("act_ids", "act_info", "act_flags"):
            parts.append(np.asarray(row[name]).tobytes())
    return model_id, opcode_is_val, b"".join(parts)


class V62Cache:
    """Single inference thread owns mutations; bound retained key and output bytes."""
    def __init__(self, max_rows=16384, max_bytes=128 * 1024 * 1024):
        self.max_rows, self.max_bytes = max_rows, max_bytes
        self.entries = OrderedDict()
        self.bytes = self.hits = self.misses = self.dedupe_hits = 0

    def get(self, key):
        entry = self.entries.get(key)
        if entry is None:
            self.misses += 1
            return None
        self.hits += 1
        self.entries.move_to_end(key)
        return entry[0]

    def put(self, key, result):
        size = len(key[2]) + 4 + (result[1].nbytes if isinstance(result, tuple) else 0)
        if key in self.entries:
            self.bytes -= self.entries.pop(key)[1]
        if size > self.max_bytes or self.max_rows <= 0:
            return
        self.entries[key] = result, size
        self.bytes += size
        while len(self.entries) > self.max_rows or self.bytes > self.max_bytes:
            self.bytes -= self.entries.popitem(last=False)[1][1]

    def stats(self):
        return dict(hits=self.hits, misses=self.misses, dedupe_hits=self.dedupe_hits,
                    rows=len(self.entries), bytes=self.bytes)


def _in_range(row, size):
    for name in ("tok_ids", "tok_comp_ids", "deck", "played", "ev_src", "ev_tgt", "act_ids"):
        ids = np.asarray(row.get(name, ()))
        if ids.size and (ids.min() < 0 or ids.max() >= size):
            return False
    return True


class MixedWorker(wire.InferenceWorker):
    def __init__(self, args):
        self.encoders = {}
        self.value_models = {}
        self.v62_cache = (V62Cache(getattr(args, "v62_cache_rows", 16384))
                          if getattr(args, "v62_cache", True) else None)
        self.v62_limit = args.max_batch or 32
        self.v62_eot_mask = getattr(args, "v62_eot_mask", True)
        self.dtype = (torch.bfloat16 if args.bf16 and torch.device(args.device).type == "cuda"
                      else torch.float32)
        super().__init__(args.device, False, False)

    def cache_stats(self):
        return self.v62_cache.stats() if self.v62_cache is not None else {"enabled": False}

    def submit(self, loaded_slot, opcode, rows, *, policy_keys=None):
        batch_op = 3 if opcode == 1 and loaded_slot[0] in self.encoders else opcode
        return super().submit(loaded_slot, batch_op, rows, policy_keys=policy_keys)

    @staticmethod
    def _mask_v62_eot_row(row, eot_global_ids, eot_strip_ids):
        meta = row["ev_meta"]
        if not (len(meta) and meta[-1][0] == 6 and meta[-1][1] == 1):
            return row
        masked = wire.mask_eot_dead_features_row(
            row, version=3, strip_ids=eot_strip_ids, global_strip_ids=eot_global_ids)
        # Clear own-board attack-ready flags (stale after END_TURN) and turn-delta temporal slots.
        dense = masked["dense"].copy()
        dense[89:93] = 0.0
        masked["dense"] = dense
        zones = masked["tok_zone"]
        attrs = masked["tok_attrs"]
        own_board = [i for i, z in enumerate(zones) if z == 4]
        if own_board:
            attrs = attrs.copy()
            for i in own_board:
                attrs[i, 16] = 0.0
                attrs[i, 24] = 0.0
            masked["tok_attrs"] = attrs
        keep = wire.prev_turns_prefix_length(meta)
        masked["ev_src"] = masked["ev_src"][:keep]
        masked["ev_tgt"] = masked["ev_tgt"][:keep]
        masked["ev_meta"] = meta[:keep]
        masked["ev_delta"] = masked["ev_delta"][:keep]
        return masked

    def add_v62(self, slot, path, args):
        model, tok = load_v62(path, args.tokenizer, args.raw_heads)
        use_q = getattr(args, f"use_q_head{slot}", False)
        if use_q and (not isinstance(model, V622Model) or model.q_head is None):
            raise ValueError(f"--use-q-head{slot} requires a V622Model with a Q head")
        cards = list(dict.fromkeys(["", *sorted(tok.card_tokens), "UNKNOWN", "UNK", "HIDDEN", "?"]))
        vocab = {card: i for i, card in enumerate(cards)}
        eot_cfg = AutoConfig(mask_eot_dead_features=True, eot_mask_version=3)
        masks = wire.eot_mask_tag_ids(vocab, eot_cfg)
        self._register_v62(model, tok, cards, masks, use_q, getattr(args, f"policy_logit_scale{slot}", 1.0))
        if value_path := getattr(args, f"v62_value_ckpt{slot}", None):
            value, value_tok = load_v62(value_path, args.tokenizer, args.raw_heads)
            self._register_v62(value, value_tok, cards, masks, False, 1.0)
            self.value_models[model] = value
        # AutoConfig describes the C# wire widths, independent of the transformer.
        self.slots[slot] = (model, vocab, AutoConfig(), 0)

    def _register_v62(self, model, tok, cards, masks, use_q, scale):
        model.to(device=self.device, dtype=self.dtype)
        cfg = model.config
        limits = dict(max_refs=cfg.max_refs, max_entities=cfg.max_entities, max_seq_len=cfg.max_seq_len,
                      max_events=getattr(cfg, "max_events", 64))
        if isinstance(model, V622Model):
            model.build_card_cache(tok)
            encoder = V622Encoder(tok, cfg.n_card_tokens, categorical=cfg.categorical,
                                  canonical_hand_slot=cfg.canonical_hand_slot, **limits)
        else:
            encoder = V62Encoder(tok, **limits)
        eot_global_ids, eot_strip_ids = masks
        if scale <= 0:
            scale = 30.0 if (getattr(cfg, "dueling_advantage", False) and not use_q) else 1.0
        lookup = (build_wire_lookup(encoder, cards)
                  if isinstance(encoder, V622Encoder) and cfg.n_card_tokens == 1 else None)
        self.encoders[model] = encoder, cards, use_q, eot_global_ids, eot_strip_ids, float(scale), lookup

    @torch.inference_mode()
    def predict(self, model, vocab_size, cfg, opcode, rows, **kwargs):
        if model not in self.encoders:
            return super().predict(model, vocab_size, cfg, opcode, rows, **kwargs)
        if opcode not in (1, 2, 3):
            raise ValueError("Unsupported v6.2 opcode")
        # Only search-leaf EOT (opcode 2) switches models before cache lookup; 1/3 stay on policy.
        if opcode == 2:
            model = self.value_models.get(model, model)
        encoder, cards, use_q, eot_global_ids, eot_strip_ids, logit_scale, lookup = self.encoders[model]
        results = [None] * len(rows)
        cache = self.v62_cache
        unique, keys, destinations = [], [], []
        pending = {}
        for i, row in enumerate(rows):
            if opcode == 2:
                if self.v62_eot_mask:
                    row = self._mask_v62_eot_row(row, eot_global_ids, eot_strip_ids)
                row = dict(row, act_ids=[], act_info=[], act_flags=[])
            key = None
            if cache is not None:
                key = _v62_row_key(id(model), opcode == 2, row, encoder.max_events)
                if key in pending:
                    cache.dedupe_hits += 1
                    destinations[pending[key]].append(i)
                    continue
                results[i] = cache.get(key)
                if results[i] is not None:
                    continue
                pending[key] = len(unique)
            unique.append(row)
            keys.append(key)
            destinations.append([i])

        fast = lookup is not None and all(_in_range(r, len(cards)) for r in unique)
        if fast:
            order = sorted(range(len(unique)), key=lambda i: estimate_wire_seq_len(
                unique[i], encoder.max_events, encoder.max_seq_len))
        else:
            steps = [encoder.encode_wire_row(r, cards) for r in unique]
            order = sorted(range(len(unique)), key=lambda i: steps[i].value_pos)
        for start in range(0, len(order), self.v62_limit):
            indices = order[start:start + self.v62_limit]
            if fast:
                batch = encode_wire_batch_v2([unique[i] for i in indices], encoder, *lookup)
            else:
                group = [steps[i] for i in indices]
                batch = (collate_steps_v2(group, encoder.tokenizer, use_cache=True)
                         if isinstance(encoder, V622Encoder) else collate_steps(group))
            if self.device.type == "cuda":
                batch = {k: t.pin_memory() for k, t in batch.items()}
            batch = {k: t.to(self.device, dtype=self.dtype if t.is_floating_point() else t.dtype,
                             non_blocking=True) for k, t in batch.items()}
            if use_q:
                _, values, logits = model(batch, return_q=True)
            elif isinstance(model, V622Model):
                logits, values = model(batch, value_only=opcode == 2)
            else:
                logits, values = model(batch)
            values = values.float().cpu().numpy()
            if opcode != 2:
                logits = logits.float().cpu().numpy()
                if logit_scale != 1.0:
                    logits = logits * logit_scale
            for j, i in enumerate(indices):
                result = (values[j] if opcode == 2 else
                          (values[j], logits[j, :len(unique[i]["act_ids"])].copy()))
                for dst in destinations[i]:
                    results[dst] = result
        wire.validate_results(results, opcode != 2)
        if cache is not None:
            for key, dst in zip(keys, destinations):
                cache.put(key, results[dst[0]])
        return results


class MixedAutoServer(wire.AutoServer):
    def control(self, request):
        result = super().control(request)
        if request["op"] == "stats":
            result["v62_cache"] = self.worker.cache_stats()
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--device", default="cuda")
    parser.add_argument("--tokenizer", type=Path)
    parser.add_argument("--raw-heads", type=int, help="Attention heads for nonstandard raw weights")
    parser.add_argument("--bf16", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--eot-mask" "-version", type=int, default=3)
    parser.add_argument("--v62-eot-mask", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--v62-cache", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--v62-cache-rows", type=int, default=16384)
    parser.add_argument("--max-batch", type=int)
    parser.add_argument("--coalesce-ms", type=float, default=1.0)
    for slot in range(2):
        parser.add_argument(f"--v62-value-ckpt{slot}", type=Path)
        parser.add_argument(f"--use-q-head{slot}", action=argparse.BooleanOptionalAction, default=False)
        parser.add_argument(f"--policy-logit-scale{slot}", type=float, default=1.0)
        group = parser.add_mutually_exclusive_group()
        group.add_argument(f"--v62-ckpt{slot}", type=Path)
        group.add_argument(f"--legacy-ckpt{slot}", type=Path)
    args = parser.parse_args()
    if args.max_batch is not None and args.max_batch < 1:
        parser.error("--max-batch must be positive")
    if not math.isfinite(args.coalesce_ms) or args.coalesce_ms < 0:
        parser.error("--coalesce-ms must be finite and nonnegative")
    torch.set_num_threads(1)
    # The original queue reads process-wide limits. Mixed batches are split
    # again after length sorting so the v6.2 forward pass stays within its cap.
    wire.MAX_BATCH = args.max_batch or (256 if args.legacy_ckpt0 or args.legacy_ckpt1 else 32)
    wire.COALESCE_SEC = args.coalesce_ms / 1000
    worker = MixedWorker(args)
    try:
        for slot in range(2):
            if path := getattr(args, f"v62_ckpt{slot}"):
                worker.add_v62(slot, path, args)
            elif path := getattr(args, f"legacy_ckpt{slot}"):
                if getattr(args, f"use_q_head{slot}"):
                    parser.error(f"--use-q-head{slot} requires --v62-ckpt{slot}")
                worker.reload(slot, str(path), eot_mask_version=args.eot_mask_version)
        if not worker.slots:
            parser.error("Specify at least one checkpoint")
        with MixedAutoServer(("127.0.0.1", args.port), worker, static_weights=True) as server:
            print(f"READY {server.server_address[1]}", flush=True)
            server.serve_forever()
    finally:
        worker.close()


if __name__ == "__main__":
    main()
