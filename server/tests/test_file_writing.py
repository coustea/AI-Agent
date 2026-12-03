"""新文件契约、真实工具链路与运行环境的故障回归。"""

from __future__ import annotations

import asyncio
import ast
import json
import os
import sys
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from langchain.agents import create_agent
from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatResult
from langchain_core.utils.function_calling import convert_to_openai_tool

from app.chat.agent import AgentRunContext
from app.chat.agent.tutor import build_tutor_agent
from app.chat.messages import dump_messages, load_messages
from app.chat.middleware.filesystem import (
    AppendFileSchema,
    WorkspaceFilesystemMiddleware,
    WriteFileSchema,
)
from app.chat.middleware.tool_guard import check_command, guard_tool_call
from app.chat.middleware.tool_result import build_tool_error_middleware
from app.chat.middleware.trace import model_result
from app.chat.schemas import RunResult
from app.chat.workspace import ChatPrincipal, WorkspaceBackend, build_backend, clean_shell_env
from app.config import settings


class FileModel(FakeMessagesListChatModel):
    """以确定性响应驱动生产图，磁盘操作仍使用真实后端。"""

    def bind_tools(self, tools: Any, **kwargs: Any) -> FileModel:
        """接受框架注入的工具，无真实模型请求。"""
        return self


@pytest_asyncio.fixture
async def backend(tmp_path: Path) -> AsyncIterator[WorkspaceBackend]:
    """为各测试创建独立会话、记忆和技能目录，并回收线程及进程。"""
    skills = tmp_path / "skills"
    skills.mkdir()
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    value = build_backend(principal, skills_dir=skills, shell_timeout=10)
    try:
        yield value
    finally:
        await value.close()


def write_call(path: Path, content: Any, *, offset: Any = None, call_id: str = "w") -> AIMessage:
    """构造新的创建或追加参数。"""
    args = {"file_path": str(path), "content": content}
    if offset is not None:
        args["offset"] = offset
    return AIMessage(content="", tool_calls=[{
        "id": call_id, "name": "write_file" if offset is None else "append_file", "args": args,
    }])


async def run_tools(backend: WorkspaceBackend, calls: list[AIMessage]) -> list[ToolMessage]:
    """经过真实参数校验、冲突保护和文件工具执行测试决策。"""
    graph = create_agent(FileModel(responses=[*calls, AIMessage(content="完成")]), middleware=[
        build_tool_error_middleware(), WorkspaceFilesystemMiddleware(backend=backend), guard_tool_call,
    ])
    output = await graph.ainvoke({"messages": [HumanMessage(content="编写文件")]})
    return [m for m in output["messages"] if isinstance(m, ToolMessage)]


async def test_relative_workspace_paths_resolve_to_session_directory(
    backend: WorkspaceBackend,
) -> None:
    """工作区相对路径无需模型拼接用户与会话标识即可正确落盘。"""
    created = await backend.awrite("script.py", "print(1)\n")
    published = await backend.awrite("output/report.html", "<h1>ok</h1>")
    assert created.error is None and published.error is None
    assert (backend.default.cwd / "script.py").read_text() == "print(1)\n"
    assert (backend.default.cwd / "output/report.html").read_text() == "<h1>ok</h1>"


@pytest.mark.parametrize("content", ["", "中🙂é\r\n    缩进\r结尾\n", "中" * 2009], ids=["empty", "unicode", "large"])
async def test_complete_fragments_and_byte_receipts(backend: WorkspaceBackend, content: str) -> None:
    """完整片段不受旧字符上限限制，回执中的字节位置可直接用于续写。"""
    path = backend.default.cwd / "output/file.txt"
    size = len(content.encode())
    result = await run_tools(backend, [
        write_call(path, content, call_id="create"),
        write_call(path, "\nTAIL", offset=size, call_id="append"),
    ])
    assert all(m.status == "success" for m in result)
    assert path.read_bytes() == (content + "\nTAIL").encode()
    assert result[0].artifact == {"path": str(path), "written_bytes": size, "size_bytes": size}
    assert result[1].artifact["size_bytes"] == size + 5


