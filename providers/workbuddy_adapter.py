"""WorkBuddy / WorkBuddy AI adapter (~/.workbuddy-ai/projects and ~/.workbuddy/projects)."""
from __future__ import annotations

import glob
import json
import os
import subprocess
import time

from .base import (
    BaseProvider,
    ROOT_DIR,
    UnifiedSession,
    classify_agent_message,
    clean_user_text,
    env_dry_run,
    extract_block_text,
    parse_ts,
    read_jsonl_tail_records,
    short_title,
)

DEFAULT_CB_BIN = "/Applications/WorkBuddy AI.app/Contents/Resources/app.asar.unpacked/cli/bin/codebuddy"


class WorkBuddyAdapter(BaseProvider):
    name = "workbuddy"
    label = "WorkBuddy"
    capabilities = ["read", "send", "spawn", "worktree"]

    def __init__(self, roots: list[str] | None = None, cb_bin: str | None = None) -> None:
        self.roots = roots or [os.path.expanduser("~/.workbuddy-ai/projects"), os.path.expanduser("~/.workbuddy/projects")]
        self.cb_bin = cb_bin or os.environ.get("HELM_CB_BIN") or (DEFAULT_CB_BIN if os.path.exists(DEFAULT_CB_BIN) else "codebuddy")
        self.log_dir = os.path.join(ROOT_DIR, "data", "logs")

    def _files(self) -> list[str]:
        seen: dict[str, str] = {}
        for root in self.roots:
            for p in glob.glob(os.path.join(root, "*", "*.jsonl")):
                sid = os.path.splitext(os.path.basename(p))[0]
                prev = seen.get(sid)
                if not prev or os.path.getmtime(p) > os.path.getmtime(prev):
                    seen[sid] = p
        return sorted(seen.values(), key=lambda p: os.path.getmtime(p), reverse=True)

    def discover_projects(self) -> list[str]:
        import re
        paths = set()
        cwd_re = re.compile(r'"cwd"\s*:\s*"([^"]+)"')
        for f in self._files()[:200]:
            try:
                with open(f, "r", encoding="utf-8", errors="replace") as fh:
                    head = fh.read(16384)
                m = cwd_re.search(head)
                if m:
                    paths.add(m.group(1))
            except OSError:
                continue
        return sorted(p for p in paths if os.path.isdir(p))

    def _parse_file(self, path: str) -> UnifiedSession:
        records = read_jsonl_tail_records(path, max_records=220, max_bytes=2 * 1024 * 1024)
        session_id = os.path.splitext(os.path.basename(path))[0]
        cwd = ""
        last_user = ""
        last_agent = ""
        last_user_idx = -1
        last_agent_idx = -1
        last_tool_idx = -1
        turn_id = ""
        last_ts = 0.0
        for i, r in enumerate(records):
            if r.get("sessionId"):
                session_id = r["sessionId"]
            if r.get("cwd"):
                cwd = r["cwd"]
            ts = parse_ts(r.get("timestamp"))
            if ts > last_ts:
                last_ts = ts
            t = r.get("type")
            if t in ("function_call", "function_call_result", "tool"):
                last_tool_idx = i
            elif t == "message" and r.get("role") == "user":
                txt = clean_user_text(extract_block_text(r.get("content")))
                if txt:
                    last_user = txt
                    last_user_idx = i
                    turn_id = r.get("id") or turn_id
            elif t == "message" and r.get("role") == "assistant":
                txt = extract_block_text(r.get("content")) or (r.get("text") if isinstance(r.get("text"), str) else "")
                if txt:
                    last_agent = txt
                    last_agent_idx = i
                    turn_id = r.get("id") or turn_id

        mtime = os.path.getmtime(path) if os.path.exists(path) else 0.0
        now = time.time()
        updated = max(mtime, last_ts)
        origin_root = os.path.basename(os.path.dirname(os.path.dirname(path)))

        if (last_tool_idx > last_agent_idx or last_user_idx > last_agent_idx) and now - mtime < 30:
            status = "running"
        elif not last_agent:
            status = "running" if now - mtime < 30 else "idle"
        else:
            status = classify_agent_message(last_agent)

        return UnifiedSession(
            uid=f"{self.name}:{session_id}",
            provider=self.name,
            session_id=session_id,
            title=short_title(last_user, fallback=f"WorkBuddy · {session_id[:8]}"),
            cwd=cwd,
            status=status,
            updated_at=updated or now,
            turn_id=turn_id or f"ts:{int(updated)}",
            last_agent_message=(last_agent or "")[:8000],
            last_user_message=(last_user or "")[:4000],
            capabilities=list(self.capabilities),
            extra={"origin_root": origin_root, "file": path},
        )

    def list_sessions(self, limit: int = 50) -> list[UnifiedSession]:
        out = []
        for f in self._files()[:limit]:
            try:
                out.append(self._parse_file(f))
            except Exception:
                continue
        out.sort(key=lambda s: s.updated_at, reverse=True)
        return out[:limit]

    def resolve_session_file(self, session_id: str) -> str | None:
        for f in self._files():
            if os.path.splitext(os.path.basename(f))[0] == session_id:
                return f
        return None

    def get_session_messages(self, session_id: str, limit: int = 20) -> list[dict]:
        path = self.resolve_session_file(session_id)
        if not path:
            return []
        msgs: list[dict] = []
        for r in read_jsonl_tail_records(path, max_records=500, max_bytes=4 * 1024 * 1024):
            if r.get("type") != "message" or r.get("role") not in ("user", "assistant"):
                continue
            role = r["role"]
            txt = extract_block_text(r.get("content"))
            if role == "user":
                txt = clean_user_text(txt)
            if txt.strip():
                msgs.append({"role": role, "text": txt[:12000], "ts": parse_ts(r.get("timestamp"))})
        return msgs[-limit:]

    def build_send_command(self, session_id: str, message: str) -> list[str]:
        return [self.cb_bin, "-p", "--resume", session_id, "--output-format", "stream-json", message]

    def send_message(self, session_id: str, message: str, cwd: str | None = None, dry_run: bool = False) -> tuple[bool, str]:
        argv = self.build_send_command(session_id, message)
        run_cwd = cwd if cwd and os.path.isdir(cwd) else None
        if dry_run or env_dry_run():
            return True, json.dumps({"dry_run": True, "argv": argv, "cwd": run_cwd}, ensure_ascii=False)
        os.makedirs(self.log_dir, exist_ok=True)
        log_path = os.path.join(self.log_dir, f"cb_send_{int(time.time())}.log")
        try:
            log_f = open(log_path, "a", encoding="utf-8")
            proc = subprocess.Popen(
                argv, cwd=run_cwd, stdin=subprocess.DEVNULL, stdout=log_f, stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            return True, json.dumps({"queued_async": True, "pid": proc.pid, "log": log_path}, ensure_ascii=False)
        except Exception as e:
            return False, str(e)

    def build_spawn_command(self, cwd: str, prompt: str, worktree: bool = False) -> list[str]:
        argv = [self.cb_bin, "-p", "--output-format", "stream-json"]
        if worktree:
            argv.append("--worktree")
        argv.append(prompt)
        return argv

    def spawn_task(self, cwd: str, prompt: str, worktree: bool = False, dry_run: bool = False) -> tuple[bool, str]:
        argv = self.build_spawn_command(cwd, prompt, worktree)
        if dry_run or env_dry_run():
            return True, json.dumps({"dry_run": True, "argv": argv, "cwd": cwd}, ensure_ascii=False)
        if not os.path.isdir(cwd):
            return False, f"目录不存在: {cwd}"
        os.makedirs(self.log_dir, exist_ok=True)
        log_path = os.path.join(self.log_dir, f"cb_spawn_{int(time.time())}.log")
        try:
            log_f = open(log_path, "a", encoding="utf-8")
            proc = subprocess.Popen(
                argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=log_f, stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            return True, json.dumps({"pid": proc.pid, "log": log_path}, ensure_ascii=False)
        except Exception as e:
            return False, str(e)
