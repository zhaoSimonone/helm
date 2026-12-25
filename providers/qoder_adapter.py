"""Qoder and Qoder CN adapters.

Qoder:      ~/.qoder/projects/<slug>/<session_id>.jsonl
Qoder CN:   ~/.qoder-cn/projects/<slug>/<session_id>.jsonl (when present)
            plus ~/.qoder-cn/logs/sessions/<slug>/<session_id>/segments/*.jsonl
            (verified real layout on this host; segment logs carry project_root
            in session.config.loaded and lifecycle/hook events).
"""
from __future__ import annotations

import glob
import json
import os
import time
from datetime import datetime

from .base import (
    BaseProvider,
    UnifiedSession,
    classify_agent_message,
    clean_user_text,
    extract_block_text,
    parse_ts,
    read_jsonl_tail_records,
    resolve_slug_path,
    short_title,
)


class QoderAdapter(BaseProvider):
    name = "qoder"
    label = "Qoder"
    capabilities = ["read"]

    def __init__(self, root: str | None = None) -> None:
        self.root = root or os.path.expanduser("~/.qoder/projects")

    def _files(self) -> list[str]:
        files = glob.glob(os.path.join(self.root, "*", "*.jsonl"))
        files.sort(key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0, reverse=True)
        return files

    def discover_projects(self) -> list[str]:
        paths = set()
        for s in self.list_sessions(limit=200):
            if s.cwd and os.path.isdir(s.cwd):
                paths.add(s.cwd)
        return sorted(paths)

    def _parse_jsonl_file(self, path: str) -> UnifiedSession:
        records = read_jsonl_tail_records(path, max_records=250, max_bytes=2 * 1024 * 1024)
        cwd = ""
        model = ""
        git_branch = ""
        last_user = ""
        last_agent = ""
        last_user_idx = -1
        last_agent_idx = -1
        turn_id = ""
        session_id = os.path.splitext(os.path.basename(path))[0]
        last_ts = 0.0
        for i, r in enumerate(records):
            if r.get("sessionId"):
                session_id = r["sessionId"]
            if r.get("type") == "workspace-directories" and r.get("directories"):
                cwd = cwd or r["directories"][0]
            if r.get("type") == "runtime-config":
                model = r.get("model") or model
            if r.get("cwd"):
                cwd = r["cwd"]
            if r.get("gitBranch"):
                git_branch = r["gitBranch"]
            ts = parse_ts(r.get("timestamp"))
            if ts > last_ts:
                last_ts = ts
            t = r.get("type")
            msg = r.get("message") or {}
            content = msg.get("content") if isinstance(msg, dict) else None
            if t == "user" and not r.get("isMeta"):
                txt = clean_user_text(extract_block_text(content) or (r.get("content") if isinstance(r.get("content"), str) else ""))
                if txt:
                    last_user = txt
                    last_user_idx = i
                    turn_id = r.get("uuid") or turn_id
            elif t == "assistant":
                txt = extract_block_text(content)
                if txt:
                    last_agent = txt
                    last_agent_idx = i
                    turn_id = r.get("uuid") or turn_id
            elif t == "active-leaf" and r.get("leafUuid"):
                turn_id = r["leafUuid"]

        mtime = os.path.getmtime(path) if os.path.exists(path) else 0.0
        now = time.time()
        updated = max(mtime, last_ts)
        if last_user_idx > last_agent_idx and (now - mtime < 20 or not last_agent):
            status = "running" if now - mtime < 120 else "idle"
        else:
            status = classify_agent_message(last_agent) if last_agent else "idle"

        return UnifiedSession(
            uid=f"{self.name}:{session_id}",
            provider=self.name,
            session_id=session_id,
            title=short_title(last_user, fallback=f"{self.label} · {session_id[:8]}"),
            cwd=cwd,
            status=status,
            updated_at=updated or now,
            turn_id=turn_id or f"ts:{int(updated)}",
            last_agent_message=(last_agent or "")[:8000],
            last_user_message=(last_user or "")[:4000],
            capabilities=list(self.capabilities),
            extra={"model": model, "git_branch": git_branch, "file": path},
        )

    def list_sessions(self, limit: int = 50) -> list[UnifiedSession]:
        out = []
        for f in self._files()[:limit]:
            try:
                out.append(self._parse_jsonl_file(f))
            except Exception:
                continue
        out.sort(key=lambda s: s.updated_at, reverse=True)
        return out[:limit]

    def resolve_session_file(self, session_id: str) -> str | None:
        for f in self._files():
            if os.path.splitext(os.path.basename(f))[0] == session_id:
                return f
        for f in self._files()[:60]:
            try:
                with open(f, "rb") as fh:
                    if session_id.encode() in fh.read(8192):
                        return f
            except OSError:
                pass
        return None

    def get_session_messages(self, session_id: str, limit: int = 20) -> list[dict]:
        path = self.resolve_session_file(session_id)
        if not path:
            return []
        msgs: list[dict] = []
        for r in read_jsonl_tail_records(path, max_records=500, max_bytes=3 * 1024 * 1024):
            t = r.get("type")
            msg = r.get("message") or {}
            content = msg.get("content") if isinstance(msg, dict) else None
            if t == "user" and not r.get("isMeta"):
                txt = clean_user_text(extract_block_text(content))
                if txt:
                    msgs.append({"role": "user", "text": txt[:12000], "ts": parse_ts(r.get("timestamp"))})
            elif t == "assistant":
                txt = extract_block_text(content)
                if txt:
                    msgs.append({"role": "assistant", "text": txt[:12000], "ts": parse_ts(r.get("timestamp"))})
        return msgs[-limit:]

    def send_message(self, session_id: str, message: str, cwd: str | None = None, dry_run: bool = False) -> tuple[bool, str]:
        if dry_run:
            return True, json.dumps({"dry_run": True, "read_only": True, "message": message}, ensure_ascii=False)
        return False, "Qoder 客户端暂未暴露无头队列 CLI，请复制指令后粘贴到 Qoder 会话发送。"

    def spawn_task(self, cwd: str, prompt: str, worktree: bool = False, dry_run: bool = False) -> tuple[bool, str]:
        if dry_run:
            return True, json.dumps({"dry_run": True, "read_only": True, "cwd": cwd, "prompt": prompt}, ensure_ascii=False)
        return False, "Qoder 仅支持只读状态跟踪，请在 Qoder 客户端中新建会话（页面可一键复制 Prompt）。"


