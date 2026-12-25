#!/usr/bin/env python3
"""Helm HTTP server + SSE real-time event stream (pure Python stdlib)."""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import queue
import subprocess
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse

from providers import build_projects_from_sessions, get_providers
from providers.base import list_subdirs
from qa import run_package_verify
from rules import extract_options
from state import StateStore, VALID_LEVELS
from watch import EventBus, WatchEngine, compute_lane

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
WEB_INDEX = os.path.join(ROOT_DIR, "web", "index.html")
DEFAULT_HOST = os.environ.get("HELM_HOST", "127.0.0.1")
DEFAULT_PORT = int(os.environ.get("HELM_PORT", "8765"))


def enrich_message(raw_text: str, checklist_ids: list | None, checklists: list[dict]) -> str:
    text = (raw_text or "").strip()
    selected = []
    for cid in checklist_ids or []:
        for c in checklists:
            if c.get("id") == cid:
                selected.append(c)
                break
    if selected:
        lines = ["", "【避坑经验与约束规范（请在实现与自测中严格遵守）】"]
        for c in selected:
            lines.append(f"- {c['title']}：{c['content']}")
        text = (text + "\n" + "\n".join(lines)) if text else "\n".join(lines[1:])
    return text.strip()


def build_dispatch_prompt(cwd: str, subdir: str | None, prompt: str, checklist_ids: list | None, checklists: list[dict]) -> str:
    parts: list[str] = []
    clean_sub = (subdir or "").strip().strip("/")
    if clean_sub:
        cwd_abs = os.path.abspath(cwd)
        if "*" in clean_sub or "?" in clean_sub:
            if ".." in clean_sub.split("/"):
                raise ValueError(f"子目录不能包含 .. 越界路径: {clean_sub}")
            pattern_abs = os.path.join(cwd_abs, clean_sub)
            parts.append(
                "【子目录锁定与项目上下文约束】\n"
                f"- 项目根目录（工作区根）：`{cwd_abs}`（保持归属该项目文件夹）\n"
                f"- 本次任务限定子目录范围：`{clean_sub}`（匹配路径 `{pattern_abs}`）。请先根据任务内容确认本次负责的具体子项目目录，所有修改严格限定在该子项目目录内，不要改动其他兄弟子项目。\n"
                f"- 开始前请先完整阅读目标子项目下的 `PROJECT.md`（若存在；不存在则阅读 `{cwd_abs}/PROJECT.md` 及根目录规范文档）。"
            )
        else:
            target_abs = os.path.abspath(os.path.normpath(os.path.join(cwd_abs, clean_sub)))
            if os.path.commonpath([cwd_abs, target_abs]) != cwd_abs:
                raise ValueError(f"子目录不能越界到项目根目录之外: {clean_sub}")
            parts.append(
                "【子目录锁定与项目上下文约束】\n"
                f"- 项目根目录（工作区根）：`{cwd_abs}`（保持归属该项目文件夹）\n"
                f"- 本次任务限定子目录：`{clean_sub}`（绝对路径 `{target_abs}`）。所有代码、资源与配置修改严格限定在该子目录内，不要修改其他兄弟子项目。\n"
                f"- 开始前请先完整阅读 `{target_abs}/PROJECT.md`（若存在；不存在则阅读 `{cwd_abs}/PROJECT.md` 及根目录规范文档）。"
            )
    if prompt and prompt.strip():
        parts.append(prompt.strip())
    full = "\n\n".join(parts)
    return enrich_message(full, checklist_ids, checklists)


