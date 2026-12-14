"""Track Hearthstone menu scenes, matchmaking state, and deck list from official client logs."""
from __future__ import annotations

import base64
import re
import time
from pathlib import Path

RE_SCENE_LOADED = re.compile(r"LoadingScreen\.OnSceneLoaded\(\)\s*-\s*prevMode=(\w+)\s+currMode=(\w+)")
RE_SCENE_PRE_UNLOAD = re.compile(r"LoadingScreen\.OnScenePreUnload\(\)\s*-\s*prevMode=(\w+)\s+nextMode=(\w+)")
RE_FIND_GAME_STATE = re.compile(r"GameMgr\.ChangeFindGameState\(\)\s*-\s*state:\s*(\w+)")
RE_GAMEPLAY_AWAKE = re.compile(r"Gameplay\.Awake\(\)\s*-\s*CurrentMode=(\w+)")
RE_DECK_HEADER = re.compile(r"(?:^|\s)###\s+(.+?)\s*$")
RE_DECK_CODE = re.compile(r"(?:^|\s)(AAE[A-Za-z0-9+/=]{16,})\s*$")

DECKSTRING_FORMATS = {
    1: "WILD",
    2: "STANDARD",
    3: "CLASSIC",
    4: "TWIST",
}


def decode_deckstring_format(code: str) -> str | None:
    """Decode Hearthstone deckstring header byte: 1=WILD, 2=STANDARD, 3=CLASSIC, 4=TWIST."""
    try:
        raw = base64.b64decode(code, validate=True)
    except Exception:
        return None
    if len(raw) >= 3 and raw[0] == 0 and raw[1] == 1:
        return DECKSTRING_FORMATS.get(raw[2])
    return None

QUEUING_STATES = frozenset({
    "CLIENT_STARTED",
    "BNET_QUEUE_DELAYED",
    "BNET_QUEUE_UPDATED",
    "SERVER_GAME_CONNECTING",
    "SERVER_GAME_STARTED",
})


