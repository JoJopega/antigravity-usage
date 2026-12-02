#!/usr/bin/env python3
"""Antigravity Usage — Live quotas, session telemetry, and 7-day activity sidecar for Antigravity.

Combines two ground-truth sources:
1. Local Antigravity Language Server (Connect / HTTP on localhost):
   Real quotas, remaining fractions, model display names, and exact reset countdowns.
2. Local transcripts (~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl):
   Live context window usage, prompt cache hit rate & TTL countdown, session metrics,
   and rolling 7-day weekly usage breakdown.
"""

from __future__ import annotations

import json
import os
import re
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

# Configuration constants
DEFAULT_PORT = 19842
CACHE_TTL_SEC = 300        # 5 minutes before LLM prompt cache expires
QUOTA_CACHE_TTL_SEC = 15   # Re-query Language Server at most every 15s (unless forced)
WEEKLY_DAYS = 7


def _resolve_brain_dir() -> Path:
    """Locate Antigravity's brain/ directory, honoring ANTIGRAVITY_EXECUTABLE_DATA_DIR when present."""
    data_dir = os.environ.get("ANTIGRAVITY_EXECUTABLE_DATA_DIR")
    if data_dir:
        cur = Path(data_dir).resolve()
        for candidate in (cur, *cur.parents):
            if candidate.name == "sidecar_data":
                return candidate.parent / "brain"
    return Path.home() / ".gemini" / "antigravity" / "brain"


def _get_data_dir() -> Path:
    """Return a persistent, writable per-user data directory for cache and burn-rate history."""
    env_dir = os.environ.get("ANTIGRAVITY_EXECUTABLE_DATA_DIR")
    if env_dir:
        return Path(env_dir)
    if hasattr(os, "getuid"):
        return Path(tempfile.gettempdir()) / f"antigravity-usage-{os.getuid()}"
    return Path(tempfile.gettempdir()) / "antigravity-usage"


def _atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text to disk (creating parent directories as needed)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        if os.name != "nt":
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


BRAIN_DIR = _resolve_brain_dir()
DATA_DIR = _get_data_dir()
QUOTA_CACHE_FILE = DATA_DIR / "quota_cache.json"
_QUOTA_HISTORY_FILE = DATA_DIR / "quota_history.json"

MODEL_SELECTION_RE = re.compile(r"Model Selection` from .*? to (.+?)\.(?:\s|$)")
CONV_ID_RE = re.compile(r'conversationId"\s*:\s*"([0-9a-f-]{36})"')
USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)

# In-memory caches (thread-safe)
_LOCK = threading.Lock()
_HISTORY_LOCK = threading.Lock()
_TRANSCRIPT_LOCK = threading.Lock()
_LS_ENDPOINT_CACHE: tuple[str, str, bool] | None = None  # (url, token, is_https)
_QUOTA_MEM_CACHE: tuple[float, dict] | None = None       # (fetched_at, parsed_dict)
_TRANSCRIPT_CACHE: dict[str, tuple[float, int, dict]] = {}  # path -> (mtime, size, parsed)
_QUOTA_HISTORY: dict[str, list[list[float]]] = {}  # pool_name -> [[ts, pct], ...]
_QUOTA_HISTORY_LOADED = False
_BURN_WINDOW_SEC = 3600  # 60-minute rolling window for pace calculation


def _load_quota_history_unlocked() -> None:
    global _QUOTA_HISTORY_LOADED
    if _QUOTA_HISTORY_LOADED:
        return
    _QUOTA_HISTORY_LOADED = True
    if not _QUOTA_HISTORY_FILE.exists():
        return
    try:
        raw = json.loads(_QUOTA_HISTORY_FILE.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for k, v in raw.items():
                if isinstance(v, list):
                    _QUOTA_HISTORY[k] = [
                        [float(pt[0]), float(pt[1])]
                        for pt in v
                        if isinstance(pt, list)
                        and len(pt) == 2
                        and isinstance(pt[0], (int, float))
                        and isinstance(pt[1], (int, float))
                    ]
    except Exception:
        pass


def _record_and_compute_burn(pool_name: str, pct: float, reset_sec: int, now: float) -> dict | None:
    """Track recent quota samples and compute hourly burn rate + ETA vs reset."""
    with _HISTORY_LOCK:
        _load_quota_history_unlocked()
        hist = _QUOTA_HISTORY.setdefault(pool_name, [])

        # Reset history if quota bounced upward (new rolling window)
        if hist and pct > hist[-1][1] + 0.2:
            hist.clear()

        # Append sample if first, value changed, or >60s since last sample
        if not hist or abs(hist[-1][1] - pct) >= 0.05 or (now - hist[-1][0]) >= 60:
            hist.append([now, pct])

        # Prune samples older than rolling window
        cutoff = now - _BURN_WINDOW_SEC
        hist[:] = [pt for pt in hist if pt[0] >= cutoff]

        snapshot = json.dumps(_QUOTA_HISTORY)
        first_pt = tuple(hist[0]) if len(hist) >= 2 else None

    try:
        _atomic_write_text(_QUOTA_HISTORY_FILE, snapshot)
    except Exception:
        pass

    if first_pt is None:
        return None

    t0, p0 = first_pt
    elapsed = now - t0
    drop = p0 - pct
    if elapsed < 120 or drop < 0.4:
        return None

    rate_per_h = drop / (elapsed / 3600.0)
    if rate_per_h <= 0.05:
        return None

    eta_sec = int((pct / rate_per_h) * 3600.0)
    hits_before_reset = reset_sec > 0 and eta_sec < reset_sec
    return {
        "rate_per_h": round(rate_per_h, 1),
        "eta_sec": eta_sec,
        "eta_fmt": _fmt_countdown(eta_sec),
        "hits_before_reset": hits_before_reset,
        "label": (
            f"−{rate_per_h:.1f}%/h · ~{_fmt_countdown(eta_sec)} left (before reset)"
            if hits_before_reset
            else f"−{rate_per_h:.1f}%/h · safe until reset"
        ),
        "tone": "amber" if hits_before_reset else "muted",
    }


def _bar(pct: float, width: int = 10) -> str:
    filled = max(0, min(width, round((pct / 100.0) * width)))
    return "█" * filled + "░" * (width - filled)


def _fmt_k(n: int | float) -> str:
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.2f}B"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(int(n))


def _fmt_countdown(sec: int) -> str:
    if sec <= 0:
        return "Ready"
    days = sec // 86400
    rem = sec % 86400
    hours = rem // 3600
    mins = (rem % 3600) // 60
    if days > 0:
        return f"{days}d {hours}h"
    if hours > 0:
        return f"{hours}h {mins:02d}m"
    return f"{mins}m"


def _fmt_age(sec: int) -> str:
    if sec < 60:
        return f"{sec}s ago"
    mins = sec // 60
    if mins < 60:
        return f"{mins}m ago"
    hours = mins // 60
    if hours < 24:
        return f"{hours}h ago"
    return f"{hours // 24}d ago"


def _pretty_model_id(raw_id: str, label_map: dict[str, str] | None = None) -> str:
    if not raw_id:
        return "Unknown Model"
    if label_map and raw_id in label_map:
        return label_map[raw_id]
    # Already human-readable (contains spaces)
    if " " in raw_id:
        return raw_id
    parts = raw_id.split("-")
    effort_map = {"low": "Low", "medium": "Medium", "high": "High", "xhigh": "XHigh"}
    suffix = ""
    if len(parts) > 1 and parts[-1].lower() in effort_map:
        suffix = f" ({effort_map[parts[-1].lower()]})"
        parts = parts[:-1]
    pretty = " ".join(p.upper() if p.lower() == "gpt" else p.capitalize() for p in parts)
    return f"{pretty}{suffix}"


def _model_family(model_name: str) -> str:
    low = (model_name or "").lower()
    if any(k in low for k in ("claude", "opus", "sonnet", "gpt")):
        return "Claude & GPT"
    if "argon" in low:
        return "Gemini 4 Argon"
    if any(k in low for k in ("gemini", "flash", "orchestrator", "neon", "carbon", "hydrogen")):
        return "Gemini 4"
    return "Other"


