"""L1 / L2 / L3 WatchEngine with strict turn idempotency and stall / 502 self-heal.

Re-exports AUTO_PATTERNS and CHOICE_PATTERNS for compatibility and inspection.
"""
from __future__ import annotations

import os
import queue
import shlex
import subprocess
import threading
import time
from typing import Any

from qa import run_package_verify
from rules import (
    AUTO_PATTERNS,
    CHOICE_PATTERNS,
    DEFAULT_AUTO_REPLY,
    STALL_RESUME_MESSAGE,
    classify_agent_message,
    extract_options,
    is_auto_confirmable,
    matches_choice,
)
from state import StateStore

__all__ = ["AUTO_PATTERNS", "CHOICE_PATTERNS", "DEFAULT_AUTO_REPLY", "EventBus", "WatchEngine", "compute_lane", "extract_options"]


def compute_lane(session: Any, watch_level: str = "off") -> str:
    """Map session status + watch level to one of the three board lanes."""
    status = session.get("status") if isinstance(session, dict) else getattr(session, "status", "idle")
    updated_at = session.get("updated_at", 0) if isinstance(session, dict) else getattr(session, "updated_at", 0)
    extra = session.get("extra", {}) if isinstance(session, dict) else getattr(session, "extra", {})

    if status == "failed" or status == "needs_choice":
        return "needs_attention"
    if status == "needs_confirm":
        return "autopilot" if watch_level in ("L2", "L3") else "needs_attention"
    if status == "running" or extra.get("turn_status") == "inProgress":
        return "autopilot"
    # completed / idle
    if watch_level in ("L2", "L3") and updated_at and (time.time() - float(updated_at) < 900):
        return "autopilot"
    return "ready_or_done"


