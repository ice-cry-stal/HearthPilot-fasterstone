"""Configure Hearthstone's Power/LoadingScreen/Decks logs and locate the active client log."""
import os
import sys
from pathlib import Path

if sys.platform == "win32":
    import winreg
else:
    winreg = None

LOG_SECTIONS = {
    "Power": """[Power]
LogLevel=1
FilePrinting=true
ConsolePrinting=false
ScreenPrinting=false
Verbose=true
""",
    "LoadingScreen": """[LoadingScreen]
LogLevel=1
FilePrinting=true
ConsolePrinting=false
ScreenPrinting=false
Verbose=true
""",
    "Decks": """[Decks]
LogLevel=1
FilePrinting=true
ConsolePrinting=false
ScreenPrinting=false
Verbose=true
""",
}

LOG_CONFIG_TEXT = "\n".join(LOG_SECTIONS.values())


def default_hs_config_dir(platform=None):
    """Return the platform-specific directory containing Hearthstone's log.config."""
    plat = platform or sys.platform
    if plat == "win32":
        return Path(os.environ.get("LOCALAPPDATA", "")) / "Blizzard" / "Hearthstone"
    if plat == "darwin":
        return Path.home() / "Library" / "Preferences" / "Blizzard" / "Hearthstone"
    return Path.home() / ".local" / "share" / "Blizzard" / "Hearthstone"


def ensure_log_config(hs_dir=None):
    """Ensure Hearthstone's log.config enables Power, LoadingScreen, and Decks."""
    if hs_dir is None:
        hs_dir = default_hs_config_dir()
    else:
        hs_dir = Path(hs_dir)
    hs_dir.mkdir(parents=True, exist_ok=True)
    cfg = hs_dir / "log.config"
    if cfg.exists():
        content = cfg.read_text(encoding="utf-8", errors="ignore")
        missing = [block for name, block in LOG_SECTIONS.items() if f"[{name}]" not in content]
        if not missing:
            return cfg, False
        updated = content.rstrip() + "\n\n" + "\n".join(missing)
        cfg.write_text(updated, encoding="utf-8")
        return cfg, True
    cfg.write_text(LOG_CONFIG_TEXT, encoding="utf-8")
    return cfg, True


def _registry_install_dirs():
    if winreg is None:
        return []
    dirs = []
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for sub in (
            r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\Hearthstone",
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Hearthstone",
            r"SOFTWARE\WOW6432Node\Blizzard Entertainment\Hearthstone",
        ):
            try:
                with winreg.OpenKey(hive, sub) as k:
                    val, _ = winreg.QueryValueEx(k, "InstallLocation")
                    if val:
                        dirs.append(Path(val))
            except OSError:
                pass
    return dirs


def find_logs_root(custom_path=None):
    """Find Hearthstone's Logs directory containing Hearthstone_YYYY_MM_DD_*/Power.log."""
    candidates = []
    if custom_path:
        p = Path(custom_path)
        candidates.extend([p, p / "Logs"])
    if sys.platform == "darwin":
        home = Path.home()
        candidates.extend([
            Path("/Applications/Hearthstone/Logs"),
            home / "Applications" / "Hearthstone" / "Logs",
            home / "Library" / "Logs" / "Blizzard" / "Hearthstone",
            home / "Library" / "Preferences" / "Blizzard" / "Hearthstone" / "Logs",
            Path("/Users/Shared/Battle.net/Hearthstone/Logs"),
        ])
    elif sys.platform == "win32":
        for d in _registry_install_dirs():
            candidates.append(d / "Logs")
        local = Path(os.environ.get("LOCALAPPDATA", "")) / "Blizzard" / "Hearthstone" / "Logs"
        candidates.append(local)
        for drive in ("C:", "D:", "E:", "F:", "G:"):
            for rel in (
                "Program Files (x86)/Hearthstone/Logs",
                "Program Files/Hearthstone/Logs",
                "Hearthstone/Logs",
                "Games/Hearthstone/Logs",
                "Blizzard/Hearthstone/Logs",
            ):
                candidates.append(Path(f"{drive}/{rel}"))

    for c in candidates:
        if c.exists() and c.is_dir():
            return c
    return None


