"""原生文件契约、真实 Agent 工具链与同文件并发保护回归。"""

from __future__ import annotations

from unittest.mock import patch

import asyncio
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from deepagents.backends import CompositeBackend
from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.utils.function_calling import convert_to_openai_tool

from app.agent.tutor import TutorAgent
from app.agent.messages import dump_messages, load_messages
from app.agent.middleware.filesystem import WorkspaceFilesystemMiddleware
from app.agent.middleware.tool_guard import FileMutationMiddleware, check_command
from langchain.agents.middleware import ToolErrorMiddleware
from app.agent.middleware.tool_result import format_tool_error
from app.agent.contracts import RunResult
from app.agent.contracts import ChatPrincipal
from app.agent.backend import build_backend
from app.config import settings


class FileModel(FakeMessagesListChatModel):
    """以确定性响应驱动生产工具，实际文件操作不做 Mock。"""

    def bind_tools(self, tools: Any, **kwargs: Any) -> FileModel:
        """接受框架注入的工具定义。"""
        return self


@pytest.fixture()
def backend(tmp_path: Path) -> CompositeBackend:
    """为每个测试装配隔离会话的原生 Tutor 后端。"""
    return build_backend(ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory"),
                         skills_dir=tmp_path / "skills", shell_timeout=2, role="tutor")


def filesystem(backend: CompositeBackend, role: str = "tutor") -> WorkspaceFilesystemMiddleware:
    """按生产契约创建实际文件中间件。"""
    return WorkspaceFilesystemMiddleware(backend=backend, role=role, max_execute_timeout=2,
                                         tool_token_limit_before_evict=4096)


async def run_tools(
    backend: CompositeBackend, calls: list[AIMessage], *, role: str = "tutor",
    locks: dict[Path, asyncio.Lock] | None = None,
) -> list[ToolMessage]:
    """经由原生 Schema、权限、冲突保护和文件工具执行测试决策。"""
    graph = create_agent(FileModel(responses=[*calls, AIMessage(content="完成")]), middleware=[
        ToolErrorMiddleware(on_error=format_tool_error), filesystem(backend, role),
        FileMutationMiddleware(backend=backend, file_locks={} if locks is None else locks),
    ])
    output = await graph.ainvoke({"messages": [HumanMessage(content="操作文件")]})
    return [m for m in output["messages"] if isinstance(m, ToolMessage)]


def call(name: str, args: dict[str, Any], call_id: str = "file") -> AIMessage:
    """构造包含原生工具参数的模型响应。"""
    return AIMessage(content="", tool_calls=[{"id": call_id, "name": name, "args": args}])


@pytest.mark.parametrize("path", ["script.py", "/script.py", "output/report.html", "/output/report.html"])
async def test_relative_workspace_paths_resolve_to_session_directory(backend: CompositeBackend, path: str) -> None:
    """虚拟绝对路径与相对路径均落在当前会话中。"""
    await run_tools(backend, [call("write_file", {"file_path": path, "content": "print(1)\n"})])
    assert (backend.default.cwd / path.lstrip("/")).read_text() == "print(1)\n"


@pytest.mark.parametrize("content", ["", "中🙂é\r\n    缩进\r结尾\n", "中" * 2009])
async def test_complete_fragments_preserve_bytes(backend: CompositeBackend, content: str) -> None:
    """原生完整写入保留 Unicode、换行与空正文。"""
    result = await run_tools(backend, [call("write_file", {"file_path": "/file.txt", "content": content})])
    assert result[0].status == "success"
    assert (backend.default.cwd / "file.txt").read_bytes() == content.encode()


@pytest.mark.parametrize("args", [{"file_path": "/a.txt"}, {"content": "x"},
                                   {"file_path": "/a.txt", "content": None},
                                   {"file_path": 42, "content": "x"}])
async def test_invalid_arguments_do_not_write(backend: CompositeBackend, args: dict[str, Any]) -> None:
    """缺失和类型错误交给原生 Schema，返回配对错误且不创建文件。"""
    result = await run_tools(backend, [call("write_file", args)])
    assert result[0].tool_call_id == "file" and result[0].status == "error"
    assert not (backend.default.cwd / "a.txt").exists()


async def test_existing_file_can_be_overwritten_and_edited(backend: CompositeBackend) -> None:
    """原生写入支持覆盖，后续局部替换以真实内容为准。"""
    result = await run_tools(backend, [
        call("write_file", {"file_path": "/a.txt", "content": "原件"}, "first"),
        call("write_file", {"file_path": "/a.txt", "content": "新内容"}, "replace"),
        call("edit_file", {"file_path": "/a.txt", "old_string": "内容", "new_string": "正文"}, "edit"),
    ])
    assert all(m.status == "success" for m in result)
    assert (backend.default.cwd / "a.txt").read_text() == "新正文"