def _context_limit_for(model_name: str) -> int:
    low = (model_name or "").lower()
    if any(k in low for k in ("claude", "opus", "sonnet", "gpt")):
        return 200_000
    if any(k in low for k in ("gemini", "neon", "carbon", "hydrogen", "argon", "flash")):
        return 1_000_000
    return 200_000


def _is_loopback_address(addr: str) -> bool:
    """Ensure an address host is loopback before connecting with local credentials."""
    parsed = urlparse(f"http://{addr}")
    return (parsed.hostname or "").lower() in ("localhost", "127.0.0.1", "::1")


def _query_ls_rpc(base_url: str, method: str, token: str, is_https: bool = False) -> dict | None:
    ctx = ssl._create_unverified_context() if is_https else None
    req = urllib.request.Request(
        f"{base_url}/{method}",
        data=json.dumps({
            "metadata": {
                "ideName": "antigravity",
                "extensionName": "antigravity",
                "locale": "en",
            }
        }).encode(),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "X-Codeium-Csrf-Token": token,
        },
    )
    with urllib.request.urlopen(req, context=ctx, timeout=1.5) as resp:
        return json.load(resp)


def _subprocess_no_window_kwargs() -> dict:
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def _discover_ls_candidates_linux() -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    try:
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            try:
                with open(f"/proc/{entry}/cmdline", "rb") as f:
                    cmd = f.read().decode("utf-8", errors="ignore").replace("\x00", " ")
                if "language_server" in cmd and "--csrf_token" in cmd:
                    m = re.search(r"--csrf_token(?:=|\s+)([^\s]+)", cmd)
                    if m:
                        found.append((int(entry), m.group(1)))
            except Exception:
                continue
    except Exception:
        pass
    return found


def _discover_ls_candidates_darwin() -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    try:
        out = subprocess.check_output(
            ["ps", "-eo", "pid=,args="],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
        )
        for line in out.splitlines():
            line = line.strip()
            if not line or "language_server" not in line or "--csrf_token" not in line:
                continue
            parts = line.split(None, 1)
            if len(parts) == 2 and parts[0].isdigit():
                m = re.search(r"--csrf_token(?:=|\s+)([^\s]+)", parts[1])
                if m:
                    found.append((int(parts[0]), m.group(1)))
    except Exception:
        pass
    return found