class EventBus:
    """Lightweight in-process pub/sub for Server-Sent Events."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: set[queue.Queue] = set()

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=200)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def publish(self, event: dict) -> None:
        payload = dict(event)
        payload.setdefault("ts", time.time())
        with self._lock:
            targets = list(self._subscribers)
        for q in targets:
            try:
                q.put_nowait(payload)
            except queue.Full:
                pass


class WatchEngine:
    def __init__(
        self,
        providers: dict,
        state: StateStore,
        bus: EventBus | None = None,
        poll_interval: float = 12.0,
        dead_timeout: float = 600.0,
        max_stall_retries: int = 3,
        dry_run: bool | None = None,
        send_override=None,
    ) -> None:
        self.providers = providers
        self.state = state
        self.bus = bus or EventBus()
        self.poll_interval = float(poll_interval)
        self.dead_timeout = float(dead_timeout)
        self.max_stall_retries = int(max_stall_retries)
        self.dry_run = bool(int(os.environ.get("HELM_DRY_RUN", "0"))) if dry_run is None else dry_run
        self.send_override = send_override
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._session_locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._notified_choice: dict[str, str] = {}

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run_loop, name="helm-watch-engine", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run_loop(self) -> None:
        # Initial small delay so HTTP server is ready
        self._stop.wait(2.0)
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as e:
                self.state.log_audit("watch_error", f"看护巡检异常（已自动恢复）: {e}")
            self.bus.publish({"type": "poll"})
            self._stop.wait(self.poll_interval)

    def _lock_for(self, uid: str) -> threading.Lock:
        with self._locks_guard:
            return self._session_locks.setdefault(uid, threading.Lock())

    def _dispatch_send(self, provider, session, text: str) -> tuple[bool, str]:
        cwd = session.get("cwd") if isinstance(session, dict) else getattr(session, "cwd", "")
        sid = session.get("session_id") if isinstance(session, dict) else getattr(session, "session_id", "")
        uid = session.get("uid") if isinstance(session, dict) else getattr(session, "uid", "")
        with self._lock_for(uid):
            if self.send_override is not None:
                return self.send_override(session, text)
            return provider.send_message(sid, text, cwd=cwd or None, dry_run=self.dry_run)

    def _fetch_recent_by_provider(self, watched_uids: list[str]) -> dict[str, Any]:
        by_prov: dict[str, list[str]] = {}
        for uid in watched_uids:
            pname, _, sid = uid.partition(":")
            by_prov.setdefault(pname, []).append(sid)
        out: dict[str, Any] = {}
        for pname, sids in by_prov.items():
            prov = self.providers.get(pname)
            if not prov:
                continue
            try:
                sessions = prov.list_sessions(limit=120)
            except Exception:
                continue
            wanted = set(sids)
            for s in sessions:
                sid = s.get("session_id") if isinstance(s, dict) else s.session_id
                uid = s.get("uid") if isinstance(s, dict) else s.uid
                if sid in wanted or uid in watched_uids:
                    key = uid if isinstance(uid, str) else f"{pname}:{sid}"
                    out[key] = s
        return out

    def tick(self) -> list[dict]:
        """Execute one deterministic watch cycle. Returns list of actions taken."""
        actions: list[dict] = []
        watches = self.state.list_watches()
        active_uids = [uid for uid, cfg in watches.items() if cfg.get("level") in ("L1", "L2", "L3")]
        if not active_uids:
            return actions
        found = self._fetch_recent_by_provider(active_uids)

        for uid in active_uids:
            cfg = self.state.get_watch(uid)
            level = cfg.get("level", "off")
            s = found.get(uid)
            if not s:
                continue
            pname = s.get("provider") if isinstance(s, dict) else s.provider
            provider = self.providers.get(pname)
            if not provider or "send" not in (s.get("capabilities") if isinstance(s, dict) else s.capabilities):
                continue
            status = s.get("status") if isinstance(s, dict) else s.status
            turn_id = s.get("turn_id") if isinstance(s, dict) else s.turn_id
            last_agent = s.get("last_agent_message") if isinstance(s, dict) else s.last_agent_message
            extra = s.get("extra") if isinstance(s, dict) else s.extra
            extra = extra or {}

            # Choice interception: never auto-pick on any level
            if status == "needs_choice" or matches_choice(last_agent):
                if status != "running" and extra.get("turn_status") != "inProgress":
                    if self._notified_choice.get(uid) != turn_id:
                        self._notified_choice[uid] = turn_id
                        self.bus.publish({
                            "type": "needs_choice",
                            "uid": uid,
                            "turn_id": turn_id,
                            "title": s.get("title") if isinstance(s, dict) else s.title,
                            "options": extract_options(last_agent),
                        })
                        actions.append({"uid": uid, "action": "needs_choice", "turn_id": turn_id})
                continue

            if level not in ("L2", "L3"):
                continue  # L1 is strictly observe-only

            # 1) 502 / gateway / timeout failed-turn self-heal (max 3 retries per turn)
            if status == "failed":
                blob = (str(extra.get("error_json") or "") + "\n" + (last_agent or "")).lower()
                is_transient = any(k in blob for k in ("502", "bad gateway", "503", "504", "timeout", "timed out", "overloaded"))
                info = self.state.get_stall_info(uid, turn_id)
                if is_transient and int(info.get("count", 0)) < self.max_stall_retries:
                    if time.time() - float(info.get("last_at", 0)) > 30 or int(info.get("count", 0)) == 0:
                        ok, detail = self._dispatch_send(provider, s, STALL_RESUME_MESSAGE)
                        cnt = self.state.record_stall_retry(uid, turn_id)
                        if ok:
                            self.state.claim_turn(uid, turn_id)
                            self.state.log_audit("failover_resume", f"[{uid}] 检测到上游错误/超时，已发送断点续跑指令（第 {cnt} 次）", {"uid": uid, "turn_id": turn_id})
                            self.bus.publish({"type": "auto_replied", "uid": uid, "reason": "failover_502", "ok": True})
                            actions.append({"uid": uid, "action": "failover_resume", "ok": True, "count": cnt})
                        else:
                            self.state.log_audit("failover_failed", f"[{uid}] 断点续跑投递失败: {detail[:200]}", {"uid": uid})
                continue

            # 2) Stall guard for inProgress turns with zero rollout byte/mtime growth
            if status == "running" or extra.get("turn_status") == "inProgress":
                self._check_stall(uid, provider, s, turn_id, extra)
                continue

            # L3 QA hook triggers once per completed turn regardless of whether a confirm is asked
            if status == "completed":
                self._maybe_run_qa(uid, level, s, turn_id, cfg)

            # 3) L2/L3 safe confirmation auto-advance
            # Only consider turns that have actually completed (not still running).
            if extra.get("turn_status") not in ("completed", "", None):
                continue
            if not turn_id:
                continue
            if not self.state.can_auto_send(uid, turn_id, cooldown_sec=15.0):
                continue
            ok_to_auto, why = is_auto_confirmable(last_agent)
            if not ok_to_auto:
                continue
            if not self.state.claim_turn(uid, turn_id):
                continue  # another thread already handled this exact turn
            reply_text = cfg.get("auto_reply_text") or DEFAULT_AUTO_REPLY
            ok, detail = self._dispatch_send(provider, s, reply_text)
            if ok:
                self.state.note_auto_sent(uid)
                self.state.log_audit(
                    "auto_reply",
                    f"[{cfg.get('level')}] 自动回复 {s.get('title') if isinstance(s, dict) else s.title}: {reply_text}",
                    {"uid": uid, "turn_id": turn_id, "dry_run": self.dry_run},
                )
                self.bus.publish({"type": "auto_replied", "uid": uid, "turn_id": turn_id, "ok": True})
                actions.append({"uid": uid, "action": "auto_reply", "turn_id": turn_id, "ok": True, "text": reply_text})
            else:
                self.state.unclaim_turn(uid, turn_id)
                self.state.note_auto_fail(uid, turn_id)
                self.state.log_audit("auto_reply_failed", f"[{uid}] 自动回复投递失败: {detail[:300]}", {"uid": uid, "turn_id": turn_id})

        return actions

    def _check_stall(self, uid: str, provider, s, turn_id: str, extra: dict) -> None:
        rollout = extra.get("rollout_path") or extra.get("file") or ""
        size = -1
        mtime = 0.0
        if rollout and os.path.exists(rollout):
            try:
                st = os.stat(rollout)
                size = st.st_size
                mtime = st.st_mtime
            except OSError:
                pass
        else:
            updated = s.get("updated_at") if isinstance(s, dict) else s.updated_at
            mtime = float(updated or 0)
        now = time.time()
        track = self.state.get_stall_track(uid)
        if track.get("turn_id") != turn_id or track.get("size") != size or track.get("mtime") != mtime:
            # Progress happened -> reset growth timer (keep retry count per turn)
            self.state.set_stall_track(uid, {"turn_id": turn_id, "size": size, "mtime": mtime, "last_growth": now})
            return
        last_growth = float(track.get("last_growth") or now)
        info = self.state.get_stall_info(uid, turn_id)
        if now - last_growth >= self.dead_timeout and int(info.get("count", 0)) < self.max_stall_retries:
            if time.time() - float(info.get("last_at", 0)) < 120 and int(info.get("count", 0)) > 0:
                return
            ok, detail = self._dispatch_send(provider, s, STALL_RESUME_MESSAGE)
            cnt = self.state.record_stall_retry(uid, turn_id)
            if ok:
                self.state.set_stall_track(uid, {"turn_id": turn_id, "size": size, "mtime": mtime, "last_growth": now})
                self.state.log_audit("stall_resume", f"[{uid}] Turn 超过 {int(self.dead_timeout)}s 无字节增长，已发送卡死自愈指令（第 {cnt} 次）", {"uid": uid, "turn_id": turn_id})
                self.bus.publish({"type": "auto_replied", "uid": uid, "turn_id": turn_id, "reason": "stall_guard", "ok": True})
            else:
                self.state.log_audit("stall_resume_failed", f"[{uid}] 卡死自愈投递失败: {detail[:200]}", {"uid": uid})

    def _maybe_run_qa(self, uid: str, level: str, s: Any, turn_id: str, cfg: dict) -> None:
        if level != "L3" or not turn_id:
            return
        status = s.get("status") if isinstance(s, dict) else s.status
        if status != "completed" or self.state.is_qa_done(uid, turn_id):
            return
        self.state.mark_qa_done(uid, turn_id)
        cwd = s.get("cwd") if isinstance(s, dict) else s.cwd
        title = (s.get("title") if isinstance(s, dict) else s.title) or ""
        last_user = (s.get("last_user_message") if isinstance(s, dict) else s.last_user_message) or ""
        custom_script = cfg.get("validator_script")

        def _work():
            res = run_package_verify(cwd, subdir=None, hint_text=f"{title}\n{last_user}", custom_script=custom_script)
            self.state.set_verify_result(uid, res)
            self.state.log_audit("qa_verify", f"[{uid}] L3 包校验完成: passed={res['passed']} ({res['errors']} errors, {res['warnings']} warnings)", {"uid": uid, "turn_id": turn_id})
            self.bus.publish({"type": "verify_done", "uid": uid, "verify_result": res})
            # Optional external QA callback command (explicitly configured only)
            qa_cmd = cfg.get("qa_command")
            if qa_cmd:
                try:
                    subprocess.run(shlex.split(qa_cmd), cwd=cwd or None, capture_output=True, text=True, timeout=90)
                except Exception:
                    pass

        threading.Thread(target=_work, daemon=True, name=f"helm-qa-{uid[:12]}").start()