class QoderCNAdapter(QoderAdapter):
    name = "qoder-cn"
    label = "Qoder CN"
    capabilities = ["read"]

    def __init__(self, root: str | None = None, logs_root: str | None = None) -> None:
        super().__init__(root=root or os.path.expanduser("~/.qoder-cn/projects"))
        self.logs_root = logs_root or os.path.expanduser("~/.qoder-cn/logs/sessions")

    def _segment_groups(self) -> list[tuple[str, str, float]]:
        groups: dict[str, tuple[str, float]] = {}
        for seg in glob.glob(os.path.join(self.logs_root, "*", "*", "segments", "*.jsonl")):
            sid_dir = os.path.basename(os.path.dirname(os.path.dirname(seg)))
            slug_dir = os.path.basename(os.path.dirname(os.path.dirname(os.path.dirname(seg))))
            key = f"{slug_dir}/{sid_dir}"
            try:
                mt = os.path.getmtime(seg)
            except OSError:
                continue
            if key not in groups or mt > groups[key][1]:
                groups[key] = (seg, mt)
        out = sorted(groups.items(), key=lambda kv: kv[1][1], reverse=True)
        return [(k, v[0], v[1]) for k, v in out]

    def discover_projects(self) -> list[str]:
        paths = set(super().discover_projects())
        for s in self.list_sessions(limit=150):
            if s.cwd and os.path.isdir(s.cwd):
                paths.add(s.cwd)
        return sorted(paths)

    def list_sessions(self, limit: int = 50) -> list[UnifiedSession]:
        out = super().list_sessions(limit=limit)
        seen = {s.session_id for s in out}
        for key, seg, mt in self._segment_groups():
            slug_dir, sid_dir = key.split("/", 1)
            if sid_dir in seen:
                continue
            s = self._parse_segment_session(sid_dir, slug_dir, mt)
            if s:
                out.append(s)
            if len(out) >= limit * 2:
                break
        out.sort(key=lambda s: s.updated_at, reverse=True)
        return out[:limit]

    def _parse_segment_session(self, sid: str, slug_dir: str, mt: float) -> UnifiedSession | None:
        seg_dir = os.path.join(self.logs_root, slug_dir, sid, "segments")
        segs = sorted(glob.glob(os.path.join(seg_dir, "*.jsonl")), key=lambda p: os.path.getmtime(p), reverse=True)
        if not segs:
            return None
        cwd = ""
        model = ""
        last_event = ""
        last_turn = ""
        ended = False
        last_ts = mt
        for l in _safe_json_lines(segs[0]):
            if not isinstance(l, dict):
                continue
            t = l.get("type") or ""
            data = l.get("data") or {}
            if isinstance(data, dict):
                if data.get("project_root"):
                    cwd = data["project_root"]
                elif data.get("target_dir") and not cwd:
                    cwd = data["target_dir"]
                if data.get("model"):
                    model = data["model"]
            if l.get("turn_id"):
                last_turn = l["turn_id"]
            ts = parse_ts(l.get("ts"))
            if ts > last_ts:
                last_ts = ts
            last_event = t
            if t == "hook.finished" and "SessionEnd" in str(data.get("hook_event_name") if isinstance(data, dict) else ""):
                ended = True
        if not cwd:
            cwd = resolve_slug_path(slug_dir)
        now = time.time()
        status = "running" if now - mt < 15 and not ended else "idle"
        last_msg = f"[Qoder CN 运行事件] 最近事件: {last_event or 'none'}；会话存储为日志事件流，详细对话请在 Qoder CN 客户端查看。"
        return UnifiedSession(
            uid=f"{self.name}:{sid}",
            provider=self.name,
            session_id=sid,
            title=f"Qoder CN · {os.path.basename(cwd.rstrip('/')) or cwd} · {sid[:8]}",
            cwd=cwd,
            status=status,
            updated_at=max(mt, last_ts),
            turn_id=last_turn or f"ts:{int(mt)}",
            last_agent_message=last_msg,
            last_user_message="",
            capabilities=["read"],
            extra={"model": model, "last_event": last_event, "segment_dir": seg_dir},
        )

    def get_session_messages(self, session_id: str, limit: int = 20) -> list[dict]:
        base = super().get_session_messages(session_id, limit=limit)
        if base:
            return base
        seg_dir = os.path.join(self.logs_root, "*", session_id, "segments")
        segs = sorted(glob.glob(os.path.join(seg_dir, "*.jsonl")), key=lambda p: os.path.getmtime(p), reverse=True)
        if not segs:
            return []
        out = []
        for obj in _safe_json_lines(segs[0])[-limit:]:
            t = obj.get("type") or ""
            data = obj.get("data") or {}
            detail = ""
            if isinstance(data, dict):
                detail = data.get("phase") or data.get("hook_name") or data.get("route") or data.get("project_root") or ""
            out.append({
                "role": "assistant",
                "text": f"[事件] {t}" + (f" · {detail}" if detail else ""),
                "ts": parse_ts(obj.get("ts")),
            })
        return out


def _safe_json_lines(path: str) -> list[dict]:
    out = []
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 262144))
            chunk = f.read().decode("utf-8", errors="replace")
        lines = chunk.splitlines()[1:] if size > 262144 else chunk.splitlines()
        for line in lines[-200:]:
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    out.append(obj)
            except Exception:
                continue
    except OSError:
        pass
    return out