@pytest.mark.parametrize("tool,changes", [
    ("write_file", {"mode": "overwrite"}), ("write_file", {"content": 42}),
    ("append_file", {"offset": -1}), ("append_file", {"offset": True}),
    ("append_file", {"offset": 1.5}), ("append_file", {"offset": "4"}),
])
async def test_invalid_arguments_do_not_write(
    backend: WorkspaceBackend, tool: str, changes: dict[str, Any],
) -> None:
    """旧模式、错误正文和非法字节位置均不改变文件。"""
    path = backend.default.cwd / "file.txt"
    path.write_text("KEEP")
    call = {"id": "bad", "name": tool, "args": {"file_path": str(path), "content": "new", **changes}}
    result = await run_tools(backend, [AIMessage(content="", tool_calls=[call])])
    assert result[0].status == "error" and "No file was written" in result[0].content
    assert path.read_text() == "KEEP"


@pytest.mark.parametrize("tool,missing", [
    ("write_file", "content"), ("write_file", "file_path"),
    ("append_file", "content"), ("append_file", "file_path"), ("append_file", "offset"),
])
async def test_required_fields_cannot_be_inferred(backend: WorkspaceBackend, tool: str, missing: str) -> None:
    """缺字段不能被补空或自动解释为另一类写入操作。"""
    path = backend.default.cwd / "file.txt"
    path.write_text("KEEP")
    response = write_call(path, "new", offset=4 if tool == "append_file" else None)
    del response.tool_calls[0]["args"][missing]
    result = await run_tools(backend, [response])
    assert result[0].status == "error" and missing in result[0].content
    assert path.read_text() == "KEEP"


async def test_existing_file_and_replayed_append_preserve_progress(
    backend: WorkspaceBackend, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """创建不覆盖，已提交追加即使丢失回执也不能原位置重放。"""
    path = backend.default.cwd / "file.txt"
    path.write_text("KEEP")
    original = backend.aappend
    attempts = 0

    async def uncertain(file_path: str, content: str, offset: int) -> Any:
        """首次追加提交后模拟回执丢失。"""
        nonlocal attempts
        attempts += 1
        result = await original(file_path, content, offset)
        if attempts == 1:
            raise OSError("acknowledgement lost")
        return result

    monkeypatch.setattr(backend, "aappend", uncertain)
    results = await run_tools(backend, [
        write_call(path, "overwrite", call_id="exists"),
        write_call(path, "一次", offset=4, call_id="lost"),
        write_call(path, "一次", offset=4, call_id="replay"),
        write_call(path, "next", offset=10, call_id="next"),
    ])
    assert [m.status for m in results] == ["error", "error", "error", "success"]
    assert "uncertain" in results[1].content and "位置冲突" in results[2].content
    assert path.read_text() == "KEEP一次next"


@pytest.mark.parametrize("same_file", [False, True])
async def test_independent_files_can_be_created_together(backend: WorkspaceBackend, same_file: bool) -> None:
    """独立文件不再互相阻塞，同文件冲突在任何片段落盘前拒绝。"""
    first = backend.default.cwd / "first.txt"
    second = first if same_file else backend.default.cwd / "second.txt"
    response = write_call(first, "first", call_id="a")
    response.tool_calls.extend(write_call(second, "second", call_id="b").tool_calls)
    results = await run_tools(backend, [response])
    assert all(m.status == ("error" if same_file else "success") for m in results)
    if same_file:
        assert not first.exists()
    else:
        assert first.read_text() == "first" and second.read_text() == "second"


async def test_append_delete_alias_conflict(backend: WorkspaceBackend) -> None:
    """追加与官方 delete 工具通过不同路径操作同一物理文件时全部拒绝。"""
    path = backend.default.cwd / "file.txt"
    path.write_text("KEEP")
    alias = backend.default.cwd / "alias.txt"
    alias.symlink_to(path)
    response = write_call(path, "new", offset=4)
    response.tool_calls.append({"id": "delete", "name": "delete", "type": "tool_call", "args": {"file_path": str(alias)}})
    results = await run_tools(backend, [response])
    assert all(m.status == "error" for m in results) and path.read_text() == "KEEP"


def test_append_offset_is_checked_under_the_file_lock(backend: WorkspaceBackend) -> None:
    """竞争同一位置的多个线程仅允许一次提交。"""
    path = backend.default.cwd / "file.txt"
    path.write_text("KEEP")

    def append(index: int) -> Any:
        """模拟另一代理仍持有旧位置的并发写入。"""
        return backend.append(str(path), f"-{index}", 4)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(append, range(20)))
    assert sum(not result.error for result in results) == 1
    assert path.read_text().count("-") == 1