def _discover_ls_candidates_windows() -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    ps_cmd = (
        "Get-CimInstance Win32_Process | "
        "Where-Object { $_.CommandLine -like '*language_server*' -and $_.CommandLine -like '*--csrf_token*' } | "
        "ForEach-Object { \"$($_.ProcessId)`t$($_.CommandLine)\" }"
    )
    for shell in ("powershell", "pwsh"):
        try:
            out = subprocess.check_output(
                [shell, "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=3.0,
                **_subprocess_no_window_kwargs(),
            )
            for line in out.splitlines():
                if "\t" not in line:
                    continue
                pid_s, cmd = line.split("\t", 1)
                pid_s = pid_s.strip()
                if pid_s.isdigit():
                    m = re.search(r"--csrf_token(?:=|\s+)([^\s\"']+)", cmd)
                    if m:
                        found.append((int(pid_s), m.group(1)))
            return found
        except Exception:
            continue
    return found


def _discover_ls_candidates() -> list[tuple[int, str]]:
    """Find running local Antigravity language_server processes and their CSRF tokens."""
    if sys.platform.startswith("linux"):
        return _discover_ls_candidates_linux()
    if sys.platform == "darwin":
        return _discover_ls_candidates_darwin()
    if sys.platform == "win32":
        return _discover_ls_candidates_windows()
    return []


def _listening_ports_linux(pid: int) -> list[int]:
    inodes: set[str] = set()
    fd_dir = f"/proc/{pid}/fd"
    try:
        for fd in os.listdir(fd_dir):
            try:
                target = os.readlink(os.path.join(fd_dir, fd))
                m = re.match(r"socket:\[(\d+)\]", target)
                if m:
                    inodes.add(m.group(1))
            except Exception:
                continue
    except Exception:
        pass

    ports: list[int] = []
    for netfile in (f"/proc/{pid}/net/tcp", f"/proc/{pid}/net/tcp6"):
        if not os.path.exists(netfile):
            continue
        try:
            with open(netfile, "r", encoding="utf-8", errors="ignore") as f:
                for line in f.readlines()[1:]:
                    parts = line.strip().split()
                    if len(parts) >= 10:
                        state = parts[3]
                        inode = parts[9]
                        if state == "0A" and (not inodes or inode in inodes):
                            _, port_hex = parts[1].split(":")
                            port = int(port_hex, 16)
                            if port not in ports:
                                ports.append(port)
        except Exception:
            pass
    return ports


def _listening_ports_darwin(pid: int) -> list[int]:
    ports: list[int] = []
    try:
        out = subprocess.check_output(
            ["lsof", "-Pan", "-p", str(pid), "-iTCP", "-sTCP:LISTEN"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
        )
        for line in out.splitlines():
            m = re.search(r":(\d+)\s+\(LISTEN\)", line)
            if m:
                port = int(m.group(1))
                if port not in ports:
                    ports.append(port)
    except Exception:
        pass
    return ports


def _listening_ports_windows(pid: int) -> list[int]:
    ports: list[int] = []
    pid_str = str(pid)
    try:
        out = subprocess.check_output(
            ["netstat", "-ano", "-p", "tcp"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2.5,
            **_subprocess_no_window_kwargs(),
        )
        for line in out.splitlines():
            parts = line.split()
            # TCP    127.0.0.1:50196    0.0.0.0:0    LISTENING    12345
            if len(parts) >= 5 and parts[-1] == pid_str and parts[-2].upper() == "LISTENING":
                m = re.search(r":(\d+)$", parts[1])
                if m:
                    port = int(m.group(1))
                    if port not in ports:
                        ports.append(port)
    except Exception:
        pass
    return ports


def _listening_ports_for_pid(pid: int) -> list[int]:
    if sys.platform.startswith("linux"):
        return _listening_ports_linux(pid)
    if sys.platform == "darwin":
        return _listening_ports_darwin(pid)
    if sys.platform == "win32":
        return _listening_ports_windows(pid)
    return []


def _recompute_pool_countdowns(data: dict, now: float) -> dict:
    """Ensure countdowns always reflect current wall-clock time, even from cache."""
    for p in (data.get("pools") or {}).values():
        reset_iso = p.get("reset_iso")
        if reset_iso:
            try:
                dt = datetime.fromisoformat(reset_iso.replace("Z", "+00:00"))
                sec = max(0, int(dt.timestamp() - now))
                p["sec"] = sec
                p["reset_in"] = _fmt_countdown(sec)
                p["type"] = "Weekly 7d" if sec > 86400 else "5h rolling"
            except Exception:
                pass
    for g in (data.get("groups") or []):
        for b in (g.get("buckets") or []):
            reset_iso = b.get("reset_iso")
            if reset_iso:
                try:
                    dt = datetime.fromisoformat(reset_iso.replace("Z", "+00:00"))
                    sec = max(0, int(dt.timestamp() - now))
                    b["sec"] = sec
                    b["reset_in"] = _fmt_countdown(sec)
                except Exception:
                    pass
    return data


def _parse_quota_summary(summary_raw: dict | None, now: float) -> list[dict]:
    """Parse RetrieveUserQuotaSummary into groups with Weekly + 5h buckets."""
    if not summary_raw:
        return []
    resp = summary_raw.get("response") or summary_raw
    raw_groups = resp.get("groups") or []
    groups: list[dict] = []

    for g in raw_groups:
        g_name = g.get("displayName") or "Models"
        g_desc = g.get("description") or ""
        parsed_buckets: list[dict] = []

        for b in (g.get("buckets") or []):
            win = (b.get("window") or "").lower()
            bid = b.get("bucketId") or f"{g_name}:{win}"
            rem_frac = float(b.get("remainingFraction", 0.0) or 0.0)
            pct = round(rem_frac * 100.0, 1)
            reset_iso = b.get("resetTime")
            sec = 0
            reset_in = "Full" if pct >= 100.0 and not reset_iso else "Ready"
            if reset_iso:
                try:
                    dt = datetime.fromisoformat(reset_iso.replace("Z", "+00:00"))
                    sec = max(0, int(dt.timestamp() - now))
                    reset_in = _fmt_countdown(sec)
                except Exception:
                    pass

            if win == "weekly" or "weekly" in bid.lower():
                label = "Weekly limit"
                order = 0
            elif win == "5h" or "5h" in bid.lower():
                label = "5h limit"
                order = 1
            else:
                label = b.get("displayName") or win or "Limit"
                order = 2

            parsed_buckets.append({
                "bucket_id": bid,
                "label": label,
                "window": win or ("weekly" if sec > 86400 else "5h"),
                "pct": pct,
                "reset_iso": reset_iso,
                "reset_in": reset_in,
                "sec": sec,
                "_order": order,
            })

        parsed_buckets.sort(key=lambda x: x["_order"])
        for b in parsed_buckets:
            b.pop("_order", None)

        if parsed_buckets:
            groups.append({
                "name": g_name,
                "description": g_desc,
                "buckets": parsed_buckets,
            })

    return groups


def _parse_model_quotas(raw_data: dict, summary_raw: dict | None = None) -> dict:
    """Extract authoritative quotas, model labels, and tier from GetUserStatus."""
    us = raw_data.get("userStatus") or {}
    configs = (us.get("cascadeModelConfigData") or {}).get("clientModelConfigs") or []
    tier_name = (us.get("userTier") or {}).get("name") or (us.get("planStatus") or {}).get("planInfo", {}).get("planName", "")
    now = time.time()

    model_labels: dict[str, str] = {}
    buckets: dict[str, list[dict]] = {
        "Gemini 4": [],
        "Gemini 4 Argon": [],
        "Claude & GPT": [],
    }

    for c in configs:
        lbl = c.get("label", "")
        mid = c.get("modelId", "")
        if mid and lbl:
            model_labels[mid] = lbl

        q = c.get("quotaInfo") or {}
        if not q:
            continue

        # In proto3 JSON, float 0.0 is omitted
        rem_frac = float(q.get("remainingFraction", 0.0) or 0.0)
        pct = round(rem_frac * 100.0, 1)
        reset_iso = q.get("resetTime")
        sec = 0
        countdown = "Ready"
        if reset_iso:
            try:
                dt = datetime.fromisoformat(reset_iso.replace("Z", "+00:00"))
                sec = max(0, int(dt.timestamp() - now))
                countdown = _fmt_countdown(sec)
            except Exception:
                pass

        item = {
            "label": lbl,
            "model_id": mid,
            "pct": pct,
            "reset_iso": reset_iso,
            "countdown": countdown,
            "sec": sec,
        }

        low = lbl.lower()
        if any(k in low for k in ("claude", "opus", "sonnet", "gpt")):
            buckets["Claude & GPT"].append(item)
        elif "argon" in low:
            buckets["Gemini 4 Argon"].append(item)
        elif any(k in low for k in ("gemini", "flash", "orchestrator", "neon", "carbon", "hydrogen")):
            buckets["Gemini 4"].append(item)

    def _summarize(items: list[dict]) -> dict | None:
        if not items:
            return None
        # Pick the most constrained model in the bucket (lowest pct)
        worst = min(items, key=lambda x: x["pct"])
        sec = worst["sec"]
        return {
            "pct": worst["pct"],
            "reset_in": worst["countdown"],
            "reset_iso": worst["reset_iso"],
            "sec": sec,
            "type": "Weekly 7d" if sec > 86400 else "5h rolling",
            "count": len(items),
        }

    pools: dict[str, dict] = {}
    gemini_sum = _summarize(buckets["Gemini 4"])
    argon_sum = _summarize(buckets["Gemini 4 Argon"])
    claude_sum = _summarize(buckets["Claude & GPT"])

    if gemini_sum:
        pools["Gemini 4"] = gemini_sum
    # Show Gemini 4 Argon separately only if its quota/reset actually differs from Gemini 4
    if argon_sum and (
        not gemini_sum
        or argon_sum["pct"] != gemini_sum["pct"]
        or argon_sum["reset_iso"] != gemini_sum["reset_iso"]
    ):
        pools["Gemini 4 Argon"] = argon_sum
    elif argon_sum and gemini_sum:
        pools["Gemini 4"]["count"] += argon_sum["count"]

    if claude_sum:
        pools["Claude & GPT"] = claude_sum

    groups = _parse_quota_summary(summary_raw, now)
    if not groups:
        # Fallback if RetrieveUserQuotaSummary is unavailable
        for name, p in pools.items():
            win = "weekly" if p["sec"] > 86400 else "5h"
            groups.append({
                "name": name,
                "description": "",
                "buckets": [{
                    "bucket_id": f"{name}:{win}",
                    "label": "Weekly limit" if win == "weekly" else "5h limit",
                    "window": win,
                    "pct": p["pct"],
                    "reset_iso": p["reset_iso"],
                    "reset_in": p["reset_in"],
                    "sec": p["sec"],
                }],
            })

    return {
        "pools": pools,
        "groups": groups,
        "model_labels": model_labels,
        "tier": tier_name,
        "is_live": True,
        "timestamp": now,
    }


def _quota_cache_read_candidates() -> list[Path]:
    candidates: list[Path] = [QUOTA_CACHE_FILE]
    sidecar_data_root = BRAIN_DIR.parent / "sidecar_data"
    if sidecar_data_root.is_dir():
        for pattern in (
            "antigravity-usage/*/data/quota_cache.json",
            "antigravity-usage/data/quota_cache.json",
        ):
            for p in sidecar_data_root.glob(pattern):
                if p not in candidates:
                    candidates.append(p)
    return candidates


def _save_cached_quota(data: dict) -> None:
    text = json.dumps(data, indent=2)
    try:
        _atomic_write_text(QUOTA_CACHE_FILE, text)
    except Exception:
        pass


def _read_cached_quota(now: float) -> dict | None:
    best: dict | None = None
    best_ts = -1.0
    for p in _quota_cache_read_candidates():
        if not p.exists():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            ts = float(data.get("timestamp", 0.0) or 0.0)
            if ts > best_ts:
                best_ts = ts
                best = data
        except Exception:
            continue
    if best is None:
        return None
    best["is_live"] = False
    return _recompute_pool_countdowns(best, now)


def _fetch_from_endpoint(base_url: str, token: str, is_https: bool) -> dict | None:
    raw = _query_ls_rpc(base_url, "GetUserStatus", token, is_https=is_https)
    if not raw:
        return None
    summary_raw = None
    try:
        summary_raw = _query_ls_rpc(base_url, "RetrieveUserQuotaSummary", token, is_https=is_https)
    except Exception:
        pass
    return _parse_model_quotas(raw, summary_raw=summary_raw)


def fetch_language_server_quota(force: bool = False) -> dict | None:
    """Query GetUserStatus + RetrieveUserQuotaSummary with short TTL and endpoint caching."""
    global _LS_ENDPOINT_CACHE, _QUOTA_MEM_CACHE
    now = time.time()

    with _LOCK:
        if not force and _QUOTA_MEM_CACHE is not None:
            fetched_at, cached = _QUOTA_MEM_CACHE
            if (now - fetched_at) < QUOTA_CACHE_TTL_SEC:
                return _recompute_pool_countdowns(json.loads(json.dumps(cached)), now)

        # 1. Try cached working endpoint first
        if _LS_ENDPOINT_CACHE is not None:
            base_url, token, is_https = _LS_ENDPOINT_CACHE
            try:
                parsed = _fetch_from_endpoint(base_url, token, is_https)
                if parsed:
                    _QUOTA_MEM_CACHE = (now, parsed)
                    _save_cached_quota(parsed)
                    return parsed
            except Exception:
                _LS_ENDPOINT_CACHE = None

        # 2. Try env vars injected by Antigravity (loopback only)
        env_addr = (os.environ.get("ANTIGRAVITY_LS_ADDRESS") or "").strip()
        env_token = (os.environ.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
        if env_addr and env_token and _is_loopback_address(env_addr):
            for proto in ("http", "https"):
                try:
                    base_url = f"{proto}://{env_addr}/exa.language_server_pb.LanguageServerService"
                    parsed = _fetch_from_endpoint(base_url, env_token, proto == "https")
                    if parsed:
                        _LS_ENDPOINT_CACHE = (base_url, env_token, proto == "https")
                        _QUOTA_MEM_CACHE = (now, parsed)
                        _save_cached_quota(parsed)
                        return parsed
                except Exception:
                    continue

        # 3. Fallback: scan local language_server processes (Linux / macOS / Windows)
        for pid, token in _discover_ls_candidates():
            for port in _listening_ports_for_pid(pid):
                for proto in ("http", "https"):
                    try:
                        base_url = f"{proto}://127.0.0.1:{port}/exa.language_server_pb.LanguageServerService"
                        parsed = _fetch_from_endpoint(base_url, token, proto == "https")
                        if parsed:
                            _LS_ENDPOINT_CACHE = (base_url, token, proto == "https")
                            _QUOTA_MEM_CACHE = (now, parsed)
                            _save_cached_quota(parsed)
                            return parsed
                    except Exception:
                        continue

        # 4. Fallback to freshest disk cache with live countdown recomputation
        disk = _read_cached_quota(now)
        if disk:
            _QUOTA_MEM_CACHE = (now, disk)
        return disk


def _parse_transcript_cached(fpath: str) -> dict | None:
    """Parse a transcript.jsonl with (mtime, size) memoization so unchanged files cost ~0ms."""
    try:
        st = os.stat(fpath)
    except OSError:
        return None

    mtime, size = st.st_mtime, st.st_size
    with _TRANSCRIPT_LOCK:
        cached = _TRANSCRIPT_CACHE.get(fpath)
        if cached is not None and cached[0] == mtime and cached[1] == size:
            return cached[2]

    p = Path(fpath)
    conv_id = p.parents[2].name
    cur_model_raw = ""
    title = ""
    user_turns = 0
    explicit_user_turns = 0
    api_calls = 0
    subagents = 0
    sess_uncached = 0
    sess_cached = 0
    sess_out = 0
    last_in = 0
    last_cache = 0
    last_ctx_tokens = 0
    last_call_ts: float | None = None
    child_ids: set[str] = set()
    # Per-call events for accurate rolling 7-day aggregation: (ts, model_raw, inp, cac, out)
    call_events: list[tuple[float, str, int, int, int]] = []
    turn_timestamps: list[float] = []

    try:
        with open(p, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if "conversationId" in line:
                    for cid in CONV_ID_RE.findall(line):
                        if cid != conv_id:
                            child_ids.add(cid)
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                stype = obj.get("type", "")
                source = obj.get("source", "") or ""
                ts_raw = obj.get("created_at", "")
                step_ts = None
                if ts_raw:
                    try:
                        step_ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00")).timestamp()
                    except Exception:
                        pass

                if stype == "USER_INPUT":
                    user_turns += 1
                    if not source or source == "USER_EXPLICIT":
                        explicit_user_turns += 1
                    if step_ts:
                        turn_timestamps.append(step_ts)
                    content = obj.get("content", "") or ""
                    if not title and (not source or source == "USER_EXPLICIT"):
                        um = USER_REQ_RE.search(content)
                        raw_txt = um.group(1) if um else content
                        first_line = " ".join(raw_txt.strip().split())
                        if first_line:
                            title = first_line[:28] + ("…" if len(first_line) > 28 else "")
                    m = MODEL_SELECTION_RE.search(content)
                    if m:
                        cur_model_raw = m.group(1).strip()

                elif stype == "PLANNER_RESPONSE":
                    resp_model = obj.get("model") or ""
                    if resp_model:
                        cur_model_raw = resp_model

                    inp = int(obj.get("input_tokens", 0) or 0)
                    cac = int(obj.get("cache_read_tokens", 0) or 0)
                    out = int(obj.get("output_tokens", 0) or 0)
                    if inp or cac or out:
                        api_calls += 1
                        sess_uncached += inp
                        sess_cached += cac
                        sess_out += out
                        last_in = inp
                        last_cache = cac
                        last_ctx_tokens = inp + cac
                        ev_ts = step_ts or mtime
                        last_call_ts = ev_ts
                        call_events.append((ev_ts, cur_model_raw, inp, cac, out))

                    for tc in obj.get("tool_calls") or []:
                        if isinstance(tc, dict) and tc.get("name") == "invoke_subagent":
                            subagents += 1
    except Exception:
        return None

    parsed = {
        "conv_id": conv_id,
        "title": title,
        "mtime": mtime,
        "model_raw": cur_model_raw,
        "user_turns": user_turns,
        "explicit_user_turns": explicit_user_turns,
        "child_ids": list(child_ids),
        "api_calls": api_calls,
        "subagents": subagents,
        "sess_uncached": sess_uncached,
        "sess_cached": sess_cached,
        "sess_out": sess_out,
        "last_in": last_in,
        "last_cache": last_cache,
        "last_ctx_tokens": last_ctx_tokens,
        "last_call_ts": last_call_ts or mtime,
        "call_events": call_events,
        "turn_timestamps": turn_timestamps,
    }
    with _TRANSCRIPT_LOCK:
        _TRANSCRIPT_CACHE[fpath] = (mtime, size, parsed)
    return parsed


def _color_for_pct(pct: float) -> str:
    if pct > 40:
        return "green"
    if pct > 15:
        return "amber"
    return "red"


def collect_telemetry(force_quota: bool = False, session_id: str | None = None) -> dict:
    """Combine official Language Server quotas with live session and 7-day local telemetry."""
    now = time.time()
    ls_quota = fetch_language_server_quota(force=force_quota)
    model_labels = (ls_quota or {}).get("model_labels") or {}
    tier_name = (ls_quota or {}).get("tier") or ""

    pool_cards = []
    quota_groups = []
    is_live_quota = bool(ls_quota and ls_quota.get("is_live"))

    if ls_quota and ls_quota.get("groups"):
        for g in ls_quota["groups"]:
            g_buckets = []
            for b in (g.get("buckets") or []):
                pct = float(b.get("pct", 0.0))
                reset_sec = int(b.get("sec", 0) or 0)
                bid = b.get("bucket_id") or f"{g.get('name')}:{b.get('window')}"
                burn = _record_and_compute_burn(bid, pct, reset_sec, now) if is_live_quota else None
                g_buckets.append({
                    "bucket_id": bid,
                    "label": b.get("label", "Limit"),
                    "window": b.get("window", "5h"),
                    "pct": pct,
                    "bar": _bar(pct, 10),
                    "reset_in": b.get("reset_in", "Full"),
                    "tone": _color_for_pct(pct),
                    "burn": burn,
                })
            quota_groups.append({
                "name": g.get("name", "Models"),
                "description": g.get("description", ""),
                "buckets": g_buckets,
            })

    if ls_quota and ls_quota.get("pools"):
        for name, p in ls_quota["pools"].items():
            pct = float(p.get("pct", 0.0))
            pool_cards.append({
                "name": name,
                "pct": pct,
                "bar": _bar(pct, 10),
                "reset_in": p.get("reset_in", "Ready"),
                "type": p.get("type", "5h rolling"),
                "tone": _color_for_pct(pct),
                "count": p.get("count", 0),
            })
    elif not quota_groups:
        for name in ("Gemini Models", "Claude and GPT models"):
            quota_groups.append({
                "name": name,
                "description": "",
                "buckets": [{
                    "bucket_id": f"{name}:offline",
                    "label": "Unavailable",
                    "window": "5h",
                    "pct": 0.0,
                    "bar": _bar(0.0, 10),
                    "reset_in": "Offline",
                    "tone": "muted",
                    "burn": None,
                }],
            })

    # Discover transcripts (safe across Windows/macOS/Linux paths)
    raw_paths: list[tuple[float, str]] = []
    if BRAIN_DIR.is_dir():
        for tp in BRAIN_DIR.glob("*/.system_generated/logs/transcript.jsonl"):
            try:
                raw_paths.append((tp.stat().st_mtime, str(tp)))
            except OSError:
                continue
    raw_paths.sort(key=lambda item: item[0], reverse=True)
    all_files = [p for _, p in raw_paths]

    # Prune deleted files from cache (thread-safe)
    existing_set = set(all_files)
    with _TRANSCRIPT_LOCK:
        for stale_key in list(_TRANSCRIPT_CACHE.keys()):
            if stale_key not in existing_set:
                _TRANSCRIPT_CACHE.pop(stale_key, None)

    week_cutoff = now - (WEEKLY_DAYS * 86400)
    local_today = datetime.now().date()
    day_keys = [(local_today - timedelta(days=i)) for i in range(WEEKLY_DAYS - 1, -1, -1)]
    daily_tokens: dict[str, int] = {d.isoformat(): 0 for d in day_keys}
    daily_calls: dict[str, int] = {d.isoformat(): 0 for d in day_keys}

    weekly_uncached = 0
    weekly_cached = 0
    weekly_out = 0
    weekly_calls = 0
    weekly_turns = 0
    weekly_chats = 0
    weekly_subagents = 0
    family_stats: dict[str, dict[str, int]] = {}

    parsed_list: list[dict] = []
    for idx, fpath in enumerate(all_files):
        try:
            fmtime = os.path.getmtime(fpath)
        except OSError:
            continue
        # Always inspect the top 10 most recent + anything modified in the last 7 days
        if idx >= 10 and fmtime < week_cutoff:
            break
        parsed = _parse_transcript_cached(fpath)
        if parsed:
            parsed_list.append(parsed)

    # Identify subagent/background conversations via parent references or lack of explicit user input
    known_subagent_ids: set[str] = set()
    for parsed in parsed_list:
        known_subagent_ids.update(parsed.get("child_ids") or [])

    recent_main: list[dict] = []
    for parsed in parsed_list:
        is_sub = (parsed["conv_id"] in known_subagent_ids) or (parsed.get("explicit_user_turns", 0) == 0)
        if not is_sub and len(recent_main) < 6:
            recent_main.append(parsed)

        chat_had_week_activity = False
        for ts, m_raw, inp, cac, out in parsed["call_events"]:
            if ts < week_cutoff:
                continue
            chat_had_week_activity = True
            weekly_calls += 1
            weekly_uncached += inp
            weekly_cached += cac
            weekly_out += out

            d_key = datetime.fromtimestamp(ts).date().isoformat()
            if d_key in daily_tokens:
                daily_tokens[d_key] += inp + cac + out
                daily_calls[d_key] += 1

            fam = _model_family(_pretty_model_id(m_raw, model_labels))
            fs = family_stats.setdefault(fam, {"calls": 0, "tokens": 0, "uncached": 0, "cached": 0, "out": 0})
            fs["calls"] += 1
            fs["tokens"] += inp + cac + out
            fs["uncached"] += inp
            fs["cached"] += cac
            fs["out"] += out

        for t_ts in parsed["turn_timestamps"]:
            if t_ts >= week_cutoff:
                if not is_sub:
                    weekly_turns += 1
                chat_had_week_activity = True

        if chat_had_week_activity:
            if is_sub:
                weekly_subagents += 1
            else:
                weekly_chats += 1

    # Build recent main sessions list for selector
    recent_sessions = []
    for r in recent_main:
        age_sec = max(0, int(now - r["last_call_ts"]))
        age_lbl = "now" if age_sec < 60 else _fmt_age(age_sec).replace(" ago", "")
        recent_sessions.append({
            "id": r["conv_id"],
            "short_id": r["conv_id"][:8],
            "title": r.get("title") or r["conv_id"][:8],
            "age": age_lbl,
        })

    # Use explicitly requested session if present, else latest main user conversation
    active_raw = None
    if session_id:
        active_raw = next(
            (s for s in parsed_list if s["conv_id"] == session_id or s["conv_id"].startswith(session_id)),
            None,
        )
    if active_raw is None:
        active_raw = recent_main[0] if recent_main else (parsed_list[0] if parsed_list else None)

    active_sess = None
    if active_raw:
        model_display = _pretty_model_id(active_raw["model_raw"], model_labels)
        ctx_limit = _context_limit_for(model_display)
        last_ctx = active_raw["last_ctx_tokens"]
        last_in = active_raw["last_in"]
        last_cache = active_raw["last_cache"]
        idle_sec = max(0, int(now - active_raw["last_call_ts"]))
        ttl_rem = max(0, CACHE_TTL_SEC - idle_sec)
        ttl_str = f"{ttl_rem // 60:02d}:{ttl_rem % 60:02d}"
        cache_hit_pct = int(round((last_cache / last_ctx) * 100)) if last_ctx else 0

        if ttl_rem > 0 and cache_hit_pct >= 50:
            cache_state = "Warm"
            cache_detail = f"{cache_hit_pct}% hit · TTL {ttl_str}"
            cache_tone = "green"
        elif ttl_rem > 0:
            cache_state = "Active"
            cache_detail = f"{cache_hit_pct}% hit · TTL {ttl_str}"
            cache_tone = "amber"
        else:
            cache_state = "Cold"
            cache_detail = f"expired {_fmt_age(max(0, idle_sec - CACHE_TTL_SEC))}"
            cache_tone = "muted"

        ctx_pct = min(100, int(round((last_ctx / ctx_limit) * 100))) if ctx_limit else 0
        # Practical thresholds scaled to the model's context window
        warn_at = 200_000 if ctx_limit >= 1_000_000 else 80_000
        heavy_at = 400_000 if ctx_limit >= 1_000_000 else 140_000
        if last_ctx < warn_at:
            ctx_health = "Optimal"
            ctx_tone = "green"
            advice = ""
        elif last_ctx < heavy_at:
            ctx_health = "Elevated"
            ctx_tone = "amber"
            advice = "Context growing — consider /compact or a new chat soon"
        else:
            ctx_health = "Heavy"
            ctx_tone = "red"
            advice = "Heavy context — use /compact or start a new conversation"

        ctx_limit_fmt = "1M" if ctx_limit == 1_000_000 else _fmt_k(ctx_limit)

        active_sess = {
            "id": active_raw["conv_id"][:8],
            "model": model_display,
            "family": _model_family(model_display),
            "user_turns": active_raw["user_turns"],
            "api_calls": active_raw["api_calls"],
            "subagents": active_raw["subagents"],
            "ctx_tokens": last_ctx,
            "ctx_tokens_fmt": _fmt_k(last_ctx),
            "ctx_limit_fmt": ctx_limit_fmt,
            "ctx_pct": ctx_pct,
            "ctx_health": ctx_health,
            "ctx_tone": ctx_tone,
            "advice": advice,
            "last_in_fmt": _fmt_k(last_in),
            "last_cache_fmt": _fmt_k(last_cache),
            "cache_hit_pct": cache_hit_pct,
            "cache_state": cache_state,
            "cache_detail": cache_detail,
            "cache_tone": cache_tone,
            "sess_uncached_fmt": _fmt_k(active_raw["sess_uncached"]),
            "sess_cached_fmt": _fmt_k(active_raw["sess_cached"]),
            "sess_out_fmt": _fmt_k(active_raw["sess_out"]),
        }

    # Weekly summary payload
    weekly_total_in = weekly_uncached + weekly_cached
    weekly_total = weekly_total_in + weekly_out
    weekly_hit_pct = int(round((weekly_cached / weekly_total_in) * 100)) if weekly_total_in else 0
    max_day_tok = max(daily_tokens.values()) if daily_tokens else 0

    day_names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    daily_bars = []
    for d in day_keys:
        dk = d.isoformat()
        tok = daily_tokens[dk]
        daily_bars.append({
            "date": dk,
            "label": day_names[d.weekday()],
            "tokens": tok,
            "tokens_fmt": _fmt_k(tok),
            "calls": daily_calls[dk],
            "pct": int(round((tok / max_day_tok) * 100)) if max_day_tok > 0 else 0,
            "is_today": d == local_today,
        })

    by_family = []
    for fam, st in sorted(family_stats.items(), key=lambda kv: kv[1]["tokens"], reverse=True):
        share = int(round((st["tokens"] / weekly_total) * 100)) if weekly_total else 0
        by_family.append({
            "name": fam,
            "calls": st["calls"],
            "tokens_fmt": _fmt_k(st["tokens"]),
            "uncached_fmt": _fmt_k(st["uncached"]),
            "share_pct": share,
        })

    is_live = bool(ls_quota and ls_quota.get("is_live"))
    quota_ts = float((ls_quota or {}).get("timestamp", 0.0) or 0.0)
    cache_age_sec = max(0, int(now - quota_ts)) if quota_ts else 0

    return {
        "tier": tier_name,
        "groups": quota_groups,
        "pools": pool_cards,
        "active_session": active_sess,
        "recent_sessions": recent_sessions,
        "selected_session": session_id or "",
        "weekly": {
            "total_fmt": _fmt_k(weekly_total),
            "uncached_fmt": _fmt_k(weekly_uncached),
            "cached_fmt": _fmt_k(weekly_cached),
            "out_fmt": _fmt_k(weekly_out),
            "cache_hit_pct": weekly_hit_pct,
            "turns": weekly_turns,
            "calls": weekly_calls,
            "chats": weekly_chats,
            "subagents": weekly_subagents,
            "daily": daily_bars,
            "by_family": by_family,
        },
        "is_live": is_live,
        "cache_age": "" if is_live else (_fmt_age(cache_age_sec) if quota_ts else "offline"),
        "updated": datetime.now().strftime("%H:%M:%S"),
    }


HTML_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Antigravity Usage</title>
<style>
  :root {
    --bg: #ffffff;
    --surface: #f7f8fa;
    --surface-hover: #f0f2f5;
    --border: #e5e7eb;
    --border-subtle: #eff1f4;
    --text: #111827;
    --text-secondary: #4b5563;
    --muted: #6b7280;
    --track: #e5e7eb;
    --accent: #2563eb;
    --green: #16a34a;
    --green-bg: #f0fdf4;
    --green-bd: #bbf7d0;
    --amber: #d97706;
    --amber-bg: #fffbeb;
    --amber-bd: #fde68a;
    --red: #dc2626;
    --red-bg: #fef2f2;
    --red-bd: #fecaca;
    --muted-bg: #f3f4f6;
    --muted-bd: #e5e7eb;
    --bar-day: #cbd5e1;
    --bar-today: #2563eb;
  }

  [data-theme="dark"] {
    --bg: #111318;
    --surface: #181b22;
    --surface-hover: #1f232c;
    --border: #262a34;
    --border-subtle: #1f232c;
    --text: #f3f4f6;
    --text-secondary: #cbd5e1;
    --muted: #9ca3af;
    --track: #262a34;
    --accent: #60a5fa;
    --green: #22c55e;
    --green-bg: rgba(34, 197, 94, 0.12);
    --green-bd: rgba(34, 197, 94, 0.28);
    --amber: #f59e0b;
    --amber-bg: rgba(245, 158, 11, 0.12);
    --amber-bd: rgba(245, 158, 11, 0.28);
    --red: #ef4444;
    --red-bg: rgba(239, 68, 68, 0.12);
    --red-bd: rgba(239, 68, 68, 0.28);
    --muted-bg: #1f232c;
    --muted-bd: #2e3340;
    --bar-day: #334155;
    --bar-today: #60a5fa;
  }

  * { box-sizing: border-box; }
  html, body {
    margin: 0;
    padding: 0;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", Roboto, sans-serif;
    font-size: 12px;
    line-height: 1.45;
    -webkit-font-smoothing: antialiased;
  }

  .wrap {
    padding: 12px;
    display: flex;
    flex-direction: column;
    gap: 12px;
  }
  #content {
    display: flex;
    flex-direction: column;
    gap: 12px;
  }

  .num { font-variant-numeric: tabular-nums; }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }

  /* Top bar */
  .topbar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding: 0 2px;
  }
  .topbar-left {
    display: flex;
    align-items: center;
    gap: 6px;
    min-width: 0;
  }
  .topbar-right {
    display: flex;
    align-items: center;
    gap: 4px;
    flex-shrink: 0;
  }

  .pill {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 500;
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--text-secondary);
    white-space: nowrap;
  }
  .pill.green { color: var(--green); background: var(--green-bg); border-color: var(--green-bd); }
  .pill.amber { color: var(--amber); background: var(--amber-bg); border-color: var(--amber-bd); }
  .pill.red   { color: var(--red);   background: var(--red-bg);   border-color: var(--red-bd); }
  .pill.muted { color: var(--muted); background: var(--muted-bg); border-color: var(--muted-bd); }

  .dot {
    width: 6px;
    height: 6px;
    border-radius: 50%;
    background: currentColor;
    flex-shrink: 0;
  }

  .icon-btn {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 26px;
    height: 26px;
    border-radius: 6px;
    border: 1px solid var(--border);
    background: var(--bg);
    color: var(--text-secondary);
    cursor: pointer;
    padding: 0;
    transition: background 0.15s, color 0.15s;
  }
  .icon-btn:hover { background: var(--surface-hover); color: var(--text); }
  .icon-btn.spinning svg { animation: spin 0.7s linear infinite; }
  @keyframes spin { from { transform: rotate(0deg); } to { transform: rotate(360deg); } }

  /* Sections / cards */
  .section {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 11px 12px;
  }
  .section-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    margin-bottom: 9px;
  }
  .section-title {
    font-size: 11px;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    color: var(--muted);
  }
  .section-meta {
    font-size: 11px;
    color: var(--muted);
  }
  .sess-select {
    max-width: 175px;
    padding: 2px 6px;
    border-radius: 6px;
    border: 1px solid var(--border);
    background: var(--bg);
    color: var(--text-secondary);
    font-family: inherit;
    font-size: 11px;
    cursor: pointer;
    outline: none;
    text-overflow: ellipsis;
  }
  .sess-select:hover, .sess-select:focus {
    border-color: var(--accent);
    color: var(--text);
  }

  /* Quota groups & buckets */
  .quota-list {
    display: flex;
    flex-direction: column;
    gap: 10px;
  }
  .quota-group {
    display: flex;
    flex-direction: column;
    gap: 7px;
  }
  .quota-group + .quota-group {
    padding-top: 9px;
    border-top: 1px solid var(--border-subtle);
  }
  .quota-group-title {
    font-weight: 600;
    font-size: 12.5px;
    color: var(--text);
  }
  .quota-row {
    display: flex;
    flex-direction: column;
    gap: 3px;
  }
  .row-between {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    gap: 8px;
  }
  .quota-name {
    font-weight: 500;
    font-size: 11.5px;
    color: var(--text-secondary);
  }
  .quota-pct {
    font-weight: 600;
    font-size: 12px;
  }
  .tone-green { color: var(--green); }
  .tone-amber { color: var(--amber); }
  .tone-red   { color: var(--red); }
  .tone-muted { color: var(--muted); }

  .bar {
    width: 100%;
    height: 5px;
    border-radius: 999px;
    background: var(--track);
    overflow: hidden;
  }
  .bar-fill {
    height: 100%;
    border-radius: 999px;
    transition: width 0.3s ease;
  }
  .fill-green { background: var(--green); }
  .fill-amber { background: var(--amber); }
  .fill-red   { background: var(--red); }
  .fill-muted { background: var(--muted); }

  .sub {
    font-size: 11px;
    color: var(--muted);
  }
  .sub strong { color: var(--text-secondary); font-weight: 500; }

  /* Session */
  .model-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
    margin-bottom: 8px;
  }
  .model-name {
    font-size: 13px;
    font-weight: 600;
    color: var(--text);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .cache-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding: 6px 8px;
    margin-top: 8px;
    border-radius: 7px;
    background: var(--bg);
    border: 1px solid var(--border-subtle);
    font-size: 11px;
  }
  .advice {
    margin-top: 6px;
    font-size: 11px;
    color: var(--amber);
  }
  .advice.red { color: var(--red); }

  .stat-grid {
    display: grid;
    grid-template-columns: repeat(3, 1fr);
    gap: 6px;
    margin-top: 8px;
  }
  .stat {
    background: var(--bg);
    border: 1px solid var(--border-subtle);
    border-radius: 7px;
    padding: 6px 7px;
  }
  .stat-k {
    display: block;
    font-size: 10px;
    color: var(--muted);
    margin-bottom: 1px;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .stat-v {
    display: block;
    font-size: 12px;
    font-weight: 600;
    color: var(--text);
  }

  /* Weekly sparkline */
  .spark {
    display: grid;
    grid-template-columns: repeat(7, 1fr);
    gap: 5px;
    align-items: end;
    height: 44px;
    margin: 8px 0 4px;
    padding: 0 2px;
  }
  .spark-col {
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 4px;
    height: 100%;
    justify-content: flex-end;
  }
  .spark-bar {
    width: 100%;
    min-height: 3px;
    border-radius: 3px 3px 1px 1px;
    background: var(--bar-day);
    transition: height 0.25s ease;
  }
  .spark-bar.today { background: var(--bar-today); }
  .spark-lbl {
    font-size: 10px;
    color: var(--muted);
  }
  .spark-lbl.today { color: var(--text); font-weight: 600; }

  .family-list {
    display: flex;
    flex-direction: column;
    gap: 4px;
    margin-top: 8px;
    padding-top: 8px;
    border-top: 1px solid var(--border-subtle);
  }
  .family-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    font-size: 11px;
    color: var(--text-secondary);
  }

  .err-banner {
    padding: 8px 10px;
    border-radius: 8px;
    border: 1px solid var(--red-bd);
    background: var(--red-bg);
    color: var(--red);
    font-size: 11px;
  }