def find_hs_install_dir(logs_root=None, platform=None):
    """Locate the Hearthstone installation from its logs or platform defaults."""
    plat = platform or sys.platform
    logs = logs_root or find_logs_root()
    if logs:
        path = Path(logs)
        if path.is_file():
            path = path.parent
        if path.name.lower().startswith("hearthstone_") and path.parent.name.lower() == "logs":
            return path.parent.parent
        if path.name.lower() == "logs":
            return path.parent

    candidates = []
    if plat == "darwin":
        candidates = [Path("/Applications/Hearthstone"), Path.home() / "Applications" / "Hearthstone"]
    elif plat == "win32":
        candidates = _registry_install_dirs() + [
            Path(f"{drive}/{rel}")
            for drive in ("C:", "D:", "E:", "F:")
            for rel in (
                "Program Files (x86)/Hearthstone",
                "Program Files/Hearthstone",
                "Hearthstone",
                "Games/Hearthstone",
            )
        ]
    return next((path for path in candidates if path.is_dir()), None)


def ensure_client_config(logs_root=None, hs_install_dir=None, size_limit=-1):
    """Set the client log size limit (-1 disables the cap), preserving other settings."""
    install_dir = Path(hs_install_dir) if hs_install_dir else find_hs_install_dir(logs_root)
    if install_dir is None or not install_dir.exists():
        return None, False

    cfg = install_dir / "client.config"
    target = f"FileSizeLimit.Int={size_limit}"
    try:
        try:
            with cfg.open(encoding="utf-8", errors="surrogateescape", newline="") as fh:
                content = fh.read()
        except FileNotFoundError:
            content = ""

        lines = content.splitlines(keepends=True)
        newline = "\r\n" if "\r\n" in content else "\n"
        log_header = None
        in_log = False
        for index, line in enumerate(lines):
            stripped = (line.removeprefix("\ufeff") if index == 0 else line).strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                in_log = stripped[1:-1].strip().lower() == "log"
                if in_log and log_header is None:
                    log_header = index
                continue
            key, sep, value = stripped.partition("=")
            if in_log and sep and key.strip().lower() == "filesizelimit.int":
                if value.strip() == str(size_limit):
                    return cfg, False
                lines[index] = target + line[len(line.rstrip("\r\n")):]
                break
        else:
            if log_header is not None:
                if not lines[log_header].endswith(("\n", "\r")):
                    lines[log_header] += newline
                lines.insert(log_header + 1, target + newline)
            else:
                if content:
                    if not content.endswith(("\n", "\r")):
                        lines.append(newline)
                    lines.append(newline)
                lines.extend(("[Log]" + newline, target + newline))

        with cfg.open("w", encoding="utf-8", errors="surrogateescape", newline="") as fh:
            fh.writelines(lines)
    except OSError:
        return cfg, False
    return cfg, True


def find_latest_power_log(logs_root):
    """Return the most recently modified Power.log inside logs_root (direct or inside Hearthstone_* subdirs)."""
    if not logs_root or not Path(logs_root).exists():
        return None
    root = Path(logs_root)
    if root.is_file():
        return root
    found = list(root.glob("Hearthstone_*/Power.log")) + list(root.glob("Power.log"))
    if not found:
        return None
    return max(found, key=lambda p: p.stat().st_mtime)


def find_latest_session_dir(logs_root):
    """Return the newest Hearthstone_* session log directory (even before Power.log is created)."""
    if not logs_root or not Path(logs_root).exists():
        return None
    root = Path(logs_root)
    if root.is_file():
        return root.parent
    dirs = [d for d in root.glob("Hearthstone_*") if d.is_dir()]
    if dirs:
        return max(dirs, key=lambda d: (d.name, d.stat().st_mtime))
    return root if (root / "Power.log").exists() or (root / "Hearthstone.log").exists() else None
