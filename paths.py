"""
Where the program keeps your data.

* Running as the installed app (Stock Monitor.exe): everything that's yours lives in
  Documents\\Stock Monitor  (Settings.xlsx, Trades.xlsx, your trades and history).
  The real Documents folder is used, even if Windows has moved it into OneDrive.
* Running from the Python files (run_daytrader.bat): data stays next to the .py files,
  exactly like before.
"""
from __future__ import annotations

import os
import shutil
import sys
import threading
from pathlib import Path

FROZEN = getattr(sys, "frozen", False)

# Files shipped inside the app (default settings, icon)
BUNDLE = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))

# yfinance's download() keeps its results in one shared place, so two downloads running at the
# same time (scanner + hedge fund prices) wipe each other's results. Take turns.
YF_LOCK = threading.Lock()


def _documents() -> Path:
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes
            from uuid import UUID

            class GUID(ctypes.Structure):
                _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                            ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

            u = UUID("{FDD39AD0-238F-46AF-ADB4-6C85480369C7}")   # FOLDERID_Documents
            g = GUID(u.fields[0], u.fields[1], u.fields[2], (ctypes.c_ubyte * 8).from_buffer_copy(u.bytes[8:]))
            p = ctypes.c_wchar_p()
            if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(g), 0, None, ctypes.byref(p)) == 0:
                path = Path(p.value)
                ctypes.windll.ole32.CoTaskMemFree(p)
                return path
        except Exception:
            pass
    return Path(os.path.expanduser("~")) / "Documents"


if FROZEN:
    DATA = _documents() / "Stock Monitor"
else:
    DATA = Path(__file__).resolve().parent

DATA.mkdir(parents=True, exist_ok=True)

DATA_FILES = ("Settings.xlsx", "Trades.xlsx", "daytrader.yaml", "positions.json", "closed_trades.json",
              "alerts.json", "news_seen.json", "claude_recommendations.json", "favourites_info.json")


def _migrate_old_install() -> None:
    """First run of the installed app: bring settings and trades over from the old script folder."""
    if any((DATA / f).exists() for f in ("Settings.xlsx", "positions.json", "Trades.xlsx")):
        return
    home = Path(os.path.expanduser("~"))
    roots = [_documents(), home / "Documents", home / "Desktop", home / "Downloads", home / "OneDrive" / "Documents",
             home / "OneDrive" / "Desktop"]
    candidates = []
    for r in roots:
        try:
            candidates += [d for d in r.iterdir() if d.is_dir() and (d / "daytrader.py").exists()]
        except OSError:
            pass
    candidates = [d for d in candidates if any((d / f).exists() for f in ("Settings.xlsx", "positions.json"))]
    if not candidates:
        return
    src = max(candidates, key=lambda d: max((d / f).stat().st_mtime for f in DATA_FILES if (d / f).exists()))
    for f in DATA_FILES:
        if (src / f).exists() and not (DATA / f).exists():
            shutil.copy2(src / f, DATA / f)
    (DATA / "moved_from.txt").write_text(f"Settings and trades copied from {src}\n", encoding="utf-8")


if FROZEN:
    try:
        _migrate_old_install()
    except Exception:
        pass

# First run of the app: start from the default settings shipped inside it
if not (DATA / "daytrader.yaml").exists() and (BUNDLE / "daytrader.yaml").exists():
    shutil.copy(BUNDLE / "daytrader.yaml", DATA / "daytrader.yaml")
