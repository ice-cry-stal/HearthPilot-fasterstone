"""JSONL counterpart of MixedWorker's v3 wire mask."""

import sys
from pathlib import Path

import numpy as np

exp_dir = str(Path(__file__).resolve().parents[1])
if exp_dir not in sys.path:
    sys.path.insert(0, exp_dir)

from autostone_gpu_server import prev_turns_prefix_length
from train_autostone import EOT_DEAD_TURN_TAGS, GLOBAL_DEAD_COUNTER_TAGS_V3


EOT_STRIP_TAGS_V3 = frozenset((*GLOBAL_DEAD_COUNTER_TAGS_V3, *EOT_DEAD_TURN_TAGS))


def mask_v62_eot_jsonl(game, sample):
    seat = sample["Seat"]
    end = sample.get("EventCursor", 0)
    state = sample["State"]
    key = f"EventsSeat{seat}"
    # AutoEventLog.Recent limits history before the server strips the current turn.
    recent = game[key][max(0, end - 256):end]
    if not (recent and recent[-1]["EventType"] == 6 and recent[-1]["IsOwn"] == 1):
        return game, dict(Seat=seat, EventCursor=end, State=state, Actions=[])

    dense = list(state["Dense128"])
    dense[76] = dense[107] = 0.0
    dense[89:93] = [0.0] * 4
    tokens = []
    for token in state["Tokens"]:
        zone = token["Zone"]
        if zone in (6, 7) and token["CardId"] in EOT_STRIP_TAGS_V3:
            continue
        masked = token.copy()
        if zone in (3, 6, 7):
            masked["Slot"] = 0
        attrs = token["Attrs"]
        if zone == 1:
            indices = (11,)
        elif zone == 3:
            indices = (2, 9)
        elif zone == 4:
            indices = (16, 24)
        elif zone == 6 and attrs[0] > 0.5 and attrs[3] != 1:
            indices = (9,)
        else:
            indices = ()
        if indices:
            masked["Attrs"] = list(attrs)
            for index in indices:
                masked["Attrs"][index] = 0.0
        tokens.append(masked)

    meta = np.array([[e["EventType"], e["IsOwn"], e["TargetSide"], e["TurnStep"], e["Turn"]]
                     for e in recent], dtype=np.int32)
    keep = prev_turns_prefix_length(meta)
    masked_state = dict(state, Dense128=dense, Tokens=tokens)
    return {key: recent[:keep]}, dict(Seat=seat, EventCursor=keep, State=masked_state, Actions=[])