@pytest.mark.parametrize("operation", ["create", "append", "edit"])
def test_failed_atomic_commit_preserves_content(
    backend: WorkspaceBackend, monkeypatch: pytest.MonkeyPatch, operation: str,
) -> None:
    """提交阶段故障不留下半片段，已有文件内容和权限保留。"""
    path = backend.default.cwd / "file.txt"
    if operation != "create":
        path.write_bytes(b"KEEP\r\n")
        path.chmod(0o600)

    def fail(*args: Any, **kwargs: Any) -> None:
        """模拟最终原子发布失败。"""
        raise OSError("disk failure")

    monkeypatch.setattr(os, "link" if operation == "create" else "replace", fail)
    with pytest.raises(OSError):
        if operation == "create":
            backend.write(str(path), "new")
        elif operation == "append":
            backend.append(str(path), "new", 6)
        else:
            backend.edit(str(path), "KEEP", "new")
    if operation == "create":
        assert not path.exists()
    else:
        assert path.read_bytes() == b"KEEP\r\n" and path.stat().st_mode & 0o777 == 0o600
    assert not list(path.parent.glob(".write-*"))


async def test_memory_mount_supports_positioned_append(backend: WorkspaceBackend) -> None:
    """个人记忆挂载与工作区使用相同创建和追加契约。"""
    path = backend.default.cwd.parent / "memory/AGENTS.md"
    result = await run_tools(backend, [write_call(path, "画像", call_id="c"), write_call(path, "目标", offset=6, call_id="a")])
    assert all(m.status == "success" for m in result)
    assert path.read_text() == "画像目标" and result[-1].artifact["path"] == str(path)


def test_roundtrip_keeps_write_contents_offsets_and_receipts() -> None:
    """模型编码与跨轮恢复完整保留两种写入参数和原始回执。"""
    from langchain_openai.chat_models.base import _convert_message_to_dict

    original: list[BaseMessage] = [HumanMessage(content="继续")]
    for i in range(5):
        call = write_call(Path("/work/a.py"), f"actual-{i}", offset=i * 8 if i else None, call_id=str(i))
        original.extend([call, ToolMessage(content=f"size_bytes: {(i+1)*8}", name=call.tool_calls[0]["name"], tool_call_id=str(i), status="error" if i == 1 else "success")])
    restored = load_messages(dump_messages(original))
    assert restored == original
    for i in range(5):
        call = restored[1+i*2]
        args = json.loads(_convert_message_to_dict(call)["tool_calls"][0]["function"]["arguments"])
        (WriteFileSchema if i == 0 else AppendFileSchema).model_validate(args)
        assert args["content"] == f"actual-{i}"
        if i:
            assert args["offset"] == i * 8
        assert restored[2+i*2] == original[2+i*2]


