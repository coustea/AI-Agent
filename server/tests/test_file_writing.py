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

from tests.token_support import stream_tutor, get_default_model_runtime
from app.agent.roles.tutor import TutorAgent
from deepagents.middleware.filesystem import FilesystemMiddleware
from app.agent.sandbox import check_shell_command, build_backend
from langchain.agents.middleware import ToolErrorMiddleware
from app.agent.execution.errors import format_tool_error
from app.agent.execution.contracts import ChatPrincipal, RunResult
from app.core.config import settings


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


def filesystem(backend: CompositeBackend, role: str = "tutor") -> FilesystemMiddleware:
    """按角色创建生产契约的原生文件中间件，权限由后端负责执行。"""
    if role == "explorer":
        # 研究角色与生产装配一致：只暴露只读文件工具。
        tools = ["ls", "read_file", "glob", "grep"]
        return FilesystemMiddleware(
            backend=backend,
            tools=tools,
            tool_token_limit_before_evict=4096,
            offload_binary_content=True,
        )
    return FilesystemMiddleware(
        backend=backend,
        tools=["ls", "read_file", "write_file", "edit_file", "delete", "glob", "grep", "execute"],
        max_execute_timeout=2,
        tool_token_limit_before_evict=4096,
        offload_binary_content=True,
    )


