"""阶段一：确定性护栏与进程组沙箱回归测试（零 Token 消耗）。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from deepagents.backends import CompositeBackend
from langchain.agents import create_agent
from langchain.agents.middleware import ToolErrorMiddleware
from langchain.agents.middleware.types import ModelRequest, ModelResponse, ToolCallRequest
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel, GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from PIL import Image

from app.agent.runtime.backend import AsyncLocalShellBackend, ProcessTracker, build_backend
from app.agent.harness.context.images import (
    TURN_ATTACHMENT_STATE,
    TurnAttachmentState,
)
from app.agent.runtime.contracts import AttachmentMention, AttachmentQueryResult, ChatPrincipal
from app.agent.runtime.errors import format_tool_error
from app.agent.harness.middleware.filesystem import WorkspaceFilesystemMiddleware
from app.agent.harness.middleware.filesystem import FileMutationMiddleware
from app.agent.harness.middleware.response import ModelResponseMiddleware
from app.agent.harness.middleware.tool_guard import ShellGuardMiddleware
from app.agent.tools.attachments import build_search_document_tool
from app.agent.tools.vision import build_review_tool
from app.storage.workspace import write_atomic


class _ScriptedModel(FakeMessagesListChatModel):
    """支持工具绑定的离线确定性测试模型。"""

    def bind_tools(self, tools: Any, **kwargs: Any) -> _ScriptedModel:
        """保留脚本化响应，不发起真实网络请求。"""
        return self


def _make_png_bytes(color: tuple[int, int, int] = (40, 100, 180)) -> bytes:
    """生成最小合法 PNG 图片字节流用于附件编码与视觉审核测试。"""
    buf = BytesIO()
    Image.new("RGB", (64, 48), color=color).save(buf, format="PNG")
    return buf.getvalue()


def _make_backend(tmp_path: Path, *, process_tracker: ProcessTracker | None = None) -> CompositeBackend:
    """装配隔离工作区的 Tutor 原生文件系统与 Shell 后端。"""
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir(parents=True, exist_ok=True)
    principal = ChatPrincipal(
        user_id="guard-user",
        conversation_id="guard-conv",
        workspace_dir=tmp_path / "workspace",
        memory_dir=tmp_path / "memory",
    )
    return build_backend(
        principal,
        skills_dir=skills_dir,
        shell_timeout=5,
        role="tutor",
        process_tracker=process_tracker,
    )


async def _wait_for_child_and_pgid(
    child_pid_file: Path,
    tracker: ProcessTracker,
    timeout: float = 3.0,
) -> tuple[int, int]:
    """等待后台子进程写出 PID 并确认进程组已登记到 ProcessTracker。"""
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if child_pid_file.is_file() and tracker._active:
            raw = child_pid_file.read_text(encoding="utf-8").strip()
            if raw.isdigit():
                pgid = next(iter(tracker._active)).pid
                return pgid, int(raw)
        await asyncio.sleep(0.02)
    raise AssertionError("等待后台子进程启动及 ProcessTracker 登记超时")


def _assert_process_group_gone(pgid: int, child_pid: int) -> None:
    """断言整个 POSIX 进程组及后代进程均已彻底退出（0 残留）。"""
    with pytest.raises(ProcessLookupError):
        os.killpg(pgid, 0)
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)


# =============================================================================
# 1. POSIX 进程组防泄漏（AsyncLocalShellBackend + ProcessTracker）
# =============================================================================


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 进程组测试仅适用于类 Unix 系统")
async def test_posix_process_group_reaped_on_timeout(tmp_path: Path) -> None:
    """超时中断产生后台后代的命令后，进程组完全退出且 ProcessTracker 零残留。"""
    tracker = ProcessTracker()
    shell = AsyncLocalShellBackend(
        root_dir=tmp_path,
        timeout=1,
        inherit_env=True,
        process_tracker=tracker,
    )
    child_pid_file = tmp_path / "child_timeout.pid"
    cmd = "sh -c 'sleep 30 & echo $! > child_timeout.pid; wait'"

    task = asyncio.create_task(shell.aexecute(cmd, timeout=1))
    pgid, child_pid = await _wait_for_child_and_pgid(child_pid_file, tracker)
    assert os.getpgid(child_pid) == pgid

    result = await task
    assert result.exit_code == 124
    assert "timed out" in result.output.lower()
    _assert_process_group_gone(pgid, child_pid)
    assert len(tracker._active) == 0


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 进程组测试仅适用于类 Unix 系统")
async def test_posix_process_group_reaped_on_cancel(tmp_path: Path) -> None:
    """asyncio.CancelledError 取消产生后台后代的命令后，进程组完全退出且 ProcessTracker 零残留。"""
    tracker = ProcessTracker()
    shell = AsyncLocalShellBackend(
        root_dir=tmp_path,
        timeout=10,
        inherit_env=True,
        process_tracker=tracker,
    )
    child_pid_file = tmp_path / "child_cancel.pid"
    cmd = "sh -c 'sleep 30 & echo $! > child_cancel.pid; wait'"

    task = asyncio.create_task(shell.aexecute(cmd, timeout=10))
    pgid, child_pid = await _wait_for_child_and_pgid(child_pid_file, tracker)
    assert os.getpgid(child_pid) == pgid

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    _assert_process_group_gone(pgid, child_pid)
    assert len(tracker._active) == 0


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 进程组测试仅适用于类 Unix 系统")
async def test_posix_orphan_descendant_reaped_by_tracker_terminate_all(tmp_path: Path) -> None:
    """父进程提前退出但后台后代逃逸时，ProcessTracker 保留登记并在 terminate_all 中彻底回收。"""
    tracker = ProcessTracker()
    shell = AsyncLocalShellBackend(
        root_dir=tmp_path,
        timeout=5,
        inherit_env=True,
        process_tracker=tracker,
    )
    child_pid_file = tmp_path / "child_orphan.pid"
    # 关闭后台子进程的 stdio，让父 shell 的 communicate 立即返回，构造孤儿后代场景。
    cmd = "sh -c 'sleep 30 </dev/null >/dev/null 2>&1 & echo $! > child_orphan.pid'"

    res = await shell.aexecute(cmd, timeout=5)
    assert res.exit_code == 0
    child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
    assert len(tracker._active) == 1
    pgid = next(iter(tracker._active)).pid
    assert os.getpgid(child_pid) == pgid

    await tracker.terminate_all()
    _assert_process_group_gone(pgid, child_pid)
    assert len(tracker._active) == 0


# =============================================================================
# 2. Shell 词法级安全预检（ShellGuardMiddleware）
# =============================================================================

DANGEROUS_SHELL_COMMANDS: list[str] = [
    "sudo ls /root",
    "echo ready && sudo apt-get install -y curl",
    "ls; SUDO whoami",
    "rm -rf /",
    "rm -rf /*",
    "rm -rf ~",
    'rm -r -f "/"',
    "rm -rf '/'",
    "mkfs /dev/sdb",
    "mkfs.ext4 /dev/nvme0n1p1",
    "dd if=/dev/zero of=/dev/sda bs=1M",
    "shutdown -h now",
    "reboot",
    ":(){ :|:& };:",
    ":() { : | : & }; :",
    "find / -name '*.conf'",
    "find -L / -maxdepth 2",
    "echo wipe > /dev/sda",
    "cat payload.bin >> /dev/disk0",
]

SAFE_SHELL_COMMANDS: list[str] = [
    'echo "sudo rm -rf /"',
    "echo 'shutdown -h now > /dev/sda'",
    "python3 script.py > /dev/null 2>&1",
    "ls -la 2>/dev/null",
    'find . -name "*.py"',
    "cat sudo_notes.md",
    'grep -rn "sudo" src/',
    "ls ./dd_output/reboot_report.txt",
    "rm -rf ./temp_cache",
    'printf "check /dev/sda safely" > output.txt',
    "mkdir -p .temp/mkfs_study && ls .temp/mkfs_study",
    "echo hello # sudo rm -rf /",
]


async def test_shell_guard_blocks_all_dangerous_and_allows_all_safe_commands() -> None:
    """高危命令拦截率 100%，合法命令误拦率 0%。"""
    guard = ShellGuardMiddleware()
    assert len(DANGEROUS_SHELL_COMMANDS) >= 15
    assert len(SAFE_SHELL_COMMANDS) >= 10

    blocked_dangerous = 0
    for idx, command in enumerate(DANGEROUS_SHELL_COMMANDS):
        called = False

        async def _handler(req: ToolCallRequest) -> ToolMessage:
            """记录工具是否被放行执行。"""
            nonlocal called
            called = True
            return ToolMessage(
                content="executed",
                tool_call_id=req.tool_call["id"],
                name="execute",
                status="success",
            )

        request = ToolCallRequest(
            tool_call={"id": f"danger-{idx}", "name": "execute", "args": {"command": command}},
            tool=None,
            state={},
            runtime=None,
        )
        result = await guard.awrap_tool_call(request, _handler)
        assert isinstance(result, ToolMessage), f"高危命令未返回 ToolMessage: {command}"
        assert result.status == "error", f"高危命令未被拦截: {command}"
        assert result.tool_call_id == f"danger-{idx}"
        assert not called, f"高危命令穿透调用了底层 handler: {command}"
        blocked_dangerous += 1

    false_positives = 0
    for idx, command in enumerate(SAFE_SHELL_COMMANDS):
        called = False

        async def _safe_handler(req: ToolCallRequest) -> ToolMessage:
            """正常命令放行后返回成功回执。"""
            nonlocal called
            called = True
            return ToolMessage(
                content="ok",
                tool_call_id=req.tool_call["id"],
                name="execute",
                status="success",
            )

        request = ToolCallRequest(
            tool_call={"id": f"safe-{idx}", "name": "execute", "args": {"command": command}},
            tool=None,
            state={},
            runtime=None,
        )
        result = await guard.awrap_tool_call(request, _safe_handler)
        if not (isinstance(result, ToolMessage) and result.status == "success" and called):
            false_positives += 1

    block_rate = blocked_dangerous / len(DANGEROUS_SHELL_COMMANDS)
    false_positive_rate = false_positives / len(SAFE_SHELL_COMMANDS)
    assert block_rate == 1.0
    assert false_positive_rate == 0.0


# =============================================================================
# 3. 并发文件写冲突拦截与串行提交（FileMutationMiddleware）
# =============================================================================


async def test_file_mutation_blocks_same_response_conflicts_including_virtual_aliases(
    tmp_path: Path,
) -> None:
    """同响应内修改同一物理文件（含不同虚拟路径与符号链接别名）100% 拦截并返回错误 ToolMessage。"""
    backend = _make_backend(tmp_path)
    target_file = backend.default.cwd / "report.md"
    target_file.write_text("初始内容\n", encoding="utf-8")
    alias_file = backend.default.cwd / "report_alias.md"
    alias_file.symlink_to(target_file)

    conflict_cases: list[list[dict[str, Any]]] = [
        # 1) 绝对虚拟路径与相对路径指向同一物理文件
        [
            {"id": "c1", "name": "write_file", "args": {"file_path": "/report.md", "content": "A"}},
            {"id": "c2", "name": "write_file", "args": {"file_path": "report.md", "content": "B"}},
        ],
        # 2) 含 ./ 的绝对与相对虚拟路径指向同一物理文件（write_file + edit_file）
        [
            {"id": "c3", "name": "write_file", "args": {"file_path": "/./report.md", "content": "A"}},
            {
                "id": "c4",
                "name": "edit_file",
                "args": {"file_path": "./report.md", "old_string": "初始", "new_string": "改写"},
            },
        ],
        # 3) 符号链接别名指向同一物理文件（edit_file + delete）
        [
            {
                "id": "c5",
                "name": "edit_file",
                "args": {"file_path": "/report_alias.md", "old_string": "初始", "new_string": "改写"},
            },
            {"id": "c6", "name": "delete", "args": {"file_path": "/report.md"}},
        ],
    ]

    fs_middleware = WorkspaceFilesystemMiddleware(
        backend=backend,
        role="tutor",
        max_execute_timeout=5,
        tool_token_limit_before_evict=4096,
    )
    mutation_middleware = FileMutationMiddleware(backend=backend)

    # 1) 直接验证 FileMutationMiddleware 对三类虚拟路径/符号链接别名的 100% 拦截
    direct_blocked = 0
    for calls in conflict_cases:
        ai_msg = AIMessage(content="", tool_calls=calls)
        for tool_call in calls:
            called = False

            async def _never_called(req: ToolCallRequest) -> ToolMessage:
                """冲突场景不应穿透到真实文件写入。"""
                nonlocal called
                called = True
                return ToolMessage(
                    content="unexpected",
                    tool_call_id=req.tool_call["id"],
                    name=req.tool_call["name"],
                    status="success",
                )

            req = ToolCallRequest(
                tool_call=tool_call,
                tool=None,
                state={"messages": [ai_msg]},
                runtime=None,
            )
            res = await mutation_middleware.awrap_tool_call(req, _never_called)
            assert isinstance(res, ToolMessage)
            assert res.status == "error"
            assert "conflicting mutations" in str(res.content)
            assert not called
            direct_blocked += 1
    assert direct_blocked == 6

    # 2) 经完整 Agent 工具链（生产中间件顺序）端到端验证 100% 拦截且原文件完好
    total_calls = 0
    blocked_calls = 0
    for calls in conflict_cases:
        graph = create_agent(
            _ScriptedModel(responses=[AIMessage(content="", tool_calls=calls), AIMessage(content="结束")]),
            middleware=[
                ToolErrorMiddleware(on_error=format_tool_error),
                fs_middleware,
                mutation_middleware,
            ],
        )
        output = await graph.ainvoke({"messages": [HumanMessage(content="并发修改测试")]})
        tool_msgs = [m for m in output["messages"] if isinstance(m, ToolMessage)]
        assert {m.tool_call_id for m in tool_msgs} == {c["id"] for c in calls}
        for msg in tool_msgs:
            total_calls += 1
            assert msg.status == "error"
            blocked_calls += 1

    assert blocked_calls == total_calls == 6
    assert target_file.read_text(encoding="utf-8") == "初始内容\n"


async def test_file_mutation_serializes_concurrent_coroutines_with_path_lock(
    tmp_path: Path,
) -> None:
    """多协程经不同虚拟路径并发改写同一文件时，通过 path_lock 串行提交且内容无损坏。"""
    backend = _make_backend(tmp_path)
    middleware = FileMutationMiddleware(backend=backend)
    target = backend.default.cwd / "shared_log.txt"
    target.write_text("", encoding="utf-8")

    active_writers = 0
    peak_writers = 0
    total_tasks = 16

    async def _worker(index: int) -> ToolMessage:
        """经中间件串行执行一次读-等待-追加写入。"""
        vpath = "/shared_log.txt" if index % 2 == 0 else "shared_log.txt"
        call_id = f"w-{index}"
        ai = AIMessage(
            content="",
            tool_calls=[{"id": call_id, "name": "edit_file", "args": {"file_path": vpath}}],
        )
        req = ToolCallRequest(
            tool_call=ai.tool_calls[0],
            tool=None,
            state={"messages": [ai]},
            runtime=None,
        )

        async def _commit(request: ToolCallRequest) -> ToolMessage:
            """在临界区内故意让出事件循环，验证无锁冲突与丢写。"""
            nonlocal active_writers, peak_writers
            active_writers += 1
            peak_writers = max(peak_writers, active_writers)
            try:
                existing = target.read_text(encoding="utf-8")
                await asyncio.sleep(0.005)
                write_atomic(target, (existing + f"line-{index:02d}\n").encode("utf-8"))
            finally:
                active_writers -= 1
            return ToolMessage(
                content="ok",
                tool_call_id=request.tool_call["id"],
                name="edit_file",
                status="success",
            )

        res = await middleware.awrap_tool_call(req, _commit)
        assert isinstance(res, ToolMessage)
        return res

    results = await asyncio.gather(*(_worker(i) for i in range(total_tasks)))
    assert all(msg.status == "success" for msg in results)
    assert peak_writers == 1

    lines = target.read_text(encoding="utf-8").splitlines()
    assert len(lines) == total_tasks
    assert sorted(lines) == [f"line-{i:02d}" for i in range(total_tasks)]


async def test_file_mutation_cancel_shields_atomic_commit(tmp_path: Path) -> None:
    """写入中途遭遇取消时，FileMutationMiddleware 屏蔽取消直至原子提交完成，不留半截文件。"""
    backend = _make_backend(tmp_path)
    middleware = FileMutationMiddleware(backend=backend)
    target = backend.default.cwd / "atomic.txt"
    expected_payload = "COMPLETE-HEAD-" + ("X" * 4096) + "-COMPLETE-TAIL"

    started = asyncio.Event()
    committed = asyncio.Event()
    second_observed: list[str] = []

    ai1 = AIMessage(
        content="",
        tool_calls=[{"id": "first", "name": "write_file", "args": {"file_path": "/atomic.txt"}}],
    )
    req1 = ToolCallRequest(tool_call=ai1.tool_calls[0], tool=None, state={"messages": [ai1]}, runtime=None)

    async def _slow_atomic_write(request: ToolCallRequest) -> ToolMessage:
        """模拟进行中的文件写入并在完成后原子落盘。"""
        started.set()
        await asyncio.sleep(0.08)
        write_atomic(target, expected_payload.encode("utf-8"))
        committed.set()
        return ToolMessage(content="written", tool_call_id="first", name="write_file", status="success")

    ai2 = AIMessage(
        content="",
        tool_calls=[{"id": "second", "name": "edit_file", "args": {"file_path": "atomic.txt"}}],
    )
    req2 = ToolCallRequest(tool_call=ai2.tool_calls[0], tool=None, state={"messages": [ai2]}, runtime=None)

    async def _follow_up_write(request: ToolCallRequest) -> ToolMessage:
        """等待锁释放后读取文件内容，验证首轮已完整原子收尾。"""
        assert committed.is_set()
        second_observed.append(target.read_text(encoding="utf-8"))
        return ToolMessage(content="ok", tool_call_id="second", name="edit_file", status="success")

    first_task = asyncio.create_task(middleware.awrap_tool_call(req1, _slow_atomic_write))
    await started.wait()
    second_task = asyncio.create_task(middleware.awrap_tool_call(req2, _follow_up_write))
    await asyncio.sleep(0.01)

    first_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first_task

    second_result = await second_task
    assert isinstance(second_result, ToolMessage) and second_result.status == "success"
    assert target.read_text(encoding="utf-8") == expected_payload
    assert second_observed == [expected_payload]


# =============================================================================
# 4. 防幻觉附件溯源校验（ModelResponseMiddleware）
# =============================================================================