</style>
</head>
<body>
<div class="wrap">
  <div class="topbar">
    <div class="topbar-left">
      <span id="status-pill" class="pill muted"><span class="dot"></span>Connecting</span>
      <span id="updated-at" class="sub num"></span>
    </div>
    <div class="topbar-right">
      <button id="btn-refresh" class="icon-btn" title="Refresh now" aria-label="Refresh">
        <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <path d="M21 12a9 9 0 1 1-2.64-6.36"/><polyline points="21 3 21 9 15 9"/>
        </svg>
      </button>
      <button id="btn-theme" class="icon-btn" title="Toggle Light/Dark theme" aria-label="Toggle theme">
        <svg id="theme-icon" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/>
        </svg>
      </button>
    </div>
  </div>
  <div id="content">
    <div class="section sub">Loading telemetry…</div>
  </div>
</div>

<script>
// Theme: default to light to match Antigravity, remember user override
const THEME_KEY = 'antigravity_usage_theme';
function applyTheme(t) {
  document.documentElement.setAttribute('data-theme', t);
  const icon = document.getElementById('theme-icon');
  if (t === 'dark') {
    icon.innerHTML = '<circle cx="12" cy="12" r="5"/><line x1="12" y1="1" x2="12" y2="3"/><line x1="12" y1="21" x2="12" y2="23"/><line x1="4.22" y1="4.22" x2="5.64" y2="5.64"/><line x1="18.36" y1="18.36" x2="19.78" y2="19.78"/><line x1="1" y1="12" x2="3" y2="12"/><line x1="21" y1="12" x2="23" y2="12"/><line x1="4.22" y1="19.78" x2="5.64" y2="18.36"/><line x1="18.36" y1="5.64" x2="19.78" y2="4.22"/>';
  } else {
    icon.innerHTML = '<path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/>';
  }
}
const savedTheme = localStorage.getItem(THEME_KEY) || 'light';
applyTheme(savedTheme);
document.getElementById('btn-theme').addEventListener('click', () => {
  const cur = document.documentElement.getAttribute('data-theme') || 'light';
  const next = cur === 'dark' ? 'light' : 'dark';
  localStorage.setItem(THEME_KEY, next);
  applyTheme(next);
});