async def run_tools(
    backend: CompositeBackend, calls: list[AIMessage], *, role: str = "tutor",
) -> list[ToolMessage]:
    """经由原生 Schema、权限与文件工具执行测试决策。"""
    graph = create_agent(FileModel(responses=[*calls, AIMessage(content="完成")]), middleware=[
        ToolErrorMiddleware(on_error=format_tool_error), filesystem(backend, role),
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
    """不同文件并发创建；同一文件的并行写入由后端物理路径锁串行执行。"""
    calls = [
        {"id": "a", "name": "write_file", "args": {"file_path": "/a.txt", "content": "A"}},
        {"id": "b", "name": "write_file", "args": {"file_path": "a.txt" if same_file else "/b.txt", "content": "B"}},
    ]
    messages = await run_tools(backend, [AIMessage(content="", tool_calls=calls)])
    assert {m.tool_call_id for m in messages} == {"a", "b"}
    if same_file:
        assert sorted(m.status for m in messages) == ["error", "success"]
    else:
        assert all(m.status != "error" for m in messages)
    assert (backend.default.cwd / "a.txt").exists()
    if not same_file:
        assert (backend.default.cwd / "b.txt").read_text() == "B"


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
    results = await asyncio.gather(*[
        run_tools(backend if i % 2 else other, [call("edit_file", {
            "file_path": "/shared.txt" if i % 2 else "shared.txt", "old_string": token,
            "new_string": token.replace("old", "new"),
        }, str(i))])
        for i, token in enumerate(tokens)
    ])
    assert all(items[0].status == "success" for items in results)
    assert (backend.default.cwd / "shared.txt").read_text() == "\n".join(t.replace("old", "new") for t in tokens)


async def test_memory_mount_is_readonly(backend: CompositeBackend) -> None:
    """Tutor 只能读取系统生成的画像文件，写入、编辑和删除都被拒绝。"""
    memory_dir = backend.routes["/memory/"].cwd
    memory_dir.mkdir(parents=True, exist_ok=True)
    memory_file = memory_dir / "AGENTS.md"
    memory_file.write_text("# 学习者画像", encoding="utf-8")
    read = await run_tools(backend, [call("read_file", {"file_path": "/memory/AGENTS.md"})])
    assert read[0].status == "success" and "学习者画像" in str(read[0].content)
    write = await run_tools(backend, [call("write_file", {"file_path": "/memory/AGENTS.md", "content": "篡改"})])
    edit = await run_tools(backend, [call("edit_file", {"file_path": "/memory/AGENTS.md", "old_string": "画像", "new_string": "篡改"})])
    delete = await run_tools(backend, [call("delete", {"file_path": "/memory/AGENTS.md"})])
    assert all(item[0].status == "error" for item in (write, edit, delete))
    assert memory_file.read_text(encoding="utf-8") == "# 学习者画像"
    assert not (backend.default.cwd / "memory").exists()


@pytest.mark.parametrize("delegate", [False, True])
async def test_production_agents_write_and_edit(backend: CompositeBackend, delegate: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    """Tutor 和 Worker 均经真实装配使用原生写入及修改工具。"""
    responses = [call("write_file", {"file_path": "/output/a.txt", "content": "初稿"}),
                 call("edit_file", {"file_path": "/output/a.txt", "old_string": "初稿", "new_string": "完成"}, "edit"),
                 AIMessage(content="完成")]
    if delegate:
        responses = [call("task", {"subagent_type": "worker", "description": "编写局部文件"}, "task"), *responses, AIMessage(content="验收完成")]
    cfg = replace(settings, skills_dir=backend.routes["/skills/"].cwd)
    monkeypatch.setattr("app.agent.roles.tutor.create_model", lambda *_args, **_kwargs: FileModel(responses=responses))
    agent = TutorAgent(cfg=cfg)
    principal = ChatPrincipal("u", "c", backend.default.cwd, backend.routes["/memory/"].cwd)
    result: RunResult | None = None
    async for item in stream_tutor(agent, [HumanMessage(content="编写文件")], principal=principal, runtime=get_default_model_runtime(), reasoning="off"):
        if isinstance(item, RunResult):
            result = item
    assert (backend.default.cwd / "output/a.txt").read_text() == "完成"
    assert result is not None and result.status == "completed"


def test_exported_schemas_are_native(backend: CompositeBackend) -> None:
    """只导出当前框架实际支持的工具和参数。"""
    schemas = {t.name: convert_to_openai_tool(t)["function"]["parameters"] for t in filesystem(backend).tools}
    assert set(schemas) == {"ls", "read_file", "write_file", "edit_file", "delete", "glob", "grep", "execute"}
    assert set(schemas["write_file"]["properties"]) == {"file_path", "content"}


@pytest.mark.parametrize("command,denied", [
    ("echo ok > /dev/null", False), ("echo bad > /dev/sda", True),
    ("rm -rf ./build", False), ("sudo ls", True),
])
def test_device_precheck_respects_shell_words(tmp_path: Path, command: str, denied: bool) -> None:
    """极简命令预检拦截块设备与宿主机高危命令，工作区内删除放行。"""
    assert (check_shell_command(command, workspace_dir=tmp_path) is not None) == denied


async def test_explicit_bash_pipefail_keeps_failed_install_status(backend: CompositeBackend) -> None:
    """需要 Bash 管道语义时显式请求，原生执行器不额外设置 pipefail。"""
    result = await backend.aexecute("/bin/bash -o pipefail -c '(printf failed; exit 7) | tail -1'")
    assert result.exit_code == 7 and "failed" in result.output


async def test_cancelled_edit_waits_for_file_commit_before_unlock(
    backend: CompositeBackend, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """取消仍等待文件线程结束，之后才释放共享路径锁。"""
    import deepagents.backends.filesystem as native
    from app.storage.workspace import path_lock
    started, release = threading.Event(), threading.Event()
    original = native.perform_string_replacement

    def delayed(*args: Any, **kwargs: Any) -> Any:
        """在真实原生文件提交前等待测试屏障。"""
        started.set()
        release.wait(3)
        return original(*args, **kwargs)

    monkeypatch.setattr(native, "perform_string_replacement", delayed)
    await backend.awrite("file.txt", "原件")
    target_lock = path_lock(backend.default.cwd / "file.txt")
    task = asyncio.create_task(run_tools(backend, [call("edit_file", {
        "file_path": "/file.txt", "old_string": "原件", "new_string": "完成",
    })]))
    try:
        assert await asyncio.to_thread(started.wait, 2)
        task.cancel()
        await asyncio.sleep(0.02)
        assert not task.done() and target_lock.locked()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (backend.default.cwd / "file.txt").read_text() == "完成"
    assert not target_lock.locked()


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