@pytest.mark.parametrize("same_file", [False, True])
async def test_independent_files_can_be_created_together(backend: CompositeBackend, same_file: bool) -> None:
    """同一响应的路径别名冲突全部拒绝，不同文件并发创建。"""
    calls = [
        {"id": "a", "name": "write_file", "args": {"file_path": "/a.txt", "content": "A"}},
        {"id": "b", "name": "write_file", "args": {"file_path": "a.txt" if same_file else "/b.txt", "content": "B"}},
    ]
    messages = await run_tools(backend, [AIMessage(content="", tool_calls=calls)])
    assert {m.tool_call_id for m in messages} == {"a", "b"}
    assert all((m.status == "error") == same_file for m in messages)
    assert (backend.default.cwd / "a.txt").exists() != same_file


async def test_write_delete_alias_conflict(backend: CompositeBackend) -> None:
    """写入与删除的规范化路径相同也属于同响应冲突。"""
    await backend.awrite("a.txt", "保留")
    calls = [
        {"id": "w", "name": "write_file", "args": {"file_path": "/./a.txt", "content": "改写"}},
        {"id": "d", "name": "delete", "args": {"file_path": "a.txt"}},
    ]
    result = await run_tools(backend, [AIMessage(content="", tool_calls=calls)])
    assert all(m.status == "error" for m in result)
    assert (backend.default.cwd / "a.txt").read_text() == "保留"