let inFlight = false;
let pollTimer = null;
let selectedSession = '';

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function render(data) {
  const pill = document.getElementById('status-pill');
  const upd = document.getElementById('updated-at');
  if (data.is_live) {
    pill.className = 'pill green';
    pill.innerHTML = '<span class="dot"></span>Live';
  } else {
    pill.className = 'pill amber';
    pill.innerHTML = `<span class="dot"></span>Cached · ${esc(data.cache_age || 'offline')}`;
  }
  upd.textContent = data.updated || '';

  // 1. Official Quotas (Weekly + 5h grouped)
  const groups = data.groups || [];
  const quotasHtml = groups.map(g => {
    const bucketsHtml = (g.buckets || []).map(b => {
      const resetTxt = (b.reset_in === 'Full' || b.reset_in === 'Offline')
        ? esc(b.reset_in)
        : `Reset <strong>${esc(b.reset_in)}</strong>`;
      const burnTxt = b.burn
        ? `<span class="num tone-${esc(b.burn.tone)}" style="font-size:10.5px;">${esc(b.burn.label)}</span>`
        : '';
      return `
        <div class="quota-row">
          <div class="row-between">
            <span class="quota-name">${esc(b.label)}</span>
            <span class="quota-pct num tone-${esc(b.tone)}">${b.pct}%</span>
          </div>
          <div class="bar"><div class="bar-fill fill-${esc(b.tone)}" style="width:${Math.max(0, Math.min(100, b.pct))}%"></div></div>
          <div class="row-between sub">
            <span class="num">${resetTxt}</span>
            ${burnTxt}
          </div>
        </div>
      `;
    }).join('');
    return `
      <div class="quota-group">
        <div class="quota-group-title" title="${esc(g.description || '')}">${esc(g.name)}</div>
        ${bucketsHtml}
      </div>
    `;
  }).join('');

  const tierHtml = data.tier ? `<span class="section-meta">${esc(data.tier)}</span>` : '';

  // 2. Active Session
  let sessHtml = '';
  const s = data.active_session;
  const recent = data.recent_sessions || [];
  if (s) {
    const adviceHtml = s.advice ? `<div class="advice ${s.ctx_tone === 'red' ? 'red' : ''}">${esc(s.advice)}</div>` : '';
    let headRight = `<span class="section-meta mono">${esc(s.id)}</span>`;
    if (recent.length > 1) {
      const opts = [
        `<option value="" ${selectedSession === '' ? 'selected' : ''}>Auto · ${esc(s.id)}</option>`,
        ...recent.map(r => {
          const sel = selectedSession === r.id ? 'selected' : '';
          return `<option value="${esc(r.id)}" ${sel}>${esc(r.title)} (${esc(r.age)})</option>`;
        }),
      ].join('');
      headRight = `<select id="sess-select" class="sess-select" title="Switch inspected session">${opts}</select>`;
    }
    sessHtml = `
      <div class="section">
        <div class="section-head">
          <span class="section-title">Active Session</span>
          ${headRight}
        </div>
        <div class="model-row">
          <span class="model-name" title="${esc(s.model)}">${esc(s.model)}</span>
          <span class="pill ${esc(s.ctx_tone)}"><span class="dot"></span>${esc(s.ctx_health)}</span>
        </div>
        <div class="row-between sub" style="margin-bottom:4px;">
          <span>Context</span>
          <span class="num"><strong>${esc(s.ctx_tokens_fmt)}</strong> / ${esc(s.ctx_limit_fmt)} (${s.ctx_pct}%)</span>
        </div>
        <div class="bar"><div class="bar-fill fill-${esc(s.ctx_tone)}" style="width:${s.ctx_pct}%"></div></div>
        ${adviceHtml}
        <div class="cache-row">
          <span class="tone-${esc(s.cache_tone)}" style="font-weight:600; display:inline-flex; align-items:center; gap:5px;">
            <span class="dot"></span>Cache ${esc(s.cache_state)}
          </span>
          <span class="sub num">${esc(s.cache_detail)}</span>
        </div>
        <div class="stat-grid">
          <div class="stat"><span class="stat-k">New input</span><span class="stat-v num">${esc(s.last_in_fmt)}</span></div>
          <div class="stat"><span class="stat-k">Cache read</span><span class="stat-v num">${esc(s.last_cache_fmt)}</span></div>
          <div class="stat"><span class="stat-k">Turns / Calls</span><span class="stat-v num">${s.user_turns} / ${s.api_calls}</span></div>
          <div class="stat"><span class="stat-k">Uncached sum</span><span class="stat-v num">${esc(s.sess_uncached_fmt)}</span></div>
          <div class="stat"><span class="stat-k">Cached sum</span><span class="stat-v num">${esc(s.sess_cached_fmt)}</span></div>
          <div class="stat"><span class="stat-k">Output sum</span><span class="stat-v num">${esc(s.sess_out_fmt)}</span></div>
        </div>
      </div>
    `;
  }

  // 3. Weekly Usage (Last 7 Days)
  const w = data.weekly || {};
  const sparkHtml = (w.daily || []).map(d => {
    const h = d.tokens > 0 ? Math.max(12, d.pct) : 6;
    const tip = `${d.date}: ${d.tokens_fmt} tokens (${d.calls} calls)`;
    return `
      <div class="spark-col" title="${esc(tip)}">
        <div class="spark-bar ${d.is_today ? 'today' : ''}" style="height:${h}%"></div>
        <span class="spark-lbl ${d.is_today ? 'today' : ''}">${esc(d.label)}</span>
      </div>
    `;
  }).join('');

  const famHtml = (w.by_family || []).length
    ? `<div class="family-list">${w.by_family.map(f => `
        <div class="family-row">
          <span>${esc(f.name)} <span class="sub">(${f.calls} calls)</span></span>
          <span class="num"><strong>${esc(f.tokens_fmt)}</strong> <span class="sub">· ${f.share_pct}%</span></span>
        </div>
      `).join('')}</div>`
    : '';

  const weeklyMeta = (w.subagents || 0) > 0
    ? `${w.chats || 0} chats · ${w.subagents} sub`
    : `${w.chats || 0} chats · ${w.turns || 0} turns`;
  const weeklyTip = `${w.chats || 0} main chats · ${w.subagents || 0} subagent/background runs · ${w.turns || 0} user turns · ${w.calls || 0} API calls`;

  const weeklyHtml = `
    <div class="section">
      <div class="section-head">
        <span class="section-title">Weekly Activity (7d)</span>
        <span class="section-meta num" title="${esc(weeklyTip)}">${esc(weeklyMeta)}</span>
      </div>
      <div class="stat-grid" style="margin-top:0;">
        <div class="stat"><span class="stat-k">Total tokens</span><span class="stat-v num">${esc(w.total_fmt || '0')}</span></div>
        <div class="stat"><span class="stat-k">Uncached</span><span class="stat-v num">${esc(w.uncached_fmt || '0')}</span></div>
        <div class="stat"><span class="stat-k">Cache hit</span><span class="stat-v num">${w.cache_hit_pct || 0}%</span></div>
      </div>
      <div class="spark">${sparkHtml}</div>
      ${famHtml}
    </div>
  `;

  document.getElementById('content').innerHTML = `
    <div class="section">
      <div class="section-head">
        <span class="section-title">Quotas</span>
        ${tierHtml}
      </div>
      <div class="quota-list">${quotasHtml}</div>
    </div>
    ${sessHtml}
    ${weeklyHtml}
  `;

  const selEl = document.getElementById('sess-select');
  if (selEl) {
    selEl.addEventListener('change', (e) => {
      selectedSession = e.target.value || '';
      e.target.blur();
      refreshData(false);
    });
  }
}