@pytest.mark.parametrize("delegate", [False, True])
async def test_six_short_writes_remain_real_and_editable(
    backend: WorkspaceBackend, monkeypatch: pytest.MonkeyPatch, delegate: bool,
) -> None:
    """主代理和 worker 连写六个短文件后仍看到真实原文，精确编辑可直接成功。"""
    principal = ChatPrincipal("u", "c", backend.default.cwd, backend.default.cwd.parent / "memory")
    paths = [principal.workspace_dir / f"scene_{i}.txt" for i in range(6)]
    contents = [f"第{i}段中文讲解。\n" for i in range(6)]
    seen: list[list[BaseMessage]] = []
    generate = FileModel._generate

    def capture(
        self: FileModel, messages: list[BaseMessage], stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None, **kwargs: Any,
    ) -> ChatResult:
        """保存模型真正接收的历史副本，执行仍由生产图完成。"""
        seen.append(deepcopy(messages))
        return generate(self, messages, stop=stop, run_manager=run_manager, **kwargs)

    monkeypatch.setattr(FileModel, "_generate", capture)
    creates = AIMessage(content="", tool_calls=[
        write_call(path, text, call_id=f"c{i}").tool_calls[0]
        for i, (path, text) in enumerate(zip(paths, contents, strict=True))
    ])
    edits = AIMessage(content="", tool_calls=[
        {"id": f"e{i}", "name": "edit_file", "args": {
            "file_path": str(paths[i]), "old_string": contents[i], "new_string": contents[i] + "已校验。",
        }} for i in range(4)
    ])
    responses = [creates, edits, AIMessage(content="完成")]
    if delegate:
        responses = [AIMessage(content="", tool_calls=[{
            "id": "delegate", "name": "task",
            "args": {"subagent_type": "worker", "description": "生成六段讲解并精确修改前四段"},
        }]), *responses, AIMessage(content="全部完成")]
    model = FileModel(responses=responses)
    result = RunResult()
    cfg = replace(settings, skills_dir=backend.default.cwd.parent / "skills")
    run_ctx = AgentRunContext(principal=principal, backend=backend, result=result, cfg=cfg)
    graph = build_tutor_agent(model, run_ctx)
    await graph.ainvoke({"messages": [HumanMessage(content="生成六段讲解")]}, context=principal)
    for i, path in enumerate(paths):
        assert path.read_text() == contents[i] + ("已校验。" if i < 4 else "")
    history = next(messages for messages in seen if any(
        isinstance(m, ToolMessage) and m.tool_call_id == "c5" for m in messages
    ))
    restored = load_messages(dump_messages(history))
    actual = {
        call["id"]: call["args"]["content"]
        for m in restored if isinstance(m, AIMessage)
        for call in m.tool_calls if call["name"] == "write_file"
    }
    assert actual == {f"c{i}": text for i, text in enumerate(contents)}
    assert all(m.status == "success" for m in result.transcript if isinstance(m, ToolMessage))


async def test_production_worker_uses_same_create_append_chain(backend: WorkspaceBackend) -> None:
    """真实生产子图使用相同文件工具，完整生成长文件并由父代理收尾。"""
    principal = ChatPrincipal("u", "c", backend.default.cwd, backend.default.cwd.parent / "memory")
    path = principal.workspace_dir / "output/lesson.py"
    pieces = [f'def lesson_{i}() -> int:\n    """{"讲解" * 1100}"""\n    return {i}\n\n' for i in range(10)]
    responses = [AIMessage(content="", tool_calls=[{"id": "delegate", "name": "task", "args": {"subagent_type": "worker", "description": "生成完整示例并交付"}}])]
    size = 0
    for i, piece in enumerate(pieces):
        responses.append(write_call(path, piece, offset=size if i else None, call_id=f"s{i}"))
        size += len(piece.encode())
    responses.extend([AIMessage(content="子代理已完成"), AIMessage(content="全部完成")])
    model = FileModel(responses=responses)
    result = RunResult()
    cfg = replace(settings, skills_dir=backend.default.cwd.parent / "skills")
    run_ctx = AgentRunContext(principal=principal, backend=backend, result=result, cfg=cfg)
    graph = build_tutor_agent(model, run_ctx)
    from app.chat.stream import stream_graph
    async for _ in stream_graph(graph, [HumanMessage(content="委派生成完整示例")], result,
                                principal=principal, cfg=cfg):
        pass
    assert path.read_text() == "".join(pieces) and len(ast.parse(path.read_text()).body) == 10
    assert result.final_message.content == "全部完成"
    assert result.tool_calls.count("write_file") == 1 and result.tool_calls.count("append_file") == 9


