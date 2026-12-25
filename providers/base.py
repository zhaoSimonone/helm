"""Base data model and safe read-only I/O helpers for all Agent providers.

Hard safety rules enforced here:
- All third-party SQLite databases are opened with `file:<path>?mode=ro` first.
  If WAL/SHM sidecar creation prevents read-only opening, we fall back to a
  normal connection with `PRAGMA query_only=ON` (still zero writes, and WAL
  content remains visible). `immutable=1` is NEVER used.
- No provider method ever writes to any Agent's SQLite DB or JSONL log.
- All outbound message commands support `dry_run` (or env HELM_DRY_RUN=1).
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field, asdict
from datetime import datetime
from typing import Any
from urllib.parse import quote

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

import sys
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)
from rules import classify_agent_message  # noqa: E402


@dataclass
class UnifiedProject:
    path: str
    name: str
    providers: list[str] = field(default_factory=list)
    subdirs: list[str] = field(default_factory=list)
    session_count: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class UnifiedSession:
    uid: str
    provider: str
    session_id: str
    title: str
    cwd: str
    status: str
    updated_at: float
    turn_id: str = ""
    last_agent_message: str = ""
    last_user_message: str = ""
    capabilities: list[str] = field(default_factory=lambda: ["read"])
    extra: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.uid:
            self.uid = f"{self.provider}:{self.session_id}"

    def to_dict(self) -> dict:
        return asdict(self)


def env_dry_run() -> bool:
    return os.environ.get("HELM_DRY_RUN", "").strip() in ("1", "true", "yes")


def open_sqlite_ro(path: str) -> sqlite3.Connection:
    """Open SQLite strictly read-only, reading WAL; never immutable=1."""
    abs_path = os.path.abspath(path)
    uri = f"file:{quote(abs_path)}?mode=ro"
    try:
        con = sqlite3.connect(uri, uri=True, timeout=5)
        con.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
        return con
    except sqlite3.OperationalError:
        try:
            con.close()  # type: ignore[possibly-undefined]
        except Exception:
            pass
    con = sqlite3.connect(abs_path, timeout=5)
    con.execute("PRAGMA query_only=ON")
    con.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
    return con


def query_ro(db_path: str, sql: str, args: tuple | list = (), retries: int = 3) -> list[tuple]:
    last_err: Exception | None = None
    for attempt in range(retries):
        con = None
        try:
            con = open_sqlite_ro(db_path)
            try:
                return con.execute(sql, args).fetchall()
            finally:
                con.close()
        except sqlite3.OperationalError as e:
            last_err = e
            time.sleep(0.3 * (attempt + 1))
    if last_err:
        raise last_err
    return []


def parse_ts(value: Any) -> float:
    """Normalize ISO8601 string or epoch seconds/ms (int/float/str) to float seconds."""
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        v = float(value)
        return v / 1000.0 if v > 1e11 else v
    s = str(value).strip()
    if not s:
        return 0.0
    if re.fullmatch(r"\d+(\.\d+)?", s):
        v = float(s)
        return v / 1000.0 if v > 1e11 else v
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return 0.0


def extract_block_text(content: Any) -> str:
    """Extract human-readable text blocks, ignoring thinking / tool payloads."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                t = item.get("type")
                if t in ("text", "input_text", "output_text") or (t is None and "text" in item):
                    txt = item.get("text")
                    if isinstance(txt, str) and txt:
                        parts.append(txt)
        return "\n".join(parts).strip()
    if isinstance(content, dict):
        if isinstance(content.get("text"), str):
            return content["text"]
        return extract_block_text(content.get("content"))
    return ""


_SYSTEM_REMINDER_RE = re.compile(r"<system-reminder\b[^>]*>.*?</system-reminder>", re.S | re.I)
_USER_QUERY_RE = re.compile(r"<user_query>(.*?)</user_query>", re.S | re.I)
_WORKING_DIR_RE = re.compile(r"<working_directory>(.*?)</working_directory>", re.S | re.I)


