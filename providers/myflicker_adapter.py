"""MyFlicker adapter (~/.myflicker/projects/<slug>/<session_id>.jsonl)."""
from __future__ import annotations

import glob
import json
import os
import shutil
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
    resolve_slug_path,
    short_title,
    tail_lines,
)

DEFAULT_MF_BIN = "/Users/simon/.nvm/versions/node/v22.22.1/bin/myflicker"


class MyFlickerAdapter(BaseProvider):
    name = "myflicker"
    label = "MyFlicker"
    capabilities = ["read", "send", "spawn"]

    def __init__(self, root: str | None = None, mf_bin: str | None = None) -> None:
        self.root = root or os.path.expanduser("~/.myflicker/projects")
        flick_app_bin = "/Applications/MyFlicker.app/Contents/Resources/bin/flick"
        self.mf_bin = (
            mf_bin or os.environ.get("HELM_MF_BIN")
            or (DEFAULT_MF_BIN if os.path.exists(DEFAULT_MF_BIN) else None)
            or (flick_app_bin if os.path.exists(flick_app_bin) else shutil.which("myflicker") or DEFAULT_MF_BIN)
        )
        self.log_dir = os.path.join(ROOT_DIR, "data", "logs")

    def discover_projects(self) -> list[str]:
        paths: set[str] = set()
        for f in self._jsonl_files():
            cwd, _, _, _, _, _ = self._summarize_file(f)
            if cwd and os.path.isdir(cwd):
                paths.add(cwd)
        return sorted(paths)

    def _jsonl_files(self) -> list[str]:
        files = glob.glob(os.path.join(self.root, "*", "*.jsonl"))
        files.sort(key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0, reverse=True)
        return files

    def _find_cwd(self, path: str, records: list[dict]) -> str:
        # Search tail records first, then first 64KB of file for <working_directory>
        for r in records:
            if r.get("role") == "user":
                s = str(r.get("content") or "")
                import re
                m = re.search(r"<working_directory>(.*?)</working_directory>", s, re.S)
                if m:
                    wd = m.group(1).strip()
                    if wd and os.path.isdir(wd):
                        return wd
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                head = f.read(65536)
            import re
            m = re.search(r"<working_directory>(.*?)</working_directory>", head, re.S)
            if m:
                wd = m.group(1).strip()
                if wd:
                    return wd
        except OSError:
            pass
        return resolve_slug_path(os.path.basename(os.path.dirname(path)))

    def _summarize_file(self, path: str):
        records = read_jsonl_tail_records(path, max_records=160)
        cwd = self._find_cwd(path, records)
        last_user = ""
        last_agent = ""
        last_user_idx = -1
        last_agent_idx = -1
        last_turn_end_idx = -1
        turn_id = ""
        session_id = os.path.splitext(os.path.basename(path))[0]
        git_branch = ""
        model = ""
        last_ts = 0.0
        for i, r in enumerate(records):
            if r.get("sessionId"):
                session_id = r["sessionId"]
            if r.get("gitBranch"):
                git_branch = r["gitBranch"]
            if r.get("model"):
                model = r["model"]
            ts = parse_ts(r.get("timestamp"))
            if ts > last_ts:
                last_ts = ts
            if r.get("type") == "message" and r.get("role") == "synthetic" and isinstance(r.get("metadata"), dict):
                if r["metadata"].get("type") == "turn_duration":
                    last_turn_end_idx = i
                    turn_id = r.get("uuid") or turn_id
                continue
            if r.get("type") == "message" and r.get("role") == "user":
                txt = clean_user_text(extract_block_text(r.get("content")))
                if txt:
                    last_user = txt
                    last_user_idx = i
                    turn_id = r.get("uuid") or turn_id
            elif r.get("type") == "message" and r.get("role") == "assistant":
                txt = r.get("text") if isinstance(r.get("text"), str) else ""
                if not txt:
                    txt = extract_block_text(r.get("content"))
                if txt:
                    last_agent = txt
                    last_agent_idx = i
                    turn_id = r.get("uuid") or turn_id

        mtime = os.path.getmtime(path) if os.path.exists(path) else 0.0
        now = time.time()
        updated = max(mtime, last_ts) if last_ts else mtime
        # Decide running vs finished:
        # A turn is still active if the latest activity is newer than the latest turn_duration
        # AND the file has been touched recently (or a user message is still unanswered).
        after_turn = max(last_user_idx, last_agent_idx) > last_turn_end_idx
        if after_turn and (now - mtime < 20 or last_user_idx > last_agent_idx):
            status = "running"
        else:
            status = classify_agent_message(last_agent) if last_agent else "idle"

        title = short_title(last_user, fallback=f"MyFlicker · {session_id[:8]}")
        extra = {"git_branch": git_branch, "model": model, "file": path, "slug": os.path.basename(os.path.dirname(path))}
        s = UnifiedSession(
            uid=f"{self.name}:{session_id}",
            provider=self.name,
            session_id=session_id,
            title=title,
            cwd=cwd,
            status=status,
            updated_at=updated or now,
            turn_id=turn_id or f"ts:{int(updated)}",
            last_agent_message=(last_agent or "")[:8000],
            last_user_message=(last_user or "")[:4000],
            capabilities=list(self.capabilities),
            extra=extra,
        )
        return cwd, s, last_user, last_agent, session_id, extra

    def list_sessions(self, limit: int = 50) -> list[UnifiedSession]:
        out = []
        for f in self._jsonl_files()[:limit]:
            try:
                _, s, *_ = self._summarize_file(f)
                out.append(s)
            except Exception:
                continue
        out.sort(key=lambda s: s.updated_at, reverse=True)
        return out[:limit]

    def resolve_session_file(self, session_id: str) -> str | None:
        for f in self._jsonl_files():
            if os.path.splitext(os.path.basename(f))[0] == session_id:
                return f
        # Fallback: scan JSONL for full sessionId
        for f in self._jsonl_files()[:80]:
            for line in tail_lines(f, 32768)[:5]:
                if session_id in line:
                    return f
        return None

    def get_session_messages(self, session_id: str, limit: int = 20) -> list[dict]:
        path = self.resolve_session_file(session_id)
        if not path:
            return []
        msgs: list[dict] = []
        for r in read_jsonl_tail_records(path, max_records=400, max_bytes=3 * 1024 * 1024):
            if r.get("type") != "message" or r.get("role") not in ("user", "assistant"):
                continue
            role = r["role"]
            txt = r.get("text") if role == "assistant" and isinstance(r.get("text"), str) else ""
            if not txt:
                txt = extract_block_text(r.get("content"))
            if role == "user":
                txt = clean_user_text(txt)
            if txt.strip():
                msgs.append({"role": role, "text": txt[:12000], "ts": parse_ts(r.get("timestamp"))})
        return msgs[-limit:]

    def build_send_command(self, session_id: str, message: str, cwd: str | None) -> list[str]:
        argv = [self.mf_bin, "-r", session_id, "-q", message, "--output-format", "stream-json"]
        if cwd:
            argv.extend(["--cwd", cwd])
        return argv

    def send_message(self, session_id: str, message: str, cwd: str | None = None, dry_run: bool = False) -> tuple[bool, str]:
        argv = self.build_send_command(session_id, message, cwd)
        run_cwd = cwd if cwd and os.path.isdir(cwd) else None
        if dry_run or env_dry_run():
            return True, json.dumps({"dry_run": True, "argv": argv, "cwd": run_cwd}, ensure_ascii=False)
        os.makedirs(self.log_dir, exist_ok=True)
        log_path = os.path.join(self.log_dir, f"mf_send_{int(time.time())}.log")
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
        argv = [self.mf_bin, "-q", prompt, "--cwd", cwd, "--output-format", "stream-json"]
        return argv

    def spawn_task(self, cwd: str, prompt: str, worktree: bool = False, dry_run: bool = False) -> tuple[bool, str]:
        argv = self.build_spawn_command(cwd, prompt, worktree)
        if dry_run or env_dry_run():
            return True, json.dumps({"dry_run": True, "argv": argv, "cwd": cwd}, ensure_ascii=False)
        if not os.path.isdir(cwd):
            return False, f"目录不存在: {cwd}"
        os.makedirs(self.log_dir, exist_ok=True)
        log_path = os.path.join(self.log_dir, f"mf_spawn_{int(time.time())}.log")
        try:
            log_f = open(log_path, "a", encoding="utf-8")
            proc = subprocess.Popen(
                argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=log_f, stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            return True, json.dumps({"pid": proc.pid, "log": log_path}, ensure_ascii=False)
        except Exception as e:
            return False, str(e)