def test_exported_schemas_and_model_diagnostics(backend: WorkspaceBackend) -> None:
    """模型只看到新契约，诊断包含结束原因与字段名但不保存完整请求。"""
    tools = {tool.name: convert_to_openai_tool(tool)["function"]["parameters"] for tool in WorkspaceFilesystemMiddleware(backend=backend).tools}
    assert set(tools["write_file"]["required"]) == {"file_path", "content"}
    assert set(tools["append_file"]["required"]) == {"file_path", "content", "offset"}
    assert "mode" not in tools["write_file"]["properties"] and "maxLength" not in tools["write_file"]["properties"]["content"]
    message = write_call(Path("/work/a"), "private text")
    message.response_metadata = {"finish_reason": "length"}
    detail = model_result(message)
    assert "finish=length" in detail and "write_file(content, file_path)" in detail and "private text" not in detail


@pytest.mark.parametrize("command,denied", [
    ("echo ok 2>/dev/null; echo done", False), ("echo ok 2>/dev/null|tail -1", False),
    ('echo ok 2>"/dev/null"; echo done', False), ("echo ok >/dev/'null'", False),
    ('echo "text > /dev/zero"', False), ("echo '>' /dev/zero", False),
    (r"echo \> /dev/zero", False), ("echo ok # > /dev/zero", False),
    ("echo x >/dev/zero", True), ('echo x >>"/dev/zero"', True),
    ("echo x >/dev/nullish", True), ("echo x &>/dev/disk0", True),
])
def test_device_precheck_respects_shell_words(command: str, denied: bool) -> None:
    """重定向目标与普通正文分开，精确放行 null 而非所有 null 前缀。"""
    assert (check_command(command) is not None) == denied


def test_shell_preserves_host_path(backend: WorkspaceBackend, monkeypatch: pytest.MonkeyPatch) -> None:
    """保留启动进程的完整 PATH 和查找顺序，包括已有服务环境。"""
    path = f"{sys.prefix}/bin:/custom/toolchain/bin:/usr/bin::/usr/bin"
    monkeypatch.setenv("PATH", path)
    env = clean_shell_env(backend.default.cwd, backend.default.cwd.parent / "skills")
    assert env["PATH"] == path


async def test_pipefail_keeps_failed_install_status(backend: WorkspaceBackend) -> None:
    """失败命令经过成功的 tail 后仍失败，后续成功依赖链不执行。"""
    result = await backend.aexecute("(printf 'installation failed'; exit 7) | tail -1 && touch should-not-run")
    assert result.exit_code == 7 and "installation failed" in result.output
    assert not (backend.default.cwd / "should-not-run").exists()


async def test_cancelled_append_finishes_whole_fragment_before_release(
    backend: WorkspaceBackend, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """取消不能丢弃磁盘线程，后端收尾等待整段提交且不留下临时文件。"""
    import threading

    path = backend.default.cwd / "file.txt"
    path.write_bytes(b"KEEP\r\n")
    started, release = threading.Event(), threading.Event()
    commit = backend.default._commit_file

    def delayed(path: Path, content: bytes, *, create: bool = False, append: bool = False) -> int:
        """在真实原子提交前设置屏障。"""
        started.set()
        release.wait(2)
        return commit(path, content, create=create, append=append)

    monkeypatch.setattr(backend.default, "_commit_file", delayed)
    task = asyncio.create_task(backend.aappend(str(path), "整段🙂", 6))
    try:
        assert await asyncio.to_thread(started.wait, 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        closing = asyncio.create_task(backend.close())
        await asyncio.sleep(0.01)
        assert not closing.done() and path.read_bytes() == b"KEEP\r\n"
    finally:
        release.set()
    await asyncio.wait_for(closing, 3)
    assert path.read_bytes() == b"KEEP\r\n" + "整段🙂".encode()
    assert not list(path.parent.glob(".write-*"))


def test_main_uses_app_instance_without_file_watching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """命令行入口直接传应用实例，关闭重载并固定单进程。"""
    import uvicorn

    from app.main import app, main

    captured: dict[str, Any] = {}

    def fake_run(application: Any, **kwargs: Any) -> None:
        """记录入口传给 Uvicorn 的启动参数。"""
        captured["app"] = application
        captured.update(kwargs)

    monkeypatch.setattr(uvicorn, "run", fake_run)
    main()
    assert captured["app"] is app
    assert captured["reload"] is False
    assert captured["workers"] == 1
    assert captured["log_config"] is None
