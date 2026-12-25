"""Unit + integration tests for Helm.

Safety guarantees:
- All delivery / spawn / broadcast tests run with dry_run=True or mock send_override.
  subprocess.run and subprocess.Popen are monkeypatched with guards so NO real agent
  process can ever be spawned or receive test messages.
- StateStore for tests uses a temporary directory (never touches data/helm_state.json).
- Read-only adapter tests wrap sqlite3.connect to verify immutable=1 is NEVER used
  and mode=ro is requested, and verify main DB file mtimes stay untouched.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from rules import (  # noqa: E402
    AUTO_PATTERNS,
    CHOICE_PATTERNS,
    classify_agent_message,
    extract_options,
    is_auto_confirmable,
    matches_choice,
)
from providers import get_providers  # noqa: E402
from providers.base import UnifiedSession  # noqa: E402
from providers.codex_adapter import CodexAdapter  # noqa: E402
from providers.myflicker_adapter import MyFlickerAdapter  # noqa: E402
from providers.workbuddy_adapter import WorkBuddyAdapter  # noqa: E402
from state import StateStore  # noqa: E402
from watch import WatchEngine, compute_lane  # noqa: E402
import helm_server  # noqa: E402


def make_session(uid="codex:t1", status="needs_confirm", turn_id="turn-1", last_agent="请回复 OK 继续下一步。", cwd="/tmp", extra=None, caps=None):
    return UnifiedSession(
        uid=uid, provider=uid.split(":")[0], session_id=uid.split(":", 1)[1],
        title="测试会话", cwd=cwd, status=status, updated_at=time.time(),
        turn_id=turn_id, last_agent_message=last_agent, last_user_message="开始任务",
        capabilities=caps or ["read", "send", "spawn"], extra=extra or {"turn_status": "completed"},
    )


class FakeProvider:
    def __init__(self, name="codex", sessions=None):
        self.name = name
        self.sessions = sessions or []
        self.sent = []

    def list_sessions(self, limit=50):
        return list(self.sessions)

    def discover_projects(self):
        return []

    def to_public(self):
        return {"name": self.name, "label": self.name, "capabilities": list(getattr(self, "capabilities", ["read", "send"]))}

    def get_session_messages(self, session_id, limit=20):
        return [{"role": "assistant", "text": "ok", "ts": time.time()}]

    def send_message(self, session_id, message, cwd=None, dry_run=False):
        self.sent.append((session_id, message, cwd, dry_run))
        return True, "fake-sent"


class RulesTest(unittest.TestCase):
    def test_auto_patterns_match_markdown_and_variants(self):
        for text in ["请回复 OK", "回复 **OK** 进入开发", "建议确认这版美术", "回复「确认」继续", "继续推进吗？", "等你确认后开始"]:
            ok, _ = is_auto_confirmable(text)
            self.assertTrue(ok, f"should auto-confirm: {text}")

    def test_choice_overrides_auto_confirm(self):
        for text in [
            "请回复 OK 或确认方案：选 A「快速上线」还是 B「稳健打磨」？",
            "A、B、C 三选一，请确认后继续",
            "你选 A 和 B 哪个？确认后继续",
        ]:
            ok, _ = is_auto_confirmable(text)
            self.assertFalse(ok, f"choice must NOT auto-confirm: {text}")
            self.assertTrue(matches_choice(text))
            self.assertEqual(classify_agent_message(text), "needs_choice")

    def test_extract_options(self):
        text = "下一步怎么选？\n- A: 直接提审上线\n- **B：先补安卓帧率优化**\n- C. 保持现状观察\n请确认"
        opts = extract_options(text)
        keys = [o["key"] for o in opts]
        self.assertEqual(keys[:3], ["A", "B", "C"])
        self.assertIn("提审", opts[0]["label"])

    def test_lane_mapping(self):
        self.assertEqual(compute_lane(make_session(status="failed"), "L2"), "needs_attention")
        self.assertEqual(compute_lane(make_session(status="needs_choice"), "off"), "needs_attention")
        self.assertEqual(compute_lane(make_session(status="needs_confirm"), "L1"), "needs_attention")
        self.assertEqual(compute_lane(make_session(status="running"), "L1"), "autopilot")
        self.assertEqual(compute_lane(make_session(status="completed"), "off"), "ready_or_done")


class WatchEngineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="helm_test_state_")
        self.st = StateStore(data_dir=self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _engine(self, sessions, send_override=None, dry_run=True):
        prov = FakeProvider(sessions=sessions)
        bus_events = []
        from watch import EventBus
        bus = EventBus()
        eng = WatchEngine({"codex": prov}, self.st, bus, poll_interval=999, dry_run=dry_run, send_override=send_override)
        return eng, prov

    def test_l1_never_auto_replies(self):
        s = make_session(status="needs_confirm")
        eng, prov = self._engine([s])
        self.st.set_watch(s.uid, "L1")
        eng.tick()
        eng.tick()
        self.assertEqual(len(prov.sent), 0)
        self.assertEqual(self.st.get_handled(s.uid), None)

    def test_l2_idempotency_same_turn_never_replied_twice(self):
        s = make_session(status="needs_confirm", turn_id="turn-A", last_agent="回复 OK 继续")
        calls = []
        def fake_send(sess, text):
            calls.append((sess.uid if hasattr(sess, "uid") else sess["uid"], text, sess.turn_id if hasattr(sess, "turn_id") else sess["turn_id"]))
            return True, "ok"
        eng, _ = self._engine([s], send_override=fake_send)
        self.st.set_watch(s.uid, "L2")
        for _ in range(5):
            eng.tick()
        self.assertEqual(len(calls), 1, "same turn_id must be replied at most once")
        self.assertEqual(self.st.get_handled(s.uid), "turn-A")

        # New turn with a NEW turn_id -> allowed to auto-reply once again after anti-loop cooldown
        s.turn_id = "turn-B"
        s.updated_at = time.time()
        with self.st.lock:
            self.st._state["auto_last_at"][s.uid] = time.time() - 20.0
            self.st._save_state_locked()
        eng.tick()
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.st.get_handled(s.uid), "turn-B")

    def test_l2_never_sends_on_choice_even_without_fail(self):
        cases = [
            make_session("codex:c1", status="needs_choice", turn_id="t1", last_agent="选 A 还是 B？"),
            make_session("codex:c2", status="running", turn_id="t2", last_agent="回复 OK", extra={"turn_status": "inProgress"}),
        ]
        sent = []
        eng, _ = self._engine(cases, send_override=lambda s, t: (sent.append(t) or (True, "ok")))
        for s in cases:
            self.st.set_watch(s.uid, "L2")
        eng.tick()
        self.assertEqual(sent, [])

    def test_502_self_heal_max_three_retries_and_non_502_skipped(self):
        s502 = make_session("codex:f1", status="failed", turn_id="f-turn-1", last_agent="502 Bad Gateway upstream", extra={"turn_status": "failed", "error_json": '{"message":"502 Bad Gateway"}'})
        s_bug = make_session("codex:f2", status="failed", turn_id="f-turn-2", last_agent="AssertionError: 编译报错", extra={"turn_status": "failed"})
        sent = []
        eng, _ = self._engine([s502, s_bug], send_override=lambda s, t: (sent.append((s.uid if hasattr(s, "uid") else s["uid"], t)) or (True, "ok")))
        eng.dry_run = False  # test send_override path
        self.st.set_watch(s502.uid, "L2")
        self.st.set_watch(s_bug.uid, "L2")
        for _ in range(6):
            # Force bypass 30s backoff window via state mutation to test retry cap logic
            with self.st.lock:
                info = self.st._state["stall_retries"].get(s502.uid)
                if info:
                    info["last_at"] = time.time() - 100
                self.st._save_state_locked()
            eng.tick()
        uids_502 = [u for u, _ in sent if u == s502.uid]
        uids_bug = [u for u, _ in sent if u == s_bug.uid]
        self.assertEqual(len(uids_502), 3, "502 retry must stop at max_stall_retries=3")
        self.assertEqual(len(uids_bug), 0, "non-502 failure must NOT auto-reply")

    def test_stall_guard_timeout_sends_resume_once_and_resets_on_growth(self):
        # Use a real tiny file as rollout to test size/mtime tracking
        rpath = os.path.join(self.tmp, "rollout.jsonl")
        with open(rpath, "w") as f:
            f.write("line1\n")
        s = make_session("codex:st1", status="running", turn_id="st-turn-1", extra={"turn_status": "inProgress", "rollout_path": rpath})
        sent = []
        eng, _ = self._engine([s], send_override=lambda sess, t: (sent.append(t) or (True, "ok")), dry_run=False)
        self.st.set_watch(s.uid, "L2")
        # First tick establishes baseline track
        eng.tick()
        # Simulate stale growth time beyond dead_timeout
        with self.st.lock:
            tr = self.st._state["stall_track"][s.uid]
            tr["last_growth"] = time.time() - eng.dead_timeout - 10
            self.st._save_state_locked()
        eng.tick()
        self.assertEqual(len(sent), 1, "stalled turn should trigger one resume nudge")
        self.assertEqual(sent[0], "刚才执行因超时或上游波动中断，请从断点继续完成当前任务。")


class CommandAssemblyTest(unittest.TestCase):
    def test_codex_send_and_spawn_dry_run_never_invokes_subprocess(self):
        ad = CodexAdapter()
        with mock.patch("subprocess.run", side_effect=AssertionError("subprocess.run must not be called in dry-run")), \
             mock.patch("subprocess.Popen", side_effect=AssertionError("subprocess.Popen must not be called in dry-run")):
            ok, detail = ad.send_message("thread-xyz", "选 B", cwd="/Users/simon/Desktop/dev/code/games", dry_run=True)
            self.assertTrue(ok)
            payload = json.loads(detail)
            argv = payload["argv"]
            self.assertIn("queue", argv)
            self.assertIn("--thread", argv)
            self.assertIn("thread-xyz", argv)
            self.assertIn("--resume", argv)
            self.assertNotIn("-C", argv, "codex queue does not support -C flag")
            self.assertEqual(payload["cwd"], "/Users/simon/Desktop/dev/code/games")

            ok2, detail2 = ad.spawn_task("/Users/simon/Desktop/dev/code/games", "做新游戏", worktree=True, dry_run=True)
            self.assertTrue(ok2)
            argv2 = json.loads(detail2)["argv"]
            self.assertIn("exec", argv2)
            self.assertIn("-C", argv2)
            self.assertEqual(argv2[argv2.index("-C") + 1], "/Users/simon/Desktop/dev/code/games")
            self.assertIn("--worktree", argv2)
            self.assertIn("--skip-git-repo-check", argv2)

    def test_myflicker_and_workbuddy_dry_run(self):
        mf = MyFlickerAdapter()
        cb = WorkBuddyAdapter()
        with mock.patch("subprocess.Popen", side_effect=AssertionError("must not spawn")):
            ok, d = mf.send_message("abc123", "继续", cwd="/tmp/proj", dry_run=True)
            self.assertTrue(ok)
            a1 = json.loads(d)["argv"]
            self.assertIn("-r", a1)
            self.assertIn("abc123", a1)
            self.assertIn("-q", a1)
            self.assertIn("--cwd", a1)

            ok2, d2 = cb.send_message("sess-9", "继续", cwd="/tmp/proj", dry_run=True)
            self.assertTrue(ok2)
            a2 = json.loads(d2)["argv"]
            self.assertIn("--resume", a2)
            self.assertIn("sess-9", a2)
            self.assertIn("-p", a2)

    def test_prompt_composition_subdir_lock_and_path_traversal_guard(self):
        checklists = [{"id": "c1", "title": "防蓝屏", "content": "检查纹理上限"}]
        p = helm_server.build_dispatch_prompt("/Users/simon/Desktop/dev/code/games", "one-stroke-rescue", "修复卡顿", ["c1"], checklists)
        self.assertIn("/Users/simon/Desktop/dev/code/games", p)
        self.assertIn("one-stroke-rescue", p)
        self.assertIn("PROJECT.md", p)
        self.assertIn("检查纹理上限", p)
        # Wildcard subdir
        p2 = helm_server.build_dispatch_prompt("/Users/simon/Desktop/dev/code/games", "games/*", "开发关卡", None, checklists)
        self.assertIn("games/*", p2)
        # Traversal must be rejected
        with self.assertRaises(ValueError):
            helm_server.build_dispatch_prompt("/Users/simon/Desktop/dev/code/games", "../../etc", "越界", None, checklists)


class RealReadOnlyAdapterTest(unittest.TestCase):
    def test_all_adapters_read_real_data_without_immutable_or_db_writes(self):
        codex_home = os.path.expanduser("~/.codex")
        tracked_dbs = [os.path.join(codex_home, n) for n in ("state_5.sqlite", "thread_history_1.sqlite", "queue_1.sqlite") if os.path.exists(os.path.join(codex_home, n))]
        before_mtimes = {p: os.stat(p).st_mtime for p in tracked_dbs}

        connect_calls = []
        orig_connect = sqlite3.connect
        def spy_connect(database, *args, **kwargs):
            connect_calls.append(str(database))
            self.assertNotIn("immutable=1", str(database), "immutable=1 is strictly forbidden")
            return orig_connect(database, *args, **kwargs)

        provs = get_providers()
        self.assertIn("codex", provs)
        self.assertIn("myflicker", provs)
        self.assertIn("qoder", provs)
        self.assertIn("qoder-cn", provs)
        self.assertIn("workbuddy", provs)
        self.assertIn("minimax", provs)

        with mock.patch("sqlite3.connect", side_effect=spy_connect):
            for name, prov in provs.items():
                sessions = prov.list_sessions(limit=20)
                self.assertIsInstance(sessions, list)
                for s in sessions:
                    self.assertTrue(s.uid.startswith(name + ":"))
                    self.assertTrue(s.title)

        codex_sessions = provs["codex"].list_sessions(limit=20)
        if codex_sessions:
            # Check Chinese short name / title and cwd grouping present
            self.assertTrue(any(s.cwd for s in codex_sessions))
            named = [s for s in codex_sessions if s.title]
            self.assertGreater(len(named), 0)
            msgs = provs["codex"].get_session_messages(codex_sessions[0].session_id, limit=5)
            self.assertIsInstance(msgs, list)

        # Verify mode=ro URI used for Codex SQLite opens
        codex_db_uris = [c for c in connect_calls if "state_5.sqlite" in c or "thread_history_1.sqlite" in c]
        self.assertTrue(codex_db_uris)
        self.assertTrue(all("mode=ro" in u for u in codex_db_uris), f"all DB opens must use mode=ro: {codex_db_uris[:3]}")

        # Verify main DB files were never modified by Helm
        for p in tracked_dbs:
            self.assertEqual(os.stat(p).st_mtime, before_mtimes[p], f"main DB mtime changed for {p}")


class APITest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="helm_api_test_")
        st = StateStore(data_dir=self.tmp)
        self.fake_codex = FakeProvider("codex", [make_session("codex:test-api-1", status="needs_confirm")])
        self.fake_codex.sessions[0].cwd = os.path.dirname(os.path.abspath(__file__))
        self.fake_codex.capabilities = ["read", "send", "spawn"]
        self.provs = {"codex": self.fake_codex}
        self.core = helm_server.HelmCore(state=st, providers=self.provs, enable_watch=False, dry_run=False)
        self.server = helm_server.HelmHTTPServer(("127.0.0.1", 0), helm_server.HelmRequestHandler, self.core)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def req(self, path, method="GET", body=None):
        data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
        r = urllib.request.Request(self.base + path, data=data, method=method)
        if data:
            r.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(r, timeout=30) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode())

    def test_api_endpoints_and_safe_delivery_mock(self):
        # /api/overview
        code, ov = self.req("/api/overview")
        self.assertEqual(code, 200)
        self.assertIn("lanes", ov)
        self.assertIn("projects", ov)
        self.assertEqual(len(ov["checklists"]), 4)
        self.assertEqual(ov["lanes"]["needs_attention"][0]["attention_index"], 1)

        # /api/fs/dirs
        code, fs = self.req("/api/fs/dirs?path=" + urllib.request.quote(os.path.dirname(os.path.abspath(__file__))))
        self.assertEqual(code, 200)
        self.assertIn("dirs", fs)
        self.assertIn("current", fs)
        self.assertIn("parent", fs)
        code_err, _ = self.req("/api/fs/dirs?path=/nonexistent-helm-test-dir-xyz")
        self.assertEqual(code_err, 400)

        # /api/sessions/<uid>/detail (uid URL-encoded)
        uid = ov["lanes"]["needs_attention"][0]["uid"]
        code, det = self.req("/api/sessions/" + urllib.request.quote(uid, safe="") + "/detail")
        self.assertEqual(code, 200)
        self.assertIn("messages", det)
        self.assertIn("recent_images", det)
        self.assertIn("git_summary", det)

        # POST /api/watch (L2 allowed in isolated test server; watch loop NOT started)
        code, w = self.req("/api/watch", "POST", {"uid": uid, "level": "L2"})
        self.assertEqual(code, 200)
        self.assertTrue(w["ok"])
        self.assertEqual(self.core.state.get_watch(uid)["level"], "L2")
        code_bad, _ = self.req("/api/watch", "POST", {"uid": uid, "level": "L9"})
        self.assertEqual(code_bad, 400)

        # /api/send via mocked provider send_message (no subprocess at all)
        self.fake_codex.sent.clear()
        code, sr = self.req("/api/send", "POST", {"uid": uid, "message": "选 B", "checklist_ids": ["yoola-hide-debug"]})
        self.assertEqual(code, 200)
        self.assertTrue(sr["ok"])
        self.assertEqual(len(self.fake_codex.sent), 1)
        self.assertIn("选 B", self.fake_codex.sent[0][1])
        self.assertIn("#debug-capsule", self.fake_codex.sent[0][1])

        # /api/broadcast dry-run -> provider called with dry_run=True
        code, bc = self.req("/api/broadcast", "POST", {"uids": [uid], "message": "注意帧率", "checklist_ids": ["android-fps-budget"], "dry_run": True})
        self.assertEqual(code, 200)
        self.assertTrue(bc["dry_run"])

        # /api/spawn dry-run against real CodexAdapter (no real spawn)
        real_codex = CodexAdapter()
        self.provs["codex"] = real_codex
        self.core.invalidate()
        with mock.patch("subprocess.Popen", side_effect=AssertionError("Popen must not run")), mock.patch("subprocess.run", side_effect=AssertionError("run must not run")):
            code, sp = self.req("/api/spawn", "POST", {
                "provider": "codex", "cwd": "/Users/simon/Desktop/dev/code/games",
                "subdir": "one-stroke-rescue", "prompt": "测试派单拼装", "dry_run": True,
            })
            self.assertEqual(code, 200, str(sp))
            self.assertTrue(sp["ok"])
            self.assertIn("dry_run", sp["detail"])
            self.provs["codex"].capabilities = ["read", "send", "spawn"]

        # Checklists upsert and delete
        code, c = self.req("/api/checklists", "POST", {"id": "custom-rule-test", "title": "测试规则", "content": "测试内容"})
        self.assertTrue(c["ok"])
        code, _ = self.req("/api/checklists/delete", "POST", {"id": "custom-rule-test"})
        self.assertEqual(code, 200)
        code, all_cl = self.req("/api/checklists")
        self.assertNotIn("custom-rule-test", [x["id"] for x in all_cl["checklists"]])

    def test_follows_add_remove_persist_and_overview(self):
        self.core = self.server.core
        self.core.state.set_watch("dummy", "off")
        code, r1 = self.req("/api/follows", "POST", {"action": "add", "target": "project", "value": "/tmp/proj-a/"})
        self.assertEqual(code, 200)
        self.assertIn("/tmp/proj-a", r1["follows"]["projects"])

        code, r2 = self.req("/api/follows", "POST", {"action": "add", "target": "session", "value": "codex:test-api-1"})
        self.assertTrue(r2["ok"])
        self.assertIn("codex:test-api-1", r2["follows"]["sessions"])

        # overview reflects follows and includes followed project even without sessions
        self.core.invalidate()
        code, ov = self.req("/api/overview")
        self.assertEqual(code, 200)
        self.assertIn("follows", ov)
        self.assertIn("/tmp/proj-a", ov["follows"]["projects"])
        self.assertTrue(any(p["path"] == "/tmp/proj-a" and p.get("followed") for p in ov["projects"]))

        # Persisted on disk
        fresh = StateStore(data_dir=self.tmp)
        self.assertIn("/tmp/proj-a", fresh.get_follows()["projects"])

        # Remove
        code, r3 = self.req("/api/follows", "POST", {"action": "remove", "target": "project", "value": "/tmp/proj-a"})
        self.assertNotIn("/tmp/proj-a", r3["follows"]["projects"])
        self.assertIn("codex:test-api-1", r3["follows"]["sessions"])

        # Empty value -> 400
        code_bad, _ = self.req("/api/follows", "POST", {"action": "add", "target": "project", "value": "  "})
        self.assertEqual(code_bad, 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)