async function refreshData(force = false) {
  if (inFlight) return;
  if (!force && document.activeElement && document.activeElement.id === 'sess-select') {
    scheduleNext();
    return;
  }
  inFlight = true;
  const btn = document.getElementById('btn-refresh');
  if (force) btn.classList.add('spinning');

  const params = new URLSearchParams();
  if (force) params.set('force', '1');
  if (selectedSession) params.set('session', selectedSession);
  const qs = params.toString();
  const url = qs ? `/api/telemetry?${qs}` : '/api/telemetry';

  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 4000);
  try {
    const res = await fetch(url, {
      cache: 'no-store',
      signal: ctrl.signal,
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    render(data);
  } catch (err) {
    const pill = document.getElementById('status-pill');
    pill.className = 'pill red';
    pill.innerHTML = '<span class="dot"></span>Disconnected';
    if (!document.getElementById('content').querySelector('.section')) {
      document.getElementById('content').innerHTML = `<div class="err-banner">Connection error: ${esc(err.message || err)}</div>`;
    }
  } finally {
    clearTimeout(timer);
    inFlight = false;
    btn.classList.remove('spinning');
    scheduleNext();
  }
}

function scheduleNext() {
  if (pollTimer) clearTimeout(pollTimer);
  if (document.hidden) return;
  pollTimer = setTimeout(() => refreshData(false), 3000);
}

document.getElementById('btn-refresh').addEventListener('click', () => refreshData(true));
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) refreshData(false);
});

