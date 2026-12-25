"""Codex desktop / CLI adapter (~/.codex)."""
from __future__ import annotations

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
    open_sqlite_ro,
    query_ro,
    short_title,
)

DEFAULT_CODEX_BIN = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"


class CodexAdapter(BaseProvider):
    name = "codex"
    label = "Codex"
    capabilities = ["read", "send", "spawn", "worktree"]

    def __init__(self, home: str | None = None, codex_bin: str | None = None) -> None:
        self.home = home or os.path.expanduser("~/.codex")
        self.state_db = os.path.join(self.home, "state_5.sqlite")
        self.hist_db = os.path.join(self.home, "thread_history_1.sqlite")
        self.queue_db = os.path.join(self.home, "queue_1.sqlite")
        self.global_state = os.path.join(self.home, ".codex-global-state.json")
        self.codex_bin = (
            codex_bin
            or os.environ.get("HELM_CODEX_BIN")
            or (DEFAULT_CODEX_BIN if os.path.exists(DEFAULT_CODEX_BIN) else shutil.which("codex") or DEFAULT_CODEX_BIN)
        )
        self.log_dir = os.path.join(ROOT_DIR, "data", "logs")

    def discover_projects(self) -> list[str]:
        paths: set[str] = set()
        try:
            with open(self.global_state, "r", encoding="utf-8") as f:
                data = json.load(f)
            lp = data.get("local-projects") or {}
            if isinstance(lp, dict):
                for item in lp.values():
                    if isinstance(item, dict):
                        for rp in item.get("rootPaths") or []:
                            if isinstance(rp, str):
                                paths.add(rp)
            for key, val in data.items():
                if "saved-workspace-roots" in key or "active-workspace-roots" in key:
                    if isinstance(val, list):
                        for p in val:
                            if isinstance(p, str):
                                paths.add(p)
        except Exception:
            pass
        if os.path.exists(self.state_db):
            try:
                for (cwd,) in query_ro(self.state_db, "SELECT DISTINCT cwd FROM threads WHERE archived=0"):
                    if cwd:
                        paths.add(cwd)
            except Exception:
                pass
        return sorted(p for p in paths if os.path.isdir(p))

    def _last_item(self, hist_con, table_col: str, thread_id: str, item_type: str, turn_id: str | None = None):
        if turn_id:
            rows = hist_con.execute(
                f"SELECT item_json, created_at_ms FROM {table_col} WHERE thread_id=? AND turn_id=? AND item_type=? "
                f"ORDER BY rollout_ordinal DESC LIMIT 1",
                (thread_id, turn_id, item_type),
            ).fetchall()
        else:
            rows = []
        if not rows:
            rows = hist_con.execute(
                f"SELECT item_json, created_at_ms FROM {table_col} WHERE thread_id=? AND item_type=? "
                f"ORDER BY rollout_ordinal DESC LIMIT 1",
                (thread_id, item_type),
            ).fetchall()
        if not rows:
            return "", 0.0
        raw, ts_ms = rows[0]
        try:
            obj = json.loads(raw)
            txt = obj.get("text") or extract_block_text(obj.get("content")) or ""
        except Exception:
            txt = ""
        return txt, (ts_ms or 0) / 1000.0

    def list_sessions(self, limit: int = 50) -> list[UnifiedSession]:
        if not os.path.exists(self.state_db):
            return []
        rows = query_ro(
            self.state_db,
            "SELECT id, name, title, cwd, archived, updated_at, rollout_path, model, git_branch "
            "FROM threads WHERE archived=0 ORDER BY COALESCE(updated_at, 0) DESC LIMIT ?",
            (limit,),
        )
        queued_counts: dict[str, int] = {}
        if os.path.exists(self.queue_db):
            try:
                for tid, cnt in query_ro(self.queue_db, "SELECT thread_id, COUNT(*) FROM queued_items GROUP BY thread_id"):
                    queued_counts[tid] = int(cnt)
            except Exception:
                pass

        hist_con = None
        if os.path.exists(self.hist_db):
            try:
                hist_con = open_sqlite_ro(self.hist_db)
            except Exception:
                hist_con = None

        sessions: list[UnifiedSession] = []
        now = time.time()
        try:
            for tid, name, title, cwd, archived, updated_at, rollout_path, model, git_branch in rows:
                turn_id = ""
                turn_status = ""
                turn_start = 0.0
                turn_end = 0.0
                error_json = ""
                last_agent = ""
                last_user = ""
                if hist_con is not None:
                    try:
                        trows = hist_con.execute(
                            "SELECT turn_id, status, started_at, completed_at, error_json FROM thread_turns "
                            "WHERE thread_id=? ORDER BY COALESCE(completed_at, started_at) DESC LIMIT 1",
                            (tid,),
                        ).fetchall()
                        if trows:
                            turn_id, turn_status, turn_start, turn_end, error_json = trows[0]
                            turn_id = turn_id or ""
                            error_json = error_json or ""
                        last_agent, agent_ts = self._last_item(hist_con, "thread_items", tid, "agentMessage", turn_id or None)
                        last_user, _ = self._last_item(hist_con, "thread_items", tid, "userMessage")
                    except Exception:
                        pass

                if turn_status == "inProgress":
                    status = "running"
                elif turn_status == "failed":
                    status = "failed"
                elif turn_status == "completed":
                    status = classify_agent_message(last_agent)
                else:
                    # No turn info in projection DB yet; fall back to rollout size / recent update
                    status = classify_agent_message(last_agent) if last_agent else "idle"

                ts_candidates = [float(updated_at or 0), float(turn_start or 0), float(turn_end or 0)]
                try:
                    if rollout_path and os.path.exists(rollout_path):
                        ts_candidates.append(os.path.getmtime(rollout_path))
                except OSError:
                    pass
                updated = max(ts_candidates) if ts_candidates else now

                display_title = (name or "").strip() or short_title(clean_user_text(title or ""), max_len=40)
                err_preview = ""
                if status == "failed" and error_json:
                    try:
                        ej = json.loads(error_json)
                        err_preview = str(ej.get("message") or ej)[:600]
                    except Exception:
                        err_preview = error_json[:600]
                    if err_preview and err_preview not in last_agent:
                        last_agent = (err_preview + "\n\n" + (last_agent or ""))[:8000]

                sessions.append(UnifiedSession(
                    uid=f"{self.name}:{tid}",
                    provider=self.name,
                    session_id=tid,
                    title=display_title,
                    cwd=cwd or "",
                    status=status,
                    updated_at=updated,
                    turn_id=turn_id or f"ts:{int(updated)}",
                    last_agent_message=(last_agent or "")[:8000],
                    last_user_message=(last_user or "")[:4000],
                    capabilities=list(self.capabilities),
                    extra={
                        "model": model or "",
                        "git_branch": git_branch or "",
                        "rollout_path": rollout_path or "",
                        "queued_count": queued_counts.get(tid, 0),
                        "turn_status": turn_status or "",
                        "error_json": error_json[:2000] if error_json else "",
                    },
                ))
        finally:
            if hist_con is not None:
                hist_con.close()
        sessions.sort(key=lambda s: s.updated_at, reverse=True)
        return sessions

    def get_session_messages(self, session_id: str, limit: int = 20) -> list[dict]:
        if not os.path.exists(self.hist_db):
            return []
        rows = query_ro(
            self.hist_db,
            "SELECT turn_id, item_type, item_json, created_at_ms FROM thread_items "
            "WHERE thread_id=? AND item_type IN ('userMessage', 'agentMessage') "
            "ORDER BY rollout_ordinal DESC LIMIT ?",
            (session_id, limit),
        )
        out = []
        for turn_id, item_type, raw, ts_ms in reversed(rows):
            try:
                obj = json.loads(raw)
                txt = obj.get("text") or extract_block_text(obj.get("content")) or ""
            except Exception:
                txt = ""
            if not txt.strip():
                continue
            role = "user" if item_type == "userMessage" else "assistant"
            if role == "user":
                txt = clean_user_text(txt)
            out.append({"role": role, "text": txt[:12000], "ts": (ts_ms or 0) / 1000.0, "turn_id": turn_id})
        return out

    def get_latest_turn(self, session_id: str) -> tuple[str, str, float] | None:
        if not os.path.exists(self.hist_db):
            return None
        rows = query_ro(
            self.hist_db,
            "SELECT turn_id, status, COALESCE(completed_at, started_at) FROM thread_turns "
            "WHERE thread_id=? ORDER BY COALESCE(completed_at, started_at) DESC LIMIT 1",
            (session_id,),
        )
        if not rows:
            return None
        return rows[0][0], rows[0][1], float(rows[0][2] or 0)

    def build_send_command(self, session_id: str, message: str) -> list[str]:
        # Verified via `codex queue --help`: --thread / --message / --resume are supported,
        # `-C` is NOT a flag of `codex queue` (cwd is passed to subprocess cwd= instead).
        return [self.codex_bin, "queue", "--thread", session_id, "--message", message, "--resume"]

    def send_message(self, session_id: str, message: str, cwd: str | None = None, dry_run: bool = False) -> tuple[bool, str]:
        argv = self.build_send_command(session_id, message)
        run_cwd = cwd if cwd and os.path.isdir(cwd) else None
        if dry_run or env_dry_run():
            return True, json.dumps({"dry_run": True, "argv": argv, "cwd": run_cwd}, ensure_ascii=False)
        try:
            p = subprocess.run(argv, cwd=run_cwd, capture_output=True, text=True, timeout=60)
            out = ((p.stdout or "") + "\n" + (p.stderr or "")).strip()
            return p.returncode == 0, out[:1500] or f"exit={p.returncode}"
        except Exception as e:
            return False, str(e)

    def build_spawn_command(self, cwd: str, prompt: str, worktree: bool = False) -> list[str]:
        argv = [self.codex_bin, "exec", "-C", cwd]
        if worktree:
            argv.append("--worktree")
        argv.extend(["--skip-git-repo-check", prompt])
        return argv

    def spawn_task(self, cwd: str, prompt: str, worktree: bool = False, dry_run: bool = False) -> tuple[bool, str]:
        argv = self.build_spawn_command(cwd, prompt, worktree)
        if dry_run or env_dry_run():
            return True, json.dumps({"dry_run": True, "argv": argv, "cwd": cwd}, ensure_ascii=False)
        if not os.path.isdir(cwd):
            return False, f"目录不存在: {cwd}"
        os.makedirs(self.log_dir, exist_ok=True)
        log_path = os.path.join(self.log_dir, f"codex_spawn_{int(time.time())}_{os.getpid()}.log")
        try:
            log_f = open(log_path, "a", encoding="utf-8")
            proc = subprocess.Popen(
                argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=log_f, stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            return True, json.dumps({"pid": proc.pid, "log": log_path}, ensure_ascii=False)
        except Exception as e:
            return False, str(e)