class MenuLogTracker:
    """Incrementally tails LoadingScreen.log, GameNetLogger.log, Hearthstone.log, and Decks.log."""

    def __init__(self):
        self.session_dir: Path | None = None
        self._offsets: dict[str, int] = {}
        self.reset()

    def reset(self):
        self._offsets = {}
        self.scene = ""
        self.prev_scene = ""
        self.scene_changed_at = 0.0
        self.has_loading_screen_log = False
        self.has_decks_log = False
        self.transitioning_to_gameplay = False
        self.find_game_state = "INVALID"
        self.decks: list[list[str]] = []  # [[name, format_tag], ...]
        self.last_queued_deck = ""
        self.queue_deck_serial = 0
        self._pending_finding_deck = False
        self._pending_deck_dump = False
        self._active_deck_idx: int | None = None
        self._saw_deck_footer = False

    @property
    def is_queuing(self) -> bool:
        return self.transitioning_to_gameplay or self.find_game_state in QUEUING_STATES

    def mark_gameplay(self, now=None):
        """Sync scene when Power.log detects CREATE_GAME (fallback if LoadingScreen.log is off)."""
        self._set_scene("GAMEPLAY", now=now)

    def _set_scene(self, curr: str, prev: str | None = None, now=None):
        if not curr:
            return
        if curr != self.scene:
            self.prev_scene = prev if prev is not None else self.scene
            self.scene = curr
            self.scene_changed_at = time.monotonic() if now is None else now
            if curr == "GAMEPLAY":
                self.find_game_state = "INVALID"

    def poll(self, session_dir, now=None):
        """Read any new complete lines from menu-related logs inside session_dir."""
        if not session_dir:
            return
        path = Path(session_dir)
        if not path.exists():
            return
        if self.session_dir != path:
            self.session_dir = path
            self.reset()

        self._tail_file(path / "LoadingScreen.log", self.feed_loading_screen_line, now=now)
        self._tail_file(path / "GameNetLogger.log", self.feed_game_net_line, now=now)
        self._tail_file(path / "Hearthstone.log", self.feed_hearthstone_line, now=now)
        self._tail_file(path / "Decks.log", self.feed_decks_line, now=now)

    def _tail_file(self, file_path: Path, handler, now=None):
        if not file_path.exists():
            return
        key = file_path.name
        try:
            size = file_path.stat().st_size
        except OSError:
            return
        offset = self._offsets.get(key, 0)
        if size < offset:
            offset = 0
        if size == offset:
            return
        try:
            with file_path.open("rb") as fh:
                fh.seek(offset)
                while True:
                    pos = fh.tell()
                    raw = fh.readline()
                    if not raw:
                        offset = pos
                        break
                    if not raw.endswith(b"\n"):
                        offset = pos
                        break
                    offset = fh.tell()
                    handler(raw.decode("utf-8", errors="replace"), now=now)
        except OSError:
            return
        self._offsets[key] = offset

    def feed_loading_screen_line(self, line: str, now=None):
        self.has_loading_screen_log = True
        m_pre = RE_SCENE_PRE_UNLOAD.search(line)
        if m_pre:
            self.transitioning_to_gameplay = m_pre.group(2) == "GAMEPLAY"
            return
        m = RE_SCENE_LOADED.search(line)
        if m:
            self.transitioning_to_gameplay = False
            self._set_scene(m.group(2), prev=m.group(1), now=now)

    def feed_game_net_line(self, line: str, now=None):
        m = RE_FIND_GAME_STATE.search(line)
        if m:
            self.find_game_state = m.group(1)

    def feed_hearthstone_line(self, line: str, now=None):
        m_fg = RE_FIND_GAME_STATE.search(line)
        if m_fg:
            self.find_game_state = m_fg.group(1)
        if self.has_loading_screen_log:
            return
        if "RegisterScreenBox" in line:
            self._set_scene("HUB", now=now)
            return
        m_gp = RE_GAMEPLAY_AWAKE.search(line)
        if m_gp:
            self._set_scene(m_gp.group(1), now=now)

    def feed_decks_line(self, line: str, now=None):
        self.has_decks_log = True
        low = line.lower()
        if "deck contents received" in low:
            self._pending_deck_dump = True
            self._pending_finding_deck = False
            self._active_deck_idx = None
            return
        if "finding game with deck" in low:
            self._pending_finding_deck = True
            self._pending_deck_dump = False
            self._active_deck_idx = None
            return

        m_hdr = RE_DECK_HEADER.search(line)
        if m_hdr:
            name = m_hdr.group(1).strip()
            if not name:
                return
            if self._pending_finding_deck:
                self.last_queued_deck = name
                self.queue_deck_serial += 1
                self._pending_finding_deck = False
                self._active_deck_idx = None
                return
            if self._pending_deck_dump or (self.decks and self._saw_deck_footer and self.decks[0][0] == name):
                self.decks = [[name, "UNKNOWN"]]
                self._active_deck_idx = 0
                self._pending_deck_dump = False
                self._saw_deck_footer = False
                return
            for idx, entry in enumerate(self.decks):
                if entry[0] == name:
                    self._active_deck_idx = idx
                    return
            self.decks.append([name, "UNKNOWN"])
            self._active_deck_idx = len(self.decks) - 1
            return

        m_code = RE_DECK_CODE.search(line)
        if m_code:
            self._saw_deck_footer = True
            if self._active_deck_idx is not None and self._active_deck_idx < len(self.decks):
                fmt = decode_deckstring_format(m_code.group(1))
                if fmt:
                    self.decks[self._active_deck_idx][1] = fmt
            return

        if "想要使用这副套牌" in line or "to use this deck" in low:
            self._saw_deck_footer = True
            return

        if self._active_deck_idx is None or self._active_deck_idx >= len(self.decks):
            return
        if "标准模式" in line or "format: standard" in low:
            self.decks[self._active_deck_idx][1] = "STANDARD"
        elif "狂野模式" in line or "format: wild" in low:
            self.decks[self._active_deck_idx][1] = "WILD"
        elif "幻变模式" in line or "format: twist" in low:
            self.decks[self._active_deck_idx][1] = "TWIST"
        elif "经典模式" in line or "format: classic" in low:
            self.decks[self._active_deck_idx][1] = "CLASSIC"

    def deck_names(self, fmt: str | None = None) -> list[str]:
        if fmt is None:
            return [name for name, _ in self.decks]
        return [name for name, tag in self.decks if tag == fmt]