async def test_concurrent_edits_share_file_lock_across_backends(
    backend: CompositeBackend, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """两个 Worker 共享同文件锁，原生读改写不会互相丢失修改。"""
    import deepagents.backends.filesystem as native
    original = native.perform_string_replacement

    def delayed(*args: Any, **kwargs: Any) -> Any:
        """放大原生读改写之间的并发窗口。"""
        time.sleep(0.005)
        return original(*args, **kwargs)

    monkeypatch.setattr(native, "perform_string_replacement", delayed)
    principal = ChatPrincipal("u", "c", backend.default.cwd, backend.routes["/memory/"].cwd)
    other = build_backend(principal, skills_dir=backend.routes["/skills/"].cwd, shell_timeout=2, role="worker")
    tokens = [f"old-{i:02d}" for i in range(12)]
    await backend.awrite("shared.txt", "\n".join(tokens))
    locks: dict[Path, asyncio.Lock] = {}
    results = await asyncio.gather(*[
        run_tools(backend if i % 2 else other, [call("edit_file", {
            "file_path": "/shared.txt" if i % 2 else "shared.txt", "old_string": token,
            "new_string": token.replace("old", "new"),
        }, str(i))], locks=locks)
        for i, token in enumerate(tokens)
    ])
    assert all(items[0].status == "success" for items in results)
    assert (backend.default.cwd / "shared.txt").read_text() == "\n".join(t.replace("old", "new") for t in tokens)


async def test_memory_mount_supports_native_edit(backend: CompositeBackend) -> None:
    """Tutor 通过虚拟挂载更新长期记忆，物理目录没有复制件。"""
    await run_tools(backend, [call("write_file", {"file_path": "/memory/AGENTS.md", "content": "目标"}),
                              call("edit_file", {"file_path": "/memory/AGENTS.md", "old_string": "目标", "new_string": "新目标"}, "edit")])
    assert (backend.routes["/memory/"].cwd / "AGENTS.md").read_text() == "新目标"
    assert not (backend.default.cwd / "memory").exists()


async def test_roundtrip_keeps_native_tool_contents_and_artifacts(backend: CompositeBackend) -> None:
    """原生轨迹序列化保留执行 artifact 和工具调用配对。"""
    decision = call("execute", {"command": "printf ok"})
    results = await run_tools(backend, [decision])
    restored = load_messages(dump_messages([decision, *results]))
    assert restored[1].artifact["exit_code"] == 0
    assert restored[0].tool_calls == decision.tool_calls


@pytest.mark.parametrize("delegate", [False, True])
async def test_production_agents_write_and_edit(backend: CompositeBackend, delegate: bool) -> None:
    """Tutor 和 Worker 均经真实装配使用原生写入及修改工具。"""
    responses = [call("write_file", {"file_path": "/output/a.txt", "content": "初稿"}),
                 call("edit_file", {"file_path": "/output/a.txt", "old_string": "初稿", "new_string": "完成"}, "edit"),
                 AIMessage(content="完成")]
    if delegate:
        responses = [call("task", {"subagent_type": "worker", "description": "编写局部文件"}, "task"), *responses, AIMessage(content="验收完成")]
    cfg = replace(settings, skills_dir=backend.routes["/skills/"].cwd)
    with patch("app.agent.tutor.build_chat_model", return_value=FileModel(responses=responses)):
        agent = TutorAgent(cfg=cfg)
    principal = ChatPrincipal("u", "c", backend.default.cwd, backend.routes["/memory/"].cwd)
    result = RunResult()
    async for _ in agent.stream_run([HumanMessage(content="编写文件")], result, principal=principal):
        pass
    assert (backend.default.cwd / "output/a.txt").read_text() == "完成"
    assert result.tool_calls.count("write_file") == result.tool_calls.count("edit_file") == 1


def test_exported_schemas_are_native(backend: CompositeBackend) -> None:
    """只导出当前框架实际支持的工具和参数。"""
    schemas = {t.name: convert_to_openai_tool(t)["function"]["parameters"] for t in filesystem(backend).tools}
    assert set(schemas) == {"ls", "read_file", "write_file", "edit_file", "delete", "glob", "grep", "execute"}
    assert set(schemas["write_file"]["properties"]) == {"file_path", "content"}


@pytest.mark.parametrize("command,denied", [
    ("echo ok > /dev/null", False), ("echo ok > /dev/null; echo bad > /dev/sda", True),
    ("echo '/dev/sda > x'", False), ("echo ok > /dev/nullish", True),
    ("rm -rf ./build", False), ("sudo ls", True),
])
def test_device_precheck_respects_shell_words(command: str, denied: bool) -> None:
    """轻量命令预检不会误判引号内的普通文本。"""
    assert (check_command(command) is not None) == denied


async def test_explicit_bash_pipefail_keeps_failed_install_status(backend: CompositeBackend) -> None:
    """需要 Bash 管道语义时显式请求，原生执行器不额外设置 pipefail。"""
    result = await backend.aexecute("/bin/bash -o pipefail -c '(printf failed; exit 7) | tail -1'")
    assert result.exit_code == 7 and "failed" in result.output


async def test_cancelled_edit_waits_for_file_commit_before_unlock(
    backend: CompositeBackend, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """取消仍等待文件线程结束，之后才释放本轮文件锁。"""
    import deepagents.backends.filesystem as native
    started, release = threading.Event(), threading.Event()
    original = native.perform_string_replacement

    def delayed(*args: Any, **kwargs: Any) -> Any:
        """在真实原生文件提交前等待测试屏障。"""
        started.set()
        release.wait(3)
        return original(*args, **kwargs)

    monkeypatch.setattr(native, "perform_string_replacement", delayed)
    await backend.awrite("file.txt", "原件")
    locks: dict[Path, asyncio.Lock] = {}
    task = asyncio.create_task(run_tools(backend, [call("edit_file", {
        "file_path": "/file.txt", "old_string": "原件", "new_string": "完成",
    })], locks=locks))
    try:
        assert await asyncio.to_thread(started.wait, 2)
        task.cancel()
        await asyncio.sleep(0.02)
        assert not task.done() and locks[backend.default.cwd / "file.txt"].locked()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (backend.default.cwd / "file.txt").read_text() == "完成"
    assert not locks[backend.default.cwd / "file.txt"].locked()


def test_main_uses_app_instance_without_file_watching(monkeypatch: pytest.MonkeyPatch) -> None:
    """命令行入口保留单进程、无重载的原有启动方式。"""
    import uvicorn
    from app.main import app, main
    captured: dict[str, Any] = {}

    def fake_run(application: Any, **kwargs: Any) -> None:
        """记录实际入口参数。"""
        captured.update(app=application, **kwargs)

    monkeypatch.setattr(uvicorn, "run", fake_run)
    main()
    assert captured["app"] is app and captured["workers"] == 1 and captured["reload"] is False


async def test_native_binary_archive_rehydrates_model_input(backend: CompositeBackend) -> None:
    """读图结果保存原件路径，供应商请求临时编码且不重复生成 blob。"""
    import base64
    import json
    from PIL import Image
    from langchain.agents.middleware import AgentMiddleware
    from langchain.agents.middleware.types import ModelRequest, ModelResponse
    from app.agent.messages import encode_model_messages
    from app.config import settings
    captured: list[ModelRequest] = []

    class CaptureInput(AgentMiddleware):
        """仅记录经过原生重建后的模型请求。"""

        async def awrap_model_call(self, request: ModelRequest, handler: Any) -> ModelResponse:
            """捕获生产请求边界实际展开后的图片块。"""
            prepared = request.override(messages=await encode_model_messages(
                request.messages, workspace_root=backend.default.cwd,
                cfg=settings,
            ))
            captured.append(prepared)
            return await handler(prepared)

    Image.new("RGB", (16, 16), "red").save(backend.default.cwd / "attachments/image.png")
    graph = create_agent(FileModel(responses=[call("read_file", {"file_path": "/attachments/image.png"}),
                                             AIMessage(content="已读取")]),
                         middleware=[filesystem(backend), CaptureInput()])
    result = await graph.ainvoke({"messages": [HumanMessage(content="读取图片")]})
    snapshot = json.dumps(dump_messages(result["messages"]))
    encoded = base64.b64encode((backend.default.cwd / "attachments/image.png").read_bytes()).decode()
    assert encoded not in snapshot
    assert not (backend.default.cwd / "blobs").exists()
    assert "attachments/image.png" in snapshot
    assert encoded in str(captured[-1].messages)