refreshData(false);
</script>
</body>
</html>
"""


class UsageHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class UsageHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        req_path = parsed.path
        if req_path in ("/", "/index.html"):
            body = HTML_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)
        elif req_path in ("/api/telemetry", "/api/status"):
            qs = parse_qs(parsed.query)
            force = qs.get("force", ["0"])[0] in ("1", "true", "yes")
            session_id = qs.get("session", [""])[0].strip() or None
            data = collect_telemetry(force_quota=force, session_id=session_id)
            body = json.dumps(data).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        pass


def print_cli() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    data = collect_telemetry(force_quota=True)
    badge = "LIVE" if data.get("is_live") else f"CACHED ({data.get('cache_age')})"
    print("─" * 68)
    print(f"  ANTIGRAVITY USAGE  ·  {badge}  ·  {data.get('updated')}")
    print("─" * 68)
    for g in data.get("groups", []):
        print(f"  {g['name']}")
        for b in g.get("buckets", []):
            reset_s = b["reset_in"] if b["reset_in"] in ("Full", "Offline") else f"Reset {b['reset_in']}"
            print(f"    {b['label']:14} [{b['bar']}] {b['pct']:5.1f}%  · {reset_s}")
    sess = data.get("active_session")
    if sess:
        print("─" * 68)
        print(f"  Session:  {sess['model']} ({sess['id']}) · {sess['ctx_health']}")
        print(f"  Context:  {sess['ctx_tokens_fmt']} / {sess['ctx_limit_fmt']} ({sess['ctx_pct']}%)")
        print(f"  Cache:    {sess['cache_state']} ({sess['cache_detail']})")
        print(f"  Metrics:  {sess['user_turns']} turns · {sess['api_calls']} calls · {sess['subagents']} subagents")
    w = data.get("weekly") or {}
    print("─" * 68)
    print(f"  Weekly 7d: {w.get('total_fmt')} total · {w.get('uncached_fmt')} uncached · {w.get('cache_hit_pct')}% hit · {w.get('chats')} chats · {w.get('subagents')} sub")
    print("─" * 68)


def main() -> None:
    if "--cli" in sys.argv:
        print_cli()
        return

    port = int(
        os.environ.get("ANTIGRAVITY_SIDECAR_WEB_PORT")
        or os.environ.get("PORT")
        or DEFAULT_PORT
    )
    server = UsageHTTPServer(("127.0.0.1", port), UsageHandler)
    print(f"Antigravity Usage listening on http://127.0.0.1:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
