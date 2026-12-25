"""Thread-safe local persistence for Helm state, checklists and audit log.

Writes always use `<file>.tmp` + `os.replace` atomic rename.
Only files under Helm's own `data/` directory are ever written.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import deque
from typing import Any

from rules import DEFAULT_AUTO_REPLY

DEFAULT_CHECKLISTS = [
    {
        "id": "android-blue-screen",
        "title": "安卓真机防蓝屏",
        "content": "安卓真机防蓝屏：检查 WebGL/Canvas 上下文创建、纹理尺寸上限与资源异步加载异常兜底。",
        "tags": ["android", "stability"],
    },
    {
        "id": "android-fps-budget",
        "title": "安卓低端机帧率预算",
        "content": "安卓低端机帧率优化：控制同屏粒子与阴影滤镜开销，避免每帧重复离屏渲染，保证稳定 30~60fps。",
        "tags": ["android", "performance"],
    },
    {
        "id": "yoola-hide-debug",
        "title": "隐藏调试浮层 (#debug-capsule / vConsole)",
        "content": "Yoola 平台打包规范：平台运行时模式下必须隐藏 #debug-capsule、#debug-rotate 与 vConsole 等调试浮层（0x0 / display:none），仅本地调试保留。",
        "tags": ["yoola", "package"],
    },
    {
        "id": "yoola-save-toast-and-difficulty",
        "title": "存档提示与关卡难度梯度",
        "content": "体验与变现规范：避免「本次进度暂未保存」提示条常驻不消失；后几关需显著拉开难度梯度以引导玩家看激励视频获取攻略。",
        "tags": ["yoola", "ux"],
    },
]

VALID_LEVELS = ("off", "L1", "L2", "L3")


class StateStore:
    def __init__(self, data_dir: str | None = None) -> None:
        root = os.path.dirname(os.path.abspath(__file__))
        self.data_dir = data_dir or os.path.join(root, "data")
        os.makedirs(self.data_dir, exist_ok=True)
        self.state_path = os.path.join(self.data_dir, "helm_state.json")
        self.checklists_path = os.path.join(self.data_dir, "checklists.json")
        self.audit_path = os.path.join(self.data_dir, "audit.log")
        self.lock = threading.RLock()
        self._audit_recent: deque = deque(maxlen=120)
        self._state = self._default_state()
        self._load_state()
        self._load_checklists()
        self._load_audit_recent()

    def _default_state(self) -> dict:
        return {
            "version": 1,
            "watch": {},
            "handled": {},
            "auto_fail": {},
            "auto_last_at": {},
            "stall_retries": {},
            "stall_track": {},
            "verify_results": {},
            "qa_done": {},
            "followed_projects": [],
            "followed_sessions": [],
            "follow_initialized": False,
        }

    def _load_state(self) -> None:
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            for k, v in self._default_state().items():
                if k not in data or not isinstance(data[k], type(v)):
                    data[k] = v
            self._state = data
        except Exception:
            self._state = self._default_state()

    def _load_checklists(self) -> None:
        with self.lock:
            if not os.path.exists(self.checklists_path):
                self._save_checklists_locked(list(DEFAULT_CHECKLISTS))
            else:
                try:
                    with open(self.checklists_path, "r", encoding="utf-8") as f:
                        items = json.load(f)
                    if not isinstance(items, list):
                        self._save_checklists_locked(list(DEFAULT_CHECKLISTS))
                except Exception:
                    self._save_checklists_locked(list(DEFAULT_CHECKLISTS))

    def _save_checklists_locked(self, items: list[dict]) -> None:
        self._atomic_write_json(self.checklists_path, items)

    def _atomic_write_json(self, path: str, payload: Any) -> None:
        tmp = f"{path}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)

    def _save_state_locked(self) -> None:
        self._atomic_write_json(self.state_path, self._state)

    def _load_audit_recent(self) -> None:
        try:
            with open(self.audit_path, "rb") as f:
                f.seek(0, 2)
                size = f.tell()
                f.seek(max(0, size - 131072))
                lines = f.read().decode("utf-8", errors="replace").splitlines()[-120:]
            for line in lines:
                try:
                    self._audit_recent.append(json.loads(line))
                except Exception:
                    continue
        except OSError:
            pass

    # ---------------- Watch configuration ----------------

    def list_watches(self) -> dict[str, dict]:
        with self.lock:
            return json.loads(json.dumps(self._state["watch"]))

    def get_watch(self, uid: str) -> dict:
        with self.lock:
            cfg = self._state["watch"].get(uid)
            if cfg:
                out = dict(cfg)
            else:
                out = {"level": "off"}
            out.setdefault("auto_reply_text", DEFAULT_AUTO_REPLY)
            return out

    def get_watch_map(self) -> dict[str, str]:
        with self.lock:
            return {uid: cfg.get("level", "off") for uid, cfg in self._state["watch"].items()}

    def set_watch(self, uid: str, level: str, auto_reply_text: str | None = None, extra: dict | None = None) -> dict:
        level = (level or "off").upper() if level != "off" else "off"
        if level not in VALID_LEVELS:
            raise ValueError(f"无效的看护档位: {level}（应为 off / L1 / L2 / L3）")
        with self.lock:
            cfg = self._state["watch"].setdefault(uid, {"auto_reply_text": DEFAULT_AUTO_REPLY})
            cfg["level"] = level
            if auto_reply_text:
                cfg["auto_reply_text"] = auto_reply_text
            if extra:
                for k, v in extra.items():
                    if v is not None:
                        cfg[k] = v
            cfg["updated_at"] = time.time()
            self._save_state_locked()
            return dict(cfg)

    # ---------------- Idempotency & turn tracking ----------------

    def get_handled_map(self) -> dict[str, str]:
        with self.lock:
            return dict(self._state["handled"])

    def get_handled(self, uid: str) -> str | None:
        with self.lock:
            return self._state["handled"].get(uid)

    def claim_turn(self, uid: str, turn_id: str) -> bool:
        """Atomically mark a turn as handled. Returns False if already claimed/handled."""
        with self.lock:
            if self._state["handled"].get(uid) == turn_id:
                return False
            self._state["handled"][uid] = turn_id
            self._save_state_locked()
            return True

    def unclaim_turn(self, uid: str, turn_id: str) -> None:
        with self.lock:
            if self._state["handled"].get(uid) == turn_id:
                self._state["handled"].pop(uid, None)
                self._save_state_locked()

    def can_auto_send(self, uid: str, turn_id: str, cooldown_sec: float = 20.0) -> bool:
        with self.lock:
            if self._state["handled"].get(uid) == turn_id:
                return False
            fail = self._state["auto_fail"].get(uid) or {}
            if fail.get("turn_id") == turn_id:
                if int(fail.get("count", 0)) >= 3 and time.time() - float(fail.get("last_at", 0)) > 300:
                    return False
                if time.time() - float(fail.get("last_at", 0)) < 60:
                    return False
            last_at = float(self._state["auto_last_at"].get(uid, 0))
            if time.time() - last_at < cooldown_sec:
                return False
            return True

    def note_auto_sent(self, uid: str) -> None:
        with self.lock:
            self._state["auto_last_at"][uid] = time.time()
            self._save_state_locked()

    def note_auto_fail(self, uid: str, turn_id: str) -> None:
        with self.lock:
            prev = self._state["auto_fail"].get(uid) or {}
            count = (int(prev.get("count", 0)) + 1) if prev.get("turn_id") == turn_id else 1
            self._state["auto_fail"][uid] = {"turn_id": turn_id, "count": count, "last_at": time.time()}
            self._save_state_locked()

    def get_stall_info(self, uid: str, turn_id: str) -> dict:
        with self.lock:
            info = self._state["stall_retries"].get(uid) or {}
            if info.get("turn_id") != turn_id:
                return {"turn_id": turn_id, "count": 0, "last_at": 0.0}
            return dict(info)

    def record_stall_retry(self, uid: str, turn_id: str) -> int:
        with self.lock:
            cur = self.get_stall_info(uid, turn_id)
            count = int(cur.get("count", 0)) + 1
            self._state["stall_retries"][uid] = {"turn_id": turn_id, "count": count, "last_at": time.time()}
            self._save_state_locked()
            return count

    def get_stall_track(self, uid: str) -> dict:
        with self.lock:
            return dict(self._state["stall_track"].get(uid) or {})

    def set_stall_track(self, uid: str, data: dict) -> None:
        with self.lock:
            self._state["stall_track"][uid] = data
            self._save_state_locked()

    def set_verify_result(self, uid: str, result: dict) -> None:
        with self.lock:
            self._state["verify_results"][uid] = dict(result)
            self._save_state_locked()

    def get_verify_result(self, uid: str) -> dict | None:
        with self.lock:
            r = self._state["verify_results"].get(uid)
            return dict(r) if r else None

    def get_verify_map(self) -> dict[str, dict]:
        with self.lock:
            return json.loads(json.dumps(self._state["verify_results"]))

    def is_qa_done(self, uid: str, turn_id: str) -> bool:
        with self.lock:
            return self._state["qa_done"].get(uid) == turn_id

    def mark_qa_done(self, uid: str, turn_id: str) -> None:
        with self.lock:
            self._state["qa_done"][uid] = turn_id
            self._save_state_locked()

    # ---------------- Followed projects & sessions ----------------

    def get_follows(self) -> dict:
        with self.lock:
            return {
                "projects": list(self._state.get("followed_projects") or []),
                "sessions": list(self._state.get("followed_sessions") or []),
                "initialized": bool(self._state.get("follow_initialized", False)),
            }

    def set_follow_initialized(self, initialized: bool = True) -> None:
        with self.lock:
            self._state["follow_initialized"] = bool(initialized)
            self._save_state_locked()

    def update_follows(self, body: dict) -> dict:
        """Add / remove / replace followed projects or sessions atomically."""
        action = str(body.get("action") or "add").lower()
        with self.lock:
            projs = list(self._state.get("followed_projects") or [])
            sids = list(self._state.get("followed_sessions") or [])

            if action == "set" or "projects" in body or "sessions" in body:
                if isinstance(body.get("projects"), list):
                    projs = []
                    for p in body["projects"]:
                        sp = os.path.abspath(os.path.expanduser(str(p).strip()))
                        if sp and sp not in projs:
                            projs.append(sp)
                if isinstance(body.get("sessions"), list):
                    sids = []
                    for u in body["sessions"]:
                        su = str(u).strip()
                        if su and su not in sids:
                            sids.append(su)
            else:
                target = str(body.get("target") or "project").lower()
                value = str(body.get("value") or "").strip()
                if not value:
                    raise ValueError("value 不能为空")
                values = body.get("values") if isinstance(body.get("values"), list) else [value]
                clean_values = []
                for v in values:
                    sv = str(v).strip()
                    if not sv:
                        continue
                    if target == "project":
                        sv = os.path.abspath(os.path.expanduser(sv))
                    clean_values.append(sv)
                if target == "session":
                    if action == "add":
                        sids.extend(v for v in clean_values if v not in sids)
                    elif action == "remove":
                        sids = [x for x in sids if x not in clean_values]
                    else:
                        raise ValueError(f"不支持的 action: {action}")
                else:
                    if action == "add":
                        projs.extend(v for v in clean_values if v not in projs)
                    elif action == "remove":
                        projs = [x for x in projs if x not in clean_values]
                    else:
                        raise ValueError(f"不支持的 action: {action}")

            self._state["followed_projects"] = projs
            self._state["followed_sessions"] = sids
            self._state["follow_initialized"] = True
            self._save_state_locked()
            return self.get_follows()

    # ---------------- Checklists ----------------

    def get_checklists(self) -> list[dict]:
        with self.lock:
            try:
                with open(self.checklists_path, "r", encoding="utf-8") as f:
                    items = json.load(f)
                return items if isinstance(items, list) else []
            except Exception:
                return list(DEFAULT_CHECKLISTS)

    def upsert_checklist(self, item: dict) -> dict:
        title = str(item.get("title") or "").strip()
        content = str(item.get("content") or "").strip()
        if not title or not content:
            raise ValueError("title 与 content 不能为空")
        with self.lock:
            items = self.get_checklists()
            cid = str(item.get("id") or "").strip()
            if not cid:
                base = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40] or "rule"
                cid = base
                suffix = 2
                existing_ids = {x["id"] for x in items}
                while cid in existing_ids:
                    cid = f"{base}-{suffix}"
                    suffix += 1
            tags = item.get("tags") or []
            if isinstance(tags, str):
                tags = [t.strip() for t in tags.split(",") if t.strip()]
            record = {"id": cid, "title": title, "content": content, "tags": tags}
            replaced = False
            for i, old in enumerate(items):
                if old.get("id") == cid:
                    items[i] = record
                    replaced = True
                    break
            if not replaced:
                items.append(record)
            self._save_checklists_locked(items)
            return record

    def delete_checklist(self, cid: str) -> bool:
        with self.lock:
            items = self.get_checklists()
            new_items = [x for x in items if x.get("id") != cid]
            if len(new_items) == len(items):
                return False
            self._save_checklists_locked(new_items)
            return True

    # ---------------- Audit log ----------------

    def log_audit(self, kind: str, message: str, extra: dict | None = None) -> dict:
        entry = {"ts": time.time(), "kind": kind, "message": message}
        if extra:
            for k, v in extra.items():
                if k not in ("ts", "kind", "message"):
                    entry[k] = v
        with self.lock:
            self._audit_recent.append(entry)
            try:
                with open(self.audit_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            except OSError:
                pass
        return entry

    def audit_recent(self, limit: int = 30) -> list[dict]:
        with self.lock:
            items = list(self._audit_recent)[-limit:]
        return list(reversed(items))
