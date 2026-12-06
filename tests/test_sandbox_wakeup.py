"""Tests for Phase 6 sandbox runner, WakeupService, ExecutorService preemption, and API."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import struct
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from sophos.api import create_app
from sophos.config import settings
from sophos.file_store import StoredFile
from sophos.onebot_adapter import OneBot11Adapter
from sophos.platform import Capability, ConversationKind, ConversationRef, IdentityRef
from sophos.sandbox import ExecutorService, SandboxError, quota_for_user
from sophos.tools.sandbox import DispatchTaskTool
from sophos.trigger_engine import get_trigger_engine
from sophos.wakeup import WakeupEvent, WakeupService, format_wakeup_block


def _load_runner_module():
    spec = importlib.util.spec_from_file_location(
        "sandbox_runner_app",
        Path(__file__).resolve().parent.parent / "sandbox_runner" / "app.py",
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestSandboxRunnerSafety(unittest.TestCase):
    def test_safe_workspace_path_blocks_traversal_and_symlink_escape(self) -> None:
        runner = _load_runner_module()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            ws.mkdir()
            outside = root / "secret.txt"
            outside.write_text("secret")

            ok = runner._safe_workspace_path(ws, "sub/a.py")
            self.assertEqual(ok, (ws / "sub" / "a.py").resolve())

            ok_prefixed = runner._safe_workspace_path(ws, "/workspace/out.png")
            self.assertEqual(ok_prefixed, (ws / "out.png").resolve())

            with self.assertRaises(web.HTTPBadRequest):
                runner._safe_workspace_path(ws, "../secret.txt")

            link = ws / "escape"
            link.symlink_to(outside)
            with self.assertRaises(web.HTTPBadRequest):
                runner._safe_workspace_path(ws, "escape")

    def test_demux_docker_stream(self) -> None:
        runner = _load_runner_module()
        payload = (
            struct.pack(">BBBBI", 1, 0, 0, 0, 5)
            + b"hello"
            + struct.pack(">BBBBI", 2, 0, 0, 0, 4)
            + b"warn"
        )
        out, err = runner._demux_docker_stream(payload)
        self.assertEqual(out, b"hello")
        self.assertEqual(err, b"warn")


class TestWakeupFormattingAndLocking(unittest.IsolatedAsyncioTestCase):
    def test_format_wakeup_block(self) -> None:
        block = format_wakeup_block(
            [
                {
                    "source": "task_done",
                    "payload": {
                        "task_id": "sb_abc",
                        "status": "completed",
                        "goal": "画折线图",
                        "brief": "已生成折线图",
                        "duration_seconds": 3.4,
                        "artifacts": [{"file_id": 99, "filename": "chart.png", "kind": "image", "summary": "折线图"}],
                        "workspace_changes": ["plot.py", "chart.png"],
                        "reply_to_message_id": 1234,
                    },
                }
            ]
        )
        self.assertIn("[主动唤醒 · 后台任务 sb_abc]", block)
        self.assertIn("#f99 (chart.png, image)", block)
        self.assertIn("#1234", block)

    async def test_wakeup_waits_for_conversation_lock_and_coalesces(self) -> None:
        events_db: list[dict[str, Any]] = []
        next_id = 1

        pool = MagicMock()

        async def _fetchval(sql: str, *args: Any):
            nonlocal next_id
            if "INSERT INTO wakeup_events" in sql:
                eid = next_id
                next_id += 1
                events_db.append(
                    {
                        "id": eid,
                        "source": args[0],
                        "conversation_id": args[1],
                        "trigger_user_id": args[2],
                        "priority": args[3],
                        "entry_node": args[4],
                        "coalesce_key": args[5],
                        "wakeup_depth": args[6],
                        "status": "pending",
                        "payload": json.loads(args[7]),
                        "expires_at": args[8],
                    }
                )
                return eid
            return None

        async def _fetch(sql: str, *args: Any):
            if "UPDATE wakeup_events" in sql and "RETURNING *" in sql:
                cid = args[0]
                claimed = [e for e in events_db if e["conversation_id"] == cid and e["status"] == "pending"]
                for e in claimed:
                    e["status"] = "processing"
                return claimed
            return []

        async def _execute(sql: str, *args: Any):
            if "SET status = $2" in sql:
                for e in events_db:
                    if e["id"] in args[0]:
                        e["status"] = args[1]
            return "OK"

        pool.fetchval = AsyncMock(side_effect=_fetchval)
        pool.fetch = AsyncMock(side_effect=_fetch)
        pool.execute = AsyncMock(side_effect=_execute)

        conv = ConversationRef(10, 1, ConversationKind.GROUP, "999", display_name="测试群")
        platform_store = MagicMock()
        platform_store.get_conversation = AsyncMock(return_value=conv)

        adapter = MagicMock()
        adapter.binding_id = 1
        adapter.self_identity = IdentityRef(1, 1, "qq", "global", "10000", "Bot")
        adapter.capabilities = frozenset({Capability.MESSAGE_SEND})
        router = MagicMock()
        router.for_account = MagicMock(return_value=adapter)

        svc = WakeupService(
            pool=pool,
            store=MagicMock(),
            platform_store=platform_store,
            router=router,
            message_service=MagicMock(),
            provider_mgr=MagicMock(),
            coalesce_seconds=0.05,
        )

        captured_ctxs: list[Any] = []

        async def _fake_trigger(ctx: Any) -> None:
            captured_ctxs.append(ctx)

        lock = get_trigger_engine().get_conversation_lock(10)
        with (
            patch("sophos.pipeline._handle_llm_trigger", new=_fake_trigger),
            patch("sophos.wakeup.observability.trigger_event", new=AsyncMock(return_value=1)),
            patch("sophos.wakeup.observability.update_trigger", new=AsyncMock()),
        ):
            async with lock:
                await svc.enqueue(WakeupEvent(source="task_done", conversation_id=10, payload={"task_id": "t1"}))
                await svc.enqueue(WakeupEvent(source="task_done", conversation_id=10, payload={"task_id": "t2"}))
                await asyncio.sleep(0.08)
                # Still held by lock -> must not have run yet
                self.assertEqual(len(captured_ctxs), 0)

            await asyncio.sleep(0.15)
            await svc.close()

        # Both events coalesced into a single wakeup execution once lock released
        self.assertEqual(len(captured_ctxs), 1)
        self.assertEqual(captured_ctxs[0].state["entry_node_override"], "actor")
        self.assertEqual(captured_ctxs[0].state["wakeup_depth"], 1)
        extra_block = captured_ctxs[0].state["extra_turn_blocks"][0]
        self.assertIn("t1", extra_block)
        self.assertIn("t2", extra_block)
        self.assertTrue(all(e["status"] == "done" for e in events_db))


class TestExecutorPreemptionAndFlow(unittest.IsolatedAsyncioTestCase):
    async def test_master_preempts_non_master_and_runs_executor_loop(self) -> None:
        tasks_db: dict[str, dict[str, Any]] = {}
        pool = MagicMock()

        async def _fetchrow(sql: str, *args: Any):
            q = " ".join(sql.split())
            if "INSERT INTO sandbox_workspaces" in q:
                return {"conversation_id": args[0], "network_mode": "egress", "pinned": False}
            if "SELECT * FROM sandbox_tasks WHERE task_id = $1" in q:
                return tasks_db.get(args[0])
            return None

        async def _execute(sql: str, *args: Any):
            q = " ".join(sql.split())
            if "INSERT INTO sandbox_tasks" in q:
                tasks_db[args[0]] = {
                    "task_id": args[0],
                    "conversation_id": args[1],
                    "requested_by_user_id": args[2],
                    "reply_to_message_id": args[3],
                    "is_master": args[4],
                    "status": "queued",
                    "goal": args[5],
                    "instructions": args[6],
                    "input_file_ids": list(args[7]),
                    "wakeup_depth": args[8],
                    "brief": None,
                    "error": None,
                }
            elif "SET status = 'running'" in q:
                tasks_db[args[0]]["status"] = "running"
            elif "UPDATE sandbox_tasks SET status = $2, brief = $3" in q:
                tasks_db[args[0]]["status"] = args[1]
                tasks_db[args[0]]["brief"] = args[2]
            elif "UPDATE sandbox_tasks SET status = $2, error = $3" in q:
                tasks_db[args[0]]["status"] = args[1]
                tasks_db[args[0]]["error"] = args[2]
            return "OK"

        pool.fetchrow = AsyncMock(side_effect=_fetchrow)
        pool.execute = AsyncMock(side_effect=_execute)

        slow_started = asyncio.Event()

        async def _fake_chat(_provider: Any, messages: list[dict[str, Any]], **_kwargs: Any):
            text = messages[1]["content"]
            if "slow_user_task" in text:
                slow_started.set()
                await asyncio.sleep(5)
                return {"message": {"role": "assistant", "content": "never"}}
            # Master task: round 1 calls write_file + export_file, round 2 calls finish_task
            if len(messages) == 2:
                return {
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "c1",
                                "function": {
                                    "name": "write_file",
                                    "arguments": json.dumps({"path": "out.txt", "content": "hi"}),
                                },
                            },
                            {
                                "id": "c2",
                                "function": {
                                    "name": "export_file",
                                    "arguments": json.dumps({"path": "out.txt", "summary": "结果文本"}),
                                },
                            },
                        ],
                    }
                }
            return {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "c3",
                            "function": {
                                "name": "finish_task",
                                "arguments": json.dumps({"brief": "已生成 out.txt (#f77)", "status": "completed"}),
                            },
                        }
                    ],
                }
            }

        client = MagicMock()
        client.is_configured = MagicMock(return_value=True)
        client.fs_write = AsyncMock(return_value={"path": "out.txt", "size_bytes": 2, "workspace_bytes": 2})
        client.export_file = AsyncMock(return_value=(b"hi", "out.txt"))
        client.stop_workspace = AsyncMock(return_value={"status": "stopped"})
        client.close = AsyncMock()

        stored_file = StoredFile(
            id=77,
            sha256=b"\x01" * 32,
            md5=b"\x02" * 16,
            size_bytes=2,
            kind="file",
            mime_type="text/plain",
            width=None,
            height=None,
            frame_count=None,
            has_alpha=None,
            phash=None,
            stored=True,
        )
        file_store = MagicMock()
        file_store.put_bytes = AsyncMock(return_value=stored_file)

        provider_mgr = MagicMock()
        provider_mgr.get_executor_provider = MagicMock(return_value=MagicMock())

        wakeup = MagicMock()
        wakeups: list[WakeupEvent] = []

        async def _enqueue(ev: WakeupEvent):
            wakeups.append(ev)
            return len(wakeups)

        wakeup.enqueue = AsyncMock(side_effect=_enqueue)

        svc = ExecutorService(
            pool=pool,
            file_store=file_store,
            provider_mgr=provider_mgr,
            sandbox_client=client,
            wakeup_service=wakeup,
        )

        with (
            patch("sophos.sandbox.permission.is_master", side_effect=lambda uid: uid == 1),
            patch("sophos.sandbox.observability.chat", new=_fake_chat),
        ):
            # 1. Non-master dispatches slow task
            u_res = await svc.dispatch_task(conversation_id=10, requested_by_user_id=2, goal="slow_user_task")
            await asyncio.wait_for(slow_started.wait(), timeout=2.0)

            # Non-master cooldown blocks immediate second dispatch
            with self.assertRaises(SandboxError):
                await svc.dispatch_task(conversation_id=10, requested_by_user_id=2, goal="second_task")

            # 2. Master dispatches -> preempts non-master task immediately & runs to completion!
            m_res = await svc.dispatch_task(conversation_id=20, requested_by_user_id=1, goal="master_task")
            for _ in range(40):
                if tasks_db[m_res["task_id"]]["status"] == "completed":
                    break
                await asyncio.sleep(0.05)

            await svc.close()

        self.assertEqual(tasks_db[u_res["task_id"]]["status"], "preempted")
        self.assertEqual(tasks_db[m_res["task_id"]]["status"], "completed")
        self.assertEqual(tasks_db[m_res["task_id"]]["brief"], "已生成 out.txt (#f77)")
        client.stop_workspace.assert_awaited()
        # Both preempted user task and completed master task triggered wakeups
        statuses = {w.payload["task_id"]: w.payload["status"] for w in wakeups}
        self.assertEqual(statuses[u_res["task_id"]], "preempted")
        self.assertEqual(statuses[m_res["task_id"]], "completed")

    async def test_quota_diff_and_dispatch_tool(self) -> None:
        u_q = quota_for_user(is_master=False)
        m_q = quota_for_user(is_master=True)
        self.assertGreater(m_q.memory_mb, u_q.memory_mb)
        self.assertEqual(m_q.cooldown_seconds, 0)
        self.assertGreater(u_q.cooldown_seconds, 0)

        tool = DispatchTaskTool()
        res = await tool.execute({"goal": "test"}, {"executor_service": None, "conversation_id": 1})
        self.assertIn("error", res)


class TestOneBotFileUpload(unittest.IsolatedAsyncioTestCase):
    async def test_upload_file_cleans_up_handoff(self) -> None:
        api = MagicMock()
        api.call = AsyncMock(return_value={"message_id": 888})
        file_store = MagicMock()
        file_store.read = AsyncMock(return_value=b"csv,data\n1,2\n")
        adapter = OneBot11Adapter(
            api=api,
            platform_store=MagicMock(),
            binding_id=1,
            account_id=1,
            self_identity=IdentityRef(1, 1, "qq", "global", "1000", "Bot"),
            file_store=file_store,
        )
        self.assertIn(Capability.FILE_UPLOAD, adapter.capabilities)
        conv = ConversationRef(10, 1, ConversationKind.GROUP, "12345")

        with tempfile.TemporaryDirectory() as tmp, patch.object(settings, "handoff_dir", tmp):
            res = await adapter.upload_file(conv, file_id=5, filename="report.csv")
            self.assertEqual(res.external_message_id, "888")
            api.call.assert_awaited_once()
            # Handoff directory must be clean after upload
            self.assertEqual(list(Path(tmp).iterdir()), [])


class TestSandboxHTTPAPI(unittest.IsolatedAsyncioTestCase):
    async def test_overview_and_settings(self) -> None:
        executor = MagicMock()
        executor.is_available = MagicMock(return_value=True)
        executor.status_snapshot = MagicMock(
            return_value={
                "active_task_id": None,
                "active_conversation_id": None,
                "active_is_master": False,
                "queued_task_ids": [],
                "queue_length": 0,
            }
        )
        executor.client = MagicMock()
        executor.client.health = AsyncMock(return_value={"status": "ok", "image": "sophos-sandbox-env:local"})

        provider_mgr = MagicMock()
        provider_mgr.current_info = MagicMock(return_value={"alias": "p1", "model": "m1", "api_type": "openai"})
        provider_mgr.clear_executor = AsyncMock(return_value="已重置 executor 为跟随主模型")

        app = await create_app(
            pool=MagicMock(),
            provider_mgr=provider_mgr,
            memory_store=None,
            executor_service=executor,
        )
        with patch.object(settings, "webui_password", ""):
            async with TestClient(TestServer(app)) as client:
                resp = await client.get("/api/sandbox/overview")
                self.assertEqual(resp.status, 200)
                body = await resp.json()
                self.assertEqual(body["runner"]["status"], "ok")
                self.assertIn("sandbox_user_memory_mb", body["settings"])

                del_resp = await client.delete("/api/workflows/slots/executor")
                self.assertEqual(del_resp.status, 200)
                provider_mgr.clear_executor.assert_awaited_once()


class TestSandboxToolExecutionGuards(unittest.IsolatedAsyncioTestCase):
    async def test_permission_and_wakeup_depth_enforced_at_execution(self) -> None:
        from sophos.tools.sandbox import CancelTaskTool, CheckTasksTool, DispatchTaskTool
        from sophos.wakeup import MAX_WAKEUP_DEPTH

        executor = MagicMock()
        executor.is_available = MagicMock(return_value=True)
        executor.dispatch_task = AsyncMock(return_value={"task_id": "t1", "status": "queued"})
        executor.cancel_task = AsyncMock(return_value={"task_id": "t1", "status": "cancelled"})

        ctx = {
            "pool": MagicMock(),
            "conversation_id": 10,
            "user_id": 2,
            "sandbox_user_id": 2,
            "wakeup_depth": 0,
            "executor_service": executor,
        }

        with patch("sophos.tools.sandbox.permission.has_permission", new=AsyncMock(return_value=False)):
            r1 = await DispatchTaskTool().execute({"goal": "test"}, ctx)
            r2 = await CheckTasksTool().execute({}, ctx)
            r3 = await CancelTaskTool().execute({"task_id": "t1"}, ctx)
            self.assertIn("sandbox.exec", r1["error"])
            self.assertIn("sandbox.exec", r2["error"])
            self.assertIn("sandbox.exec", r3["error"])
            executor.dispatch_task.assert_not_awaited()
            executor.cancel_task.assert_not_awaited()

        with patch("sophos.tools.sandbox.permission.has_permission", new=AsyncMock(return_value=True)):
            deep_ctx = {**ctx, "wakeup_depth": MAX_WAKEUP_DEPTH}
            r_deep = await DispatchTaskTool().execute({"goal": "loop"}, deep_ctx)
            self.assertIn("递归深度", r_deep["error"])
            executor.dispatch_task.assert_not_awaited()

            r_cancel = await CancelTaskTool().execute({"task_id": "t1"}, ctx)
            self.assertEqual(r_cancel["status"], "cancelled")
            executor.cancel_task.assert_awaited_once_with("t1", conversation_id=10)

    async def test_executor_truncation_retries_once_then_reports_failure(self) -> None:
        tasks_db: dict[str, dict[str, Any]] = {}
        pool = MagicMock()

        async def _fetchrow(sql: str, *args: Any):
            q = " ".join(sql.split())
            if "INSERT INTO sandbox_workspaces" in q:
                return {"conversation_id": args[0], "network_mode": "egress", "pinned": False}
            if "SELECT * FROM sandbox_tasks WHERE task_id = $1" in q:
                return tasks_db.get(args[0])
            return None

        async def _execute(sql: str, *args: Any):
            q = " ".join(sql.split())
            if "INSERT INTO sandbox_tasks" in q:
                tasks_db[args[0]] = {
                    "task_id": args[0],
                    "conversation_id": args[1],
                    "requested_by_user_id": args[2],
                    "reply_to_message_id": args[3],
                    "is_master": args[4],
                    "status": "queued",
                    "goal": args[5],
                    "instructions": args[6],
                    "input_file_ids": list(args[7]),
                    "wakeup_depth": args[8],
                    "brief": None,
                    "error": None,
                }
            elif "SET status = 'running'" in q:
                tasks_db[args[0]]["status"] = "running"
            elif "UPDATE sandbox_tasks SET status = $2, brief = $3" in q:
                tasks_db[args[0]]["status"] = args[1]
                tasks_db[args[0]]["brief"] = args[2]
                tasks_db[args[0]]["error"] = args[6]
            return "OK"

        pool.fetchrow = AsyncMock(side_effect=_fetchrow)
        pool.execute = AsyncMock(side_effect=_execute)

        seen_calls: list[tuple[int, int | None]] = []

        async def _always_truncated(_provider: Any, messages: list[dict[str, Any]], **kwargs: Any):
            seen_calls.append((len(messages), kwargs.get("max_tokens")))
            return {"message": {"role": "assistant", "content": ""}, "finish_reason": "length"}

        client = MagicMock()
        client.is_configured = MagicMock(return_value=True)
        client.close = AsyncMock()
        provider_mgr = MagicMock()
        provider_mgr.get_executor_provider = MagicMock(return_value=MagicMock())
        wakeups: list[WakeupEvent] = []
        wakeup = MagicMock()
        wakeup.enqueue = AsyncMock(side_effect=lambda ev: wakeups.append(ev) or len(wakeups))

        svc = ExecutorService(
            pool=pool,
            file_store=MagicMock(),
            provider_mgr=provider_mgr,
            sandbox_client=client,
            wakeup_service=wakeup,
        )
        with (
            patch("sophos.sandbox.permission.is_master", return_value=True),
            patch("sophos.sandbox.observability.chat", new=_always_truncated),
        ):
            res = await svc.dispatch_task(conversation_id=30, requested_by_user_id=1, goal="draw")
            for _ in range(40):
                if tasks_db[res["task_id"]]["status"] == "failed":
                    break
                await asyncio.sleep(0.05)

            # Retried exactly once with identical message list (no manual prompt nudge) and 16384 max_tokens
            self.assertEqual(seen_calls, [(2, 16384), (2, 16384)])
            self.assertEqual(tasks_db[res["task_id"]]["status"], "failed")
            self.assertIn("max_tokens", tasks_db[res["task_id"]]["error"])
            self.assertEqual(len(wakeups), 1)
            self.assertEqual(wakeups[0].payload["status"], "failed")
            self.assertIn("max_tokens", wakeups[0].payload["error"])
        await svc.close()


if __name__ == "__main__":
    unittest.main()
