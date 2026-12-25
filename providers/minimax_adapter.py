"""MiniMax Code adapter (~/.minimax/v2/sqlite/runtime-state.sqlite + session messages.jsonl)."""
from __future__ import annotations

import json
import os

from .base import (
    BaseProvider,
    UnifiedSession,
    clean_user_text,
    extract_block_text,
    parse_ts,
    query_ro,
    short_title,
    tail_lines,
)


class MiniMaxAdapter(BaseProvider):
    name = "minimax"
    label = "MiniMax"
    capabilities = ["read"]

    def __init__(self, base_dir: str | None = None) -> None:
        self.base_dir = base_dir or os.path.expanduser("~/.minimax")
        self.db_path = os.path.join(self.base_dir, "v2", "sqlite", "runtime-state.sqlite")
        self.sessions_root = os.path.join(self.base_dir, "v2", "sessions")

    def discover_projects(self) -> list[str]:
        return []

    def list_sessions(self, limit: int = 50) -> list[UnifiedSession]:
        if not os.path.exists(self.db_path):
            return []
        rows = query_ro(
            self.db_path,
            "SELECT session_id, title, workspace_dir, status, archived, updated_at_ms, history_relative_dir, error_message "
            "FROM local_runtime_sessions WHERE archived=0 ORDER BY updated_at_ms DESC LIMIT ?",
            (limit,),
        )
        out: list[UnifiedSession] = []
        for sid, title, ws_dir, status, archived, updated_ms, hrd, err in rows:
            last_agent, last_user, turn_id = self._read_last_pair(hrd)
            updated = (updated_ms or 0) / 1000.0
            st_low = str(status or "").lower()
            st = "running" if st_low in ("running", "in_progress", "busy") else ("failed" if st_low == "error" else "idle")
            msg_text = last_agent or (err if st == "failed" else "") or ""
            out.append(UnifiedSession(
                uid=f"{self.name}:{sid}",
                provider=self.name,
                session_id=sid,
                title=(title or "").strip() or short_title(last_user, fallback=f"MiniMax · {sid[-8:]}"),
                cwd=ws_dir or "",
                status=st,
                updated_at=updated,
                turn_id=turn_id or f"ts:{int(updated)}",
                last_agent_message=msg_text[:8000],
                last_user_message=(last_user or "")[:4000],
                capabilities=["read"],
                extra={"history_relative_dir": hrd or "", "runtime_status": status or "", "error_message": err or ""},
            ))
        out.sort(key=lambda s: s.updated_at, reverse=True)
        return out

    def _messages_path(self, history_relative_dir: str) -> str | None:
        if not history_relative_dir:
            return None
        p = os.path.join(self.sessions_root, history_relative_dir, "messages.jsonl")
        return p if os.path.exists(p) else None

    def _read_last_pair(self, hrd: str) -> tuple[str, str, str]:
        p = self._messages_path(hrd)
        if not p:
            return "", "", ""
        last_agent, last_user, turn_id = "", "", ""
        for line in tail_lines(p, max_bytes=524288):
            try:
                d = json.loads(line)
            except Exception:
                continue
            msg = d.get("message") or {}
            role = msg.get("role")
            if role not in ("user", "assistant"):
                continue
            if msg.get("display") is False:
                continue
            txt = extract_block_text(msg.get("content")) if isinstance(msg.get("content"), list) else str(msg.get("content") or "")
            if role == "user":
                txt = clean_user_text(txt)
                if txt:
                    last_user = txt
                    turn_id = d.get("turn_id") or turn_id
            else:
                if txt:
                    last_agent = txt
                    turn_id = d.get("turn_id") or turn_id
        return last_agent, last_user, turn_id

    def get_session_messages(self, session_id: str, limit: int = 20) -> list[dict]:
        rows = query_ro(
            self.db_path,
            "SELECT history_relative_dir FROM local_runtime_sessions WHERE session_id=? LIMIT 1",
            (session_id,),
        )
        if not rows:
            return []
        p = self._messages_path(rows[0][0])
        if not p:
            return []
        msgs: list[dict] = []
        for line in tail_lines(p, max_bytes=3 * 1024 * 1024):
            try:
                d = json.loads(line)
            except Exception:
                continue
            msg = d.get("message") or {}
            role = msg.get("role")
            if role not in ("user", "assistant") or msg.get("display") is False:
                continue
            c = msg.get("content")
            txt = extract_block_text(c) if isinstance(c, (list, dict)) else str(c or "")
            if role == "user":
                txt = clean_user_text(txt)
            if txt.strip():
                ts = parse_ts(msg.get("timestamp"))
                msgs.append({"role": role, "text": txt[:12000], "ts": ts, "turn_id": d.get("turn_id") or ""})
        return msgs[-limit:]

    def send_message(self, session_id: str, message: str, cwd: str | None = None, dry_run: bool = False) -> tuple[bool, str]:
        if dry_run:
            return True, json.dumps({"dry_run": True, "read_only": True, "message": message}, ensure_ascii=False)
        return False, "MiniMax 会话为只读展示（多端远程交互请直接在 MiniMax Code 客户端内对话）。"

    def spawn_task(self, cwd: str, prompt: str, worktree: bool = False, dry_run: bool = False) -> tuple[bool, str]:
        if dry_run:
            return True, json.dumps({"dry_run": True, "read_only": True}, ensure_ascii=False)
        return False, "MiniMax 会话不支持从 Helm 直接新建。"

    def _session_dir_from_id(self, session_id: str) -> str | None:
        rows = query_ro(
            self.db_path,
            "SELECT history_relative_dir FROM local_runtime_sessions WHERE session_id=? LIMIT 1",
            (session_id,),
        ) if os.path.exists(self.db_path) else []
        return rows[0][0] if rows else None