def find_recent_images(root: str, max_items: int = 10, max_depth: int = 3) -> list[dict]:
    if not root or not os.path.isdir(root):
        return []
    exts = (".png", ".jpg", ".jpeg", ".webp", ".gif")
    skip_dirs = {"node_modules", ".git", ".idea", ".vscode", "__pycache__", "dist", "build", ".cache", "venv", ".venv", "Library"}
    found: list[tuple[float, str]] = []
    deadline = time.time() + 0.6
    root_abs = os.path.abspath(root)

    def walk(cur: str, depth: int) -> None:
        if time.time() > deadline or len(found) > 600:
            return
        try:
            with os.scandir(cur) as it:
                entries = list(it)
        except OSError:
            return
        for entry in entries:
            if time.time() > deadline:
                break
            name = entry.name
            if name.startswith("."):
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    if depth < max_depth and name not in skip_dirs:
                        walk(entry.path, depth + 1)
                elif entry.is_file(follow_symlinks=False) and name.lower().endswith(exts):
                    st = entry.stat(follow_symlinks=False)
                    if time.time() - st.st_mtime <= 14 * 86400 and st.st_size < 30 * 1024 * 1024:
                        found.append((st.st_mtime, entry.path))
            except OSError:
                continue

    walk(root_abs, 1)
    found.sort(key=lambda x: x[0], reverse=True)
    out = []
    for mt, p in found[:max_items]:
        out.append({
            "name": os.path.basename(p),
            "path": p,
            "mtime": mt,
            "url": "/api/image?path=" + quote(p, safe=""),
        })
    return out