def clean_user_text(text: str, max_len: int = 8000) -> str:
    """Strip wrapper system-reminder noise; prefer <user_query> content when present."""
    if not text:
        return ""
    m = _USER_QUERY_RE.search(text)
    if m:
        cleaned = m.group(1).strip().lstrip(".、 \t\r\n:：").strip()
    else:
        cleaned = _SYSTEM_REMINDER_RE.sub("", text).strip()
        # Drop Codex attachment header blocks like "# Files mentioned by the user:" section headers
        if cleaned.startswith("# Files mentioned by the user:"):
            # Keep trailing real prompt if present after markdown block, else strip the header line
            cleaned = re.sub(r"^# Files mentioned by the user:\s*\n+", "", cleaned)
            cleaned = re.sub(r"^## [^\n]+\n", "", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned[:max_len]


def short_title(text: str, fallback: str = "未命名会话", max_len: int = 36) -> str:
    clean = re.sub(r"\s+", " ", (text or "").strip())
    clean = clean.lstrip("#").strip()
    if not clean:
        return fallback
    return clean[:max_len] + ("..." if len(clean) > max_len else "")


def tail_lines(path: str, max_bytes: int = 524288) -> list[str]:
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
            data = f.read()
        lines = data.decode("utf-8", errors="replace").splitlines()
        if size > max_bytes and lines:
            lines = lines[1:]
        return lines
    except OSError:
        return []


def read_jsonl_tail_records(path: str, max_records: int = 120, max_bytes: int = 1048576) -> list[dict]:
    out: list[dict] = []
    for line in reversed(tail_lines(path, max_bytes=max_bytes)):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                out.append(obj)
                if len(out) >= max_records:
                    break
        except Exception:
            continue
    out.reverse()
    return out


def list_subdirs(path: str, limit: int = 200) -> list[str]:
    try:
        entries = []
        for name in os.listdir(path):
            if name.startswith("."):
                continue
            full = os.path.join(path, name)
            if os.path.isdir(full):
                entries.append(name)
        return sorted(entries)[:limit]
    except OSError:
        return []


def resolve_slug_path(slug: str) -> str:
    """Best-effort decode of '-'-joined project slug (handles underscores & hyphens).

    Greedy longest directory-name match walking the real filesystem.
    """
    clean = slug.lstrip("-")
    parts = clean.split("-")
    cur = "/"
    i = 0
    while i < len(parts):
        # Find the longest join of parts[i:j] that exists as a directory under cur
        best_j = None
        best_path = None
        try:
            children = os.listdir(cur)
        except OSError:
            children = []
        lower_map = {c.lower(): c for c in children}
        for j in range(len(parts), i, -1):
            candidate = "-".join(parts[i:j])
            cand_low = candidate.lower().replace("_", "-")
            # Exact match first, then case/underscore-insensitive match
            if candidate in children and os.path.isdir(os.path.join(cur, candidate)):
                best_j, best_path = j, os.path.join(cur, candidate)
                break
            matched = None
            for c_low, c_real in lower_map.items():
                if c_low.replace("_", "-") == cand_low:
                    full = os.path.join(cur, c_real)
                    if os.path.isdir(full):
                        matched = full
                        break
            if matched:
                best_j, best_path = j, matched
                break
        if best_path is not None:
            cur = best_path
            i = best_j
        else:
            cur = os.path.join(cur, parts[i])
            i += 1
    return cur


def build_unified_projects(providers_paths: dict[str, list[str]], sessions: list[UnifiedSession], limit_per: int = 60) -> list[UnifiedProject]:
    proj_map: dict[str, dict] = {}
    for pname, paths in providers_paths.items():
        for p in paths:
            if not p or not os.path.isdir(p):
                continue
            p = os.path.realpath(p) if os.path.isdir(p) else p
            entry = proj_map.setdefault(p, {"providers": set()})
            entry["providers"].add(pname)
    home = os.path.expanduser("~")
    for s in sessions:
        if s.cwd and os.path.isdir(s.cwd):
            p = os.path.realpath(s.cwd)
            # Keep hidden tool-internal workspaces (e.g. ~/.minimax/sessions/...) out of project tree aggregation
            if "/." in p[len(home):] or p.startswith(os.path.join(home, ".minimax")):
                continue
            entry = proj_map.setdefault(p, {"providers": set()})
            entry["providers"].add(s.provider)
            entry["count"] = entry.get("count", 0) + 1
    result = []
    for p, info in proj_map.items():
        if p == home and not info.get("count", 0):
            continue
        result.append(UnifiedProject(
            path=p,
            name=os.path.basename(p.rstrip("/")) or p,
            providers=sorted(info["providers"]),
            subdirs=list_subdirs(p),
            session_count=info.get("count", 0),
        ))
    result.sort(key=lambda x: (x.path == home, -x.session_count, x.name.lower()))
    return result[:limit_per]


class BaseProvider(ABC):
    name: str = ""
    label: str = ""
    capabilities: list[str] = ["read"]

    @abstractmethod
    def discover_projects(self) -> list[str]:
        """Return known project root paths for this Agent."""

    @abstractmethod
    def list_sessions(self, limit: int = 50) -> list[UnifiedSession]:
        """Return recent sessions sorted by updated_at descending."""

    @abstractmethod
    def get_session_messages(self, session_id: str, limit: int = 20) -> list[dict]:
        """Return latest messages [{"role": "user|assistant", "text": ..., "ts": ...}] chronological."""

    @abstractmethod
    def send_message(self, session_id: str, message: str, cwd: str | None = None, dry_run: bool = False) -> tuple[bool, str]:
        """Append/queue a message into an existing session."""

    @abstractmethod
    def spawn_task(self, cwd: str, prompt: str, worktree: bool = False, dry_run: bool = False) -> tuple[bool, str]:
        """Create a new session in cwd and execute prompt."""

    def resolve_session_file(self, session_id: str) -> str | None:
        return None

    def to_public(self) -> dict:
        return {
            "name": self.name,
            "label": self.label or self.name,
            "capabilities": list(self.capabilities),
        }