def git_summary(cwd: str) -> dict:
    out = {"is_repo": False, "branch": "", "status_short": "", "diff_stat": ""}
    if not cwd or not os.path.isdir(cwd):
        out["error"] = "目录不存在"
        return out
    try:
        p = subprocess.run(["git", "-C", cwd, "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True, timeout=4)
        if p.returncode != 0:
            out["error"] = "非 Git 仓库"
            return out
        out["is_repo"] = True
        out["branch"] = (p.stdout or "").strip()
        ps = subprocess.run(["git", "-C", cwd, "status", "--short", "--untracked-files=normal"], capture_output=True, text=True, timeout=5)
        out["status_short"] = "\n".join((ps.stdout or "").splitlines()[:30])
        pd = subprocess.run(["git", "-C", cwd, "diff", "--stat", "HEAD"], capture_output=True, text=True, timeout=5)
        out["diff_stat"] = "\n".join((pd.stdout or "").splitlines()[:30])
    except Exception as e:
        out["error"] = str(e)[:200]
    return out


def scan_fs_dirs(path: str | None) -> dict:
    home = os.path.expanduser("~")
    default_root = "/Users/simon/Desktop/dev/code"
    if not os.path.isdir(default_root):
        default_root = home
    target = (path or "").strip() or default_root
    target = os.path.abspath(os.path.expanduser(target))
    if os.path.isfile(target):
        target = os.path.dirname(target)
    if not os.path.isdir(target):
        raise ValueError(f"目录不存在: {target}")
    dirs = []
    try:
        entries = sorted(os.scandir(target), key=lambda e: e.name.lower())
    except PermissionError:
        raise ValueError(f"无权限访问目录: {target}")
    count = 0
    for e in entries:
        if e.name.startswith(".") or count >= 400:
            continue
        try:
            if not e.is_dir(follow_symlinks=False):
                continue
            full = os.path.join(target, e.name)
            has_md = os.path.isfile(os.path.join(full, "PROJECT.md"))
            has_pkg = os.path.isfile(os.path.join(full, "package.json"))
            has_git = os.path.exists(os.path.join(full, ".git"))
            dirs.append({
                "name": e.name,
                "path": full,
                "has_project_md": has_md,
                "has_git": has_git,
                "project_score": (2 if has_md else (1 if has_pkg or has_git else 0)),
            })
            count += 1
        except OSError:
            continue
    dirs.sort(key=lambda d: (-d["project_score"], d["name"].lower()))
    parent = os.path.dirname(target)
    return {
        "current": target,
        "parent": parent if parent and parent != target else "",
        "dirs": dirs,
        "home": home,
        "default_root": default_root,
        "quick_roots": [p for p in (default_root, home, os.path.join(home, "Desktop"), "/Users/simon/Documents") if os.path.isdir(p)],
    }


class HelmCore:
    def __init__(self, state: StateStore | None = None, providers: dict | None = None, poll_interval: float = 12.0, dead_timeout: float = 600.0, dry_run: bool = False, enable_watch: bool = True) -> None:
        self.providers = providers or get_providers()
        self.state = state or StateStore()
        self.bus = EventBus()
        self.engine = WatchEngine(self.providers, self.state, self.bus, poll_interval=poll_interval, dead_timeout=dead_timeout, dry_run=dry_run)
        self.lock = threading.RLock()
        self._overview_cache: dict | None = None
        self._overview_ts = 0.0
        self._overview_ttl = 4.0
        self._known_uids_by_cwd: dict[str, set[str]] = {}
        self.enable_watch = enable_watch

    def start(self) -> None:
        if self.enable_watch:
            self.engine.start()

    def stop(self) -> None:
        self.engine.stop()

    def _raw_sessions(self) -> list[dict]:
        out: list[dict] = []
        for name, prov in self.providers.items():
            try:
                for s in prov.list_sessions(limit=60):
                    out.append(s.to_dict())
            except Exception as e:
                self.state.log_audit("provider_error", f"读取 {name} 会话失败: {str(e)[:200]}")
        return out

    def overview(self, force: bool = False) -> dict:
        with self.lock:
            if not force and self._overview_cache is not None and time.time() - self._overview_ts < self._overview_ttl:
                return self._overview_cache

        raw = self._raw_sessions()
        watch_cfgs = self.state.list_watches()
        verify_map = self.state.get_verify_map()
        checklists = self.state.get_checklists()

        attention_items: list[dict] = []
        autopilot_items: list[dict] = []
        done_items: list[dict] = []
        sessions_by_uid: dict[str, dict] = {}
        running_count = 0

        prio_map = {"failed": 0, "needs_choice": 1, "needs_confirm": 2}
        for s in raw:
            uid = s["uid"]
            wcfg = watch_cfgs.get(uid, {})
            wl = wcfg.get("level", "off")
            s["watch_level"] = wl
            s["auto_reply_text"] = wcfg.get("auto_reply_text") or ""
            lane = compute_lane(s, wl)
            s["lane"] = lane
            if s.get("status") == "running":
                running_count += 1
            s["choice_options"] = extract_options(s.get("last_agent_message") or "") if lane == "needs_attention" else []
            if uid in verify_map:
                s["verify_result"] = verify_map[uid]
            sessions_by_uid[uid] = s
            if lane == "needs_attention":
                attention_items.append(s)
            elif lane == "autopilot":
                autopilot_items.append(s)
            else:
                done_items.append(s)

        attention_items.sort(key=lambda s: -s.get("updated_at", 0))
        autopilot_items.sort(key=lambda s: -s.get("updated_at", 0))
        done_items.sort(key=lambda s: -s.get("updated_at", 0))
        for idx, s in enumerate(attention_items, start=1):
            s["attention_index"] = idx

        # Subprojects map (parent cwd -> immediate subdir list) for 3-level dispatch UI
        projects = build_projects_from_sessions(self.providers, [])
        # Rebuild project stats from actual listed sessions for accurate session_count
        counts: dict[str, int] = {}
        for s in raw:
            if s.get("cwd"):
                counts[s["cwd"]] = counts.get(s["cwd"], 0) + 1
        proj_by_path = {p.path: p.to_dict() for p in projects}
        for cwd, cnt in counts.items():
            if cwd in proj_by_path:
                proj_by_path[cwd]["session_count"] = max(proj_by_path[cwd].get("session_count", 0), cnt)
            elif os.path.isdir(cwd):
                p = {
                    "path": cwd,
                    "name": os.path.basename(cwd.rstrip("/")) or cwd,
                    "providers": sorted({x["provider"] for x in raw if x.get("cwd") == cwd}),
                    "subdirs": list_subdirs(cwd),
                    "session_count": cnt,
                }
                if "/." not in cwd[len(os.path.expanduser("~")):]:
                    proj_by_path[cwd] = p
        project_list = sorted(proj_by_path.values(), key=lambda p: (p["path"] == os.path.expanduser("~"), -p.get("session_count", 0), p["name"].lower()))[:80]

        # Followed projects / sessions management (seed sensible defaults on very first run only)
        follows = self.state.get_follows()
        if not follows.get("initialized") and raw:
            codex_cwds = []
            for s in sorted(raw, key=lambda x: -x.get("updated_at", 0)):
                if s.get("provider") == "codex" and s.get("cwd") and os.path.isdir(s["cwd"]):
                    if s["cwd"] not in codex_cwds:
                        codex_cwds.append(s["cwd"])
                if len(codex_cwds) >= 3:
                    break
            try:
                follows = self.state.update_follows({"projects": codex_cwds, "sessions": follows.get("sessions", [])})
            except Exception:
                pass

        known_paths = {p["path"] for p in project_list}
        for fp in follows.get("projects", []):
            if fp not in known_paths:
                project_list.insert(0, {
                    "path": fp,
                    "name": os.path.basename(fp.rstrip("/")) or fp,
                    "providers": sorted({s["provider"] for s in raw if s.get("cwd") == fp or (s.get("cwd") or "").startswith(fp + "/")}),
                    "subdirs": list_subdirs(fp),
                    "session_count": counts.get(fp, 0),
                    "followed": True,
                })
        for p in project_list:
            p["followed"] = p["path"] in set(follows.get("projects", []))

        all_sorted = sorted(raw, key=lambda s: -s.get("updated_at", 0))
        result = {
            "projects": project_list,
            "follows": follows,
            "sessions": all_sorted,
            "lanes": {
                "needs_attention": attention_items,
                "autopilot": autopilot_items,
                "ready_or_done": done_items,
            },
            "checklists": checklists,
            "stats": {
                "needs_attention": len(attention_items),
                "autopilot": len(autopilot_items),
                "ready_or_done": len(done_items),
                "running": running_count,
                "total": len(all_sorted),
                "watched": sum(1 for w in watch_cfgs.values() if w.get("level") in ("L1", "L2", "L3")),
            },
            "providers": [p.to_public() for p in self.providers.values()],
            "audit_recent": self.state.audit_recent(30),
            "watch_running": bool(self.engine._thread and self.engine._thread.is_alive()),
            "server_time": time.time(),
        }
        with self.lock:
            self._overview_cache = result
            self._overview_ts = time.time()
            self._sessions_by_uid = sessions_by_uid
        return result

    def invalidate(self) -> None:
        with self.lock:
            self._overview_ts = 0.0

    def find_session(self, uid: str) -> tuple[dict | None, object | None]:
        ov = self.overview(force=False)
        s = next((x for x in ov["sessions"] if x["uid"] == uid), None)
        if s is None:
            s = next((x for x in ov["sessions"] if x["session_id"] == uid), None)
        if s is None:
            # Fresh lookup in case the session was just created
            fresh = self.overview(force=True)
            s = next((x for x in fresh["sessions"] if x["uid"] == uid or x["session_id"] == uid), None)
        if s is None:
            return None, None
        return s, self.providers.get(s["provider"])

    def send(self, uid: str, message: str, checklist_ids: list | None = None, dry_run: bool = False, _invalidate: bool = True) -> dict:
        s, prov = self.find_session(uid)
        return self._send_resolved(s, prov, uid, message, checklist_ids, dry_run, _invalidate=_invalidate)

    def _send_resolved(self, s: dict | None, prov, uid: str, message: str, checklist_ids: list | None, dry_run: bool, _invalidate: bool = True) -> dict:
        if not s:
            return {"ok": False, "error": f"找不到会话: {uid}"}
        if not prov:
            return {"ok": False, "error": f"未知适配器: {s['provider']}"}
        checklists = self.state.get_checklists()
        full_msg = enrich_message(message, checklist_ids, checklists)
        if not full_msg:
            return {"ok": False, "error": "消息内容不能为空（或勾选至少一个避坑预设）"}
        if "send" not in s.get("capabilities", []):
            return {
                "ok": False,
                "read_only": True,
                "uid": uid,
                "message": full_msg,
                "detail": f"{s['provider']} 当前仅支持只读监控，请复制下方指令后在目标客户端粘贴发送。",
            }
        ok, detail = prov.send_message(s["session_id"], full_msg, cwd=s.get("cwd") or None, dry_run=dry_run)
        self.state.log_audit(
            "send" if ok else "send_failed",
            f"{'[DRY-RUN] ' if dry_run else ''}向 {s['title']} 发送消息: {full_msg[:120]}",
            {"uid": uid, "ok": ok, "dry_run": dry_run},
        )
        self.bus.publish({"type": "session_updated", "uid": uid, "action": "send"})
        if _invalidate:
            self.invalidate()
        return {"ok": ok, "uid": uid, "detail": detail, "message": full_msg, "dry_run": dry_run}

    def spawn(self, payload: dict) -> dict:
        pname = str(payload.get("provider") or "codex").strip()
        prov = self.providers.get(pname)
        if not prov:
            return {"ok": False, "error": f"未知 Agent: {pname}"}
        cwd = os.path.abspath(os.path.expanduser(str(payload.get("cwd") or "").strip()))
        if not cwd or not os.path.isdir(cwd):
            return {"ok": False, "error": f"项目目录不存在: {cwd}"}
        subdir = payload.get("subdir") or None
        worktree = bool(payload.get("worktree", False))
        dry_run = bool(payload.get("dry_run", False))
        target_sid = payload.get("target_session_id") or payload.get("thread") or None
        try:
            full_prompt = build_dispatch_prompt(cwd, subdir, payload.get("prompt") or "", payload.get("checklist_ids"), self.state.get_checklists())
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        if not full_prompt:
            return {"ok": False, "error": "派单指令不能为空"}

        # Case 1: dispatch into an EXISTING session under this project folder
        if target_sid:
            if "send" not in getattr(prov, "capabilities", ["read"]):
                return {"ok": False, "read_only": True, "prompt": full_prompt, "detail": f"{pname} 暂不支持无头投递，请复制 Prompt。"}
            ok, detail = prov.send_message(target_sid, full_prompt, cwd=cwd, dry_run=dry_run)
            self.state.log_audit("dispatch_existing" if ok else "dispatch_failed", f"向已有会话 {target_sid[:8]} 派单: {full_prompt[:120]}", {"cwd": cwd, "subdir": subdir, "dry_run": dry_run})
            self.bus.publish({"type": "session_updated", "action": "dispatch_existing"})
            self.invalidate()
            return {"ok": ok, "mode": "existing", "uid": f"{pname}:{target_sid}", "prompt": full_prompt, "detail": detail, "dry_run": dry_run}

        # Case 2: spawn NEW session
        if "spawn" not in getattr(prov, "capabilities", ["read"]):
            return {"ok": False, "read_only": True, "prompt": full_prompt, "detail": f"{pname} 暂不支持自动新建会话，请复制 Prompt 到客户端执行。"}
        existing_ids = {s.session_id for s in prov.list_sessions(limit=60)}
        since = time.time()
        ok, detail = prov.spawn_task(cwd, full_prompt, worktree=worktree, dry_run=dry_run)
        self.state.log_audit("spawn" if ok else "spawn_failed", f"{'[DRY-RUN] ' if dry_run else ''}在 {cwd} 新建 {pname} 任务: {full_prompt[:120]}", {"cwd": cwd, "subdir": subdir, "worktree": worktree, "dry_run": dry_run})
        watch_level = payload.get("watch_level")
        bound_note = ""
        if ok and not dry_run and watch_level in VALID_LEVELS and watch_level != "off" and pname == "codex":
            threading.Thread(
                target=self._bind_spawned_watch,
                args=(prov, cwd, since, existing_ids, watch_level),
                daemon=True,
            ).start()
            bound_note = f"新会话启动后将自动绑定 {watch_level} 看护"
        self.bus.publish({"type": "session_updated", "action": "spawn"})
        self.invalidate()
        return {"ok": ok, "mode": "spawn", "prompt": full_prompt, "detail": detail, "note": bound_note, "dry_run": dry_run}

    def _bind_spawned_watch(self, prov, cwd: str, since: float, existing_ids: set[str], watch_level: str) -> None:
        deadline = time.time() + 45
        while time.time() < deadline:
            time.sleep(3)
            try:
                for s in prov.list_sessions(limit=30):
                    if s.cwd and os.path.abspath(s.cwd) == os.path.abspath(cwd) and s.session_id not in existing_ids and s.updated_at >= since - 5:
                        self.state.set_watch(s.uid, watch_level)
                        self.state.log_audit("watch", f"新派单会话已自动绑定 {watch_level}: {s.title} ({s.uid})")
                        self.bus.publish({"type": "watch_changed", "uid": s.uid, "level": watch_level})
                        self.invalidate()
                        return
            except Exception:
                continue

    def broadcast(self, payload: dict) -> dict:
        uids = payload.get("uids") or []
        if isinstance(uids, str):
            uids = [u.strip() for u in uids.split(",") if u.strip()]
        if not uids:
            return {"ok": False, "error": "请至少选择一个目标会话 uids"}
        dry_run = bool(payload.get("dry_run", False))
        results = []
        # Resolve the session table once to avoid N full-cache rebuilds inside the loop
        ov = self.overview(force=False)
        session_map = {x["uid"]: x for x in ov.get("sessions", [])}
        for uid in uids:
            try:
                s = session_map.get(uid)
                prov = self.providers.get(s["provider"]) if s else None
                r = self._send_resolved(s, prov, uid, payload.get("message") or "", payload.get("checklist_ids"), dry_run, _invalidate=False)
                results.append({"uid": uid, "ok": bool(r.get("ok")), "detail": r.get("detail") or r.get("error", ""), "read_only": bool(r.get("read_only")), "message": r.get("message")})
            except Exception as e:
                results.append({"uid": uid, "ok": False, "detail": str(e)})
        self.invalidate()
        ok_count = sum(1 for r in results if r["ok"])
        self.bus.publish({"type": "broadcast_done", "count": ok_count, "total": len(results)})
        self.state.log_audit("broadcast", f"群发指令至 {len(uids)} 个会话：成功投递 {ok_count} 个" + ("（dry-run）" if dry_run else ""))
        self.invalidate()
        return {"ok": ok_count > 0, "sent": ok_count, "total": len(results), "results": results, "dry_run": dry_run}

    def verify(self, uid: str, subdir: str | None = None, dry_run: bool = False) -> dict:
        s, _ = self.find_session(uid)
        if not s:
            return {"passed": False, "error": f"找不到会话: {uid}"}
        wcfg = self.state.get_watch(uid)
        hint = f"{s.get('title', '')}\n{s.get('last_user_message', '')}"
        res = run_package_verify(s.get("cwd") or "", subdir=subdir, hint_text=hint, custom_script=wcfg.get("validator_script"), dry_run=dry_run)
        if not dry_run:
            self.state.set_verify_result(uid, res)
            self.state.log_audit("verify", f"手动包校验 {s['title']}: passed={res.get('passed')} ({res.get('errors')} errors, {res.get('warnings')} warnings)", {"uid": uid})
            self.bus.publish({"type": "verify_done", "uid": uid, "verify_result": res})
            self.invalidate()
        return res

    def detail(self, uid: str) -> dict | None:
        s, prov = self.find_session(uid)
        if not s:
            return None
        messages = []
        try:
            messages = prov.get_session_messages(s["session_id"], limit=20) if prov else []
        except Exception as e:
            messages = [{"role": "assistant", "text": f"读取对话失败: {e}", "ts": time.time()}]
        # Also try a subdir hinted in user message for images/git
        cwd = s.get("cwd") or ""
        sub_hint = ""
        try:
            from qa import infer_subdir
            sub_hint = infer_subdir(cwd, f"{s.get('title', '')}\n{s.get('last_user_message', '')}") or ""
        except Exception:
            pass
        scan_root = os.path.join(cwd, sub_hint) if sub_hint and os.path.isdir(os.path.join(cwd, sub_hint)) else cwd
        images = find_recent_images(scan_root)
        if not images and scan_root != cwd:
            images = find_recent_images(cwd)
        return {
            "session": s,
            "messages": messages,
            "recent_images": images,
            "git_summary": git_summary(scan_root if os.path.isdir(scan_root) else cwd),
            "verify_result": self.state.get_verify_result(uid),
            "watch": self.state.get_watch(uid),
            "scan_root": scan_root,
        }


class HelmRequestHandler(BaseHTTPRequestHandler):
    server_version = "Helm/1.0"
    protocol_version = "HTTP/1.1"

    @property
    def core(self) -> HelmCore:
        return self.server.core  # type: ignore[attr-defined]

    def log_message(self, fmt, *args) -> None:
        # Quiet default per-request noise; write concise access line only on 4xx/5xx
        pass

    def _cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _send_json(self, data, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _read_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        try:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            core = self.core

            if path in ("/", "/index.html"):
                if os.path.isfile(WEB_INDEX):
                    with open(WEB_INDEX, "rb") as f:
                        body = f.read()
                    self.send_response(200)
                    self._cors_headers()
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self._send_json({"error": "web/index.html 尚未生成"}, 404)
                return

            if path == "/favicon.ico":
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            if path == "/api/overview":
                force = qs.get("refresh", ["0"])[0] in ("1", "true")
                self._send_json(core.overview(force=force))
                return

            if path == "/api/projects":
                self._send_json({"projects": core.overview()["projects"]})
                return

            if path == "/api/sessions":
                self._send_json({"sessions": core.overview()["sessions"]})
                return

            if path.startswith("/api/sessions/") and path.endswith("/detail"):
                raw_uid = path[len("/api/sessions/"):-len("/detail")]
                uid = unquote(raw_uid)
                d = core.detail(uid)
                if d is None:
                    self._send_json({"error": f"会话不存在: {uid}"}, 404)
                else:
                    self._send_json(d)
                return

            if path == "/api/fs/dirs":
                p = qs.get("path", [""])[0]
                try:
                    self._send_json(scan_fs_dirs(p))
                except ValueError as e:
                    self._send_json({"error": str(e)}, 400)
                return

            if path == "/api/checklists":
                self._send_json({"checklists": core.state.get_checklists()})
                return

            if path == "/api/follows":
                self._send_json(core.state.get_follows())
                return

            if path == "/api/audit":
                self._send_json({"audit": core.state.audit_recent(100)})
                return

            if path == "/api/image":
                img_path = unquote(qs.get("path", [""])[0])
                self._serve_image(img_path)
                return

            if path == "/api/events":
                self._serve_sse()
                return

            self._send_json({"error": f"未知接口: {path}"}, 404)
        except BrokenPipeError:
            pass
        except Exception as e:
            self._send_json({"error": str(e)}, 500)

    def _serve_image(self, path: str) -> None:
        allowed_ext = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif"}
        ext = os.path.splitext(path)[1].lower()
        if ext not in allowed_ext or not path or not os.path.isfile(path):
            self._send_json({"error": "图片不存在或类型不支持"}, 404)
            return
        try:
            size = os.path.getsize(path)
            if size > 30 * 1024 * 1024:
                self._send_json({"error": "图片过大"}, 413)
                return
            with open(path, "rb") as f:
                data = f.read()
            # Magic byte verification to prevent arbitrary file reads
            is_valid = False
            if ext == ".png" and data.startswith(b"\x89PNG"):
                is_valid = True
            elif ext in (".jpg", ".jpeg") and data.startswith(b"\xff\xd8"):
                is_valid = True
            elif ext == ".gif" and data.startswith(b"GIF8"):
                is_valid = True
            elif ext == ".webp" and data.startswith(b"RIFF") and b"WEBP" in data[:16]:
                is_valid = True
            if not is_valid:
                self._send_json({"error": "非有效图片文件"}, 400)
                return
            self.send_response(200)
            self._cors_headers()
            self.send_header("Content-Type", allowed_ext[ext])
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "private, max-age=30")
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _serve_sse(self) -> None:
        q = self.core.bus.subscribe()
        try:
            self.send_response(200)
            self._cors_headers()
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while True:
                try:
                    ev = q.get(timeout=15)
                    payload = f"event: {ev.get('type', 'message')}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
                    self.wfile.write(payload.encode("utf-8"))
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": heartbeat\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.core.bus.unsubscribe(q)

    def do_POST(self) -> None:
        try:
            path = urlparse(self.path).path
            body = self._read_body()
            core = self.core

            if path == "/api/watch":
                uid = str(body.get("uid") or "").strip()
                level = str(body.get("level") or "off")
                if not uid:
                    self._send_json({"ok": False, "error": "uid 不能为空"}, 400)
                    return
                try:
                    cfg = core.state.set_watch(uid, level, body.get("auto_reply_text"))
                except ValueError as e:
                    self._send_json({"ok": False, "error": str(e)}, 400)
                    return
                core.state.log_audit("watch", f"设置看护 {uid} -> {cfg['level']}")
                core.bus.publish({"type": "watch_changed", "uid": uid, "level": cfg["level"]})
                core.invalidate()
                self._send_json({"ok": True, "uid": uid, "watch": cfg})
                return

            if path == "/api/send":
                uid = str(body.get("uid") or "").strip()
                res = core.send(uid, body.get("message") or "", body.get("checklist_ids"), dry_run=bool(body.get("dry_run")))
                self._send_json(res, 200)
                return

            if path == "/api/spawn":
                res = core.spawn(body)
                self._send_json(res, 200 if res.get("ok") or res.get("read_only") else 400)
                return

            if path == "/api/broadcast":
                res = core.broadcast(body)
                self._send_json(res, 200 if res.get("results") is not None else 400)
                return

            if path == "/api/verify":
                uid = str(body.get("uid") or "").strip()
                res = core.verify(uid, body.get("subdir"), dry_run=bool(body.get("dry_run")))
                self._send_json(res)
                return

            if path == "/api/checklists":
                try:
                    rec = core.state.upsert_checklist(body)
                    core.bus.publish({"type": "checklists_updated"})
                    self._send_json({"ok": True, "checklist": rec})
                except ValueError as e:
                    self._send_json({"ok": False, "error": str(e)}, 400)
                return

            if path == "/api/checklists/delete":
                ok = core.state.delete_checklist(str(body.get("id") or ""))
                core.bus.publish({"type": "checklists_updated"})
                self._send_json({"ok": ok})
                return

            if path == "/api/follows":
                try:
                    follows = core.state.update_follows(body)
                except ValueError as e:
                    self._send_json({"ok": False, "error": str(e)}, 400)
                    return
                core.bus.publish({"type": "follows_updated"})
                core.invalidate()
                self._send_json({"ok": True, "follows": follows})
                return

            self._send_json({"error": f"未知接口: {path}"}, 404)
        except json.JSONDecodeError as e:
            self._send_json({"error": f"JSON 解析失败: {e}"}, 400)
        except Exception as e:
            self._send_json({"error": str(e)}, 500)


class HelmHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, RequestHandlerClass, core: HelmCore):
        super().__init__(server_address, RequestHandlerClass)
        self.core = core


def main() -> None:
    ap = argparse.ArgumentParser(description="Helm 多 Agent 舰队控制台")
    ap.add_argument("--host", default=DEFAULT_HOST, help="监听地址，默认 127.0.0.1（局域网访问传 0.0.0.0）")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT, help="监听端口，默认 8765")
    ap.add_argument("--poll-interval", type=float, default=float(os.environ.get("HELM_POLL_INTERVAL", "12")), help="看护巡检间隔秒数")
    ap.add_argument("--dead-timeout", type=float, default=float(os.environ.get("HELM_DEAD_TIMEOUT", "600")), help="卡死判定无字节增长超时秒数")
    ap.add_argument("--no-watch", action="store_true", help="不启动后台看护线程（仅只读与手动操作）")
    ap.add_argument("--dry-run", action="store_true", help="所有投递指令只拼装不实际发送（安全演练模式）")
    ap.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    args = ap.parse_args()

    core = HelmCore(poll_interval=args.poll_interval, dead_timeout=args.dead_timeout, dry_run=args.dry_run, enable_watch=not args.no_watch)
    core.start()
    server = HelmHTTPServer((args.host, args.port), HelmRequestHandler, core)
    url = f"http://{args.host}:{args.port}"
    print(f"[Helm] 服务已启动: {url} | 看护线程: {'关闭' if args.no_watch else '开启'} | dry-run: {args.dry_run}", flush=True)
    if args.open:
        threading.Timer(0.8, lambda: webbrowser.open(f"http://{'127.0.0.1' if args.host == '0.0.0.0' else args.host}:{args.port}")).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[Helm] 正在停止...", flush=True)
    finally:
        core.stop()
        server.server_close()


if __name__ == "__main__":
    main()
