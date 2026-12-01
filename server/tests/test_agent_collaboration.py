"""通过真实 Graph 和文件后端验证并行委派、技能、权限及取消。"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import BaseTool, tool
from langchain_core.tools import ToolException
from pydantic import Field

from app.chat.agent.tutor import TutorAgent
from app.chat.context import PreparedTurn
from app.chat.schemas import RunResult
from app.chat.workspace import ChatPrincipal, UnsafePathError, build_backend
from app.config import settings


class CollaborationModel(BaseChatModel):
    """只决定测试步骤；并发、状态、文件操作与流式转发全部使用生产实现。"""

    root: Path
    cancel_mode: bool = False
    captured: list[list[BaseMessage]] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        """声明独立测试模型类型。"""
        return "collaboration-test"

    def bind_tools(self, tools: Sequence[BaseTool | dict[str, Any]], **kwargs: Any) -> BaseChatModel:
        """允许框架绑定生产工具，不修改工具节点执行行为。"""
        return self

    def _generate(
        self, messages: list[BaseMessage], stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None, **kwargs: Any,
    ) -> ChatResult:
        """根据委派及已完成工具结果返回确定步骤，避免共享迭代器影响并发。"""
        self.captured.append(messages)
        system = str(messages[0].content)
        description = str(next(m.content for m in messages if isinstance(m, HumanMessage)))
        replies = [m for m in messages if isinstance(m, ToolMessage)]
        calls: list[dict[str, Any]] = []
        content = ""
        if "个性化学习" in system or "Mentorly 学习助手" in system:
            completed = [m for m in replies if m.name == "task"]
            if not completed:
                calls = [
                    {"name": "task", "args": {"subagent_type": "worker", "description": name},
                     "id": f"task-{name}"}
                    for name in ("A", "B")
                ]
            elif any("阻塞" in str(message.content) for message in completed):
                content = "部分任务阻塞，保留已完成文件"
            elif len(completed) == 2 and not any(m.name == "execute" for m in replies):
                calls = [{"name": "execute", "id": "publish", "args": {
                    "command": "test -s A.md && test -s B.md && cp A.md B.md output/",
                }}]
            else:
                content = "主代理验收完成"
        elif not replies:
            calls = [{"name": "read_file", "id": "read-skill", "args": {
                "file_path": str(self.root / "skills" / "new-capability" / "SKILL.md"),
            }}]
        elif len(replies) == 1:
            if self.cancel_mode:
                calls = [{"name": "execute", "id": "long-command", "args": {
                    "command": f"echo $$ > {description}.pid; sleep 60",
                }}]
            else:
                calls = [
                    {"name": "rendezvous", "id": "shared-tool-id", "args": {"name": description}},
                    {"name": "write_file", "id": "shared-write-id", "args": {
                        "file_path": str(self.root / "work" / f"{description}.md"),
                        "content": f"# {description}\n已独立完成并准备校验。",
                    }},
                ]
        else:
            content = f"阻塞 {description}" if any(m.status == "error" for m in replies) else f"完成 {description}"
        message = AIMessage(
            content=content, tool_calls=calls,
            usage_metadata={"input_tokens": 10, "output_tokens": 2, "total_tokens": 12},
        )
        return ChatResult(generations=[ChatGeneration(message=message)])


def prepare_workspace(tmp_path: Path) -> tuple[ChatPrincipal, Path]:
    """创建动态技能和私有记忆，供生产中间件独立发现。"""
    skill = tmp_path / "skills" / "new-capability"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: new-capability\ndescription: 用于独立制作和校验的新增技能。\n---\n动态技能正文。",
    )
    memory = tmp_path / "memory"
    memory.mkdir()
    (memory / "AGENTS.md").write_text("用户私有学习记忆")
    return ChatPrincipal("u", "c", tmp_path / "work", memory), skill.parent


async def test_parallel_workers_discover_skills_and_preserve_main_context(tmp_path: Path) -> None:
    """两个 Worker 并行完成局部文件，主代理自行校验并发布，不委派整体验收。"""
    principal, skills = prepare_workspace(tmp_path)
    arrived: set[str] = set()
    both = asyncio.Event()

    @tool
    async def rendezvous(name: str) -> str:
        """只有两个独立工具调用均已进入才放行，串行执行会触发测试超时。"""
        arrived.add(name)
        if len(arrived) == 2:
            both.set()
        await asyncio.wait_for(both.wait(), 3)
        return f"{name} 已并行执行"

    model = CollaborationModel(root=tmp_path)
    cfg = replace(settings, skills_dir=skills)
    agent = TutorAgent(model=model, cfg=cfg)
    agent.mcp_tools = [rendezvous]
    backend = build_backend(principal, skills_dir=skills, shell_timeout=5)
    result = RunResult()
    try:
        events = [event async for event in agent.stream_run(
            PreparedTurn(principal, [HumanMessage(content="并行编写并依序验证")]), result, backend,
        )]
    finally:
        await backend.close()
    assert arrived == {"A", "B"}
    assert result.final_message is not None and result.final_message.content == "主代理验收完成"
    assert result.context_messages is not None
    assert all("动态技能正文" not in str(message.content) for message in result.context_messages)
    assert {path.name for path in (principal.workspace_dir / "output").iterdir()} == {"A.md", "B.md"}
    worker_inputs = [messages for messages in model.captured if "任务执行智能体" in str(messages[0].content)]
    assert worker_inputs
    for messages in worker_inputs:
        system = str(messages[0].content)
        assert "new-capability" in system
        assert "用户私有学习记忆" not in system and 'memory="' not in system
    progress = [payload for name, payload in events if name == "progress"]
    starts = {p["parent_call_id"] for p in progress if p["name"] == "rendezvous" and p["state"] == "running"}
    assert starts == {"task-A", "task-B"}
    assert any(
        p["name"] == "execute" and p["agent"] == "tutor"
        and p["state"] == "completed" and p["parent_call_id"] is None
        for p in progress
    )
    tool_messages = [m for m in result.transcript if isinstance(m, ToolMessage) and m.name == "rendezvous"]
    assert {m.additional_kwargs["parent_call_id"] for m in tool_messages} == {"task-A", "task-B"}
    assert result.model_usage["tutor"]["calls"] == 3
    assert result.model_usage["worker"]["calls"] == 6
    assert result.model_usage["worker"]["total_tokens"] == 72
    assert [data["text"] for name, data in events if name == "message"] == ["主代理验收完成"]


async def test_cancel_parallel_workers_cleans_process_groups(tmp_path: Path) -> None:
    """取消主 Graph 后，两个子任务的长命令及进程组全部终止。"""
    principal, skills = prepare_workspace(tmp_path)
    agent = TutorAgent(
        model=CollaborationModel(root=tmp_path, cancel_mode=True),
        cfg=replace(settings, skills_dir=skills),
    )
    backend = build_backend(principal, skills_dir=skills, shell_timeout=90)
    result = RunResult()

    async def consume() -> None:
        """持续消费生产流，使两个长命令保持受主任务监管。"""
        async for _ in agent.stream_run(
            PreparedTurn(principal, [HumanMessage(content="并行长任务")]), result, backend,
        ):
            pass

    execution = asyncio.create_task(consume())
    try:
        async with asyncio.timeout(5):
            while not all((principal.workspace_dir / f"{name}.pid").is_file() for name in ("A", "B")):
                if execution.done():
                    await execution
                await asyncio.sleep(0.02)
        execution.cancel()
        with pytest.raises(asyncio.CancelledError):
            await execution
    finally:
        execution.cancel()
        await asyncio.gather(execution, return_exceptions=True)
        await backend.close()
    for name in ("A", "B"):
        pid = int((principal.workspace_dir / f"{name}.pid").read_text())
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    assert result.final_message is None


async def test_worker_failure_returns_evidence_without_false_delivery(tmp_path: Path) -> None:
    """工具失败返回子任务上下文，主图能收到阻塞结果及配对的失败事件。"""
    principal, skills = prepare_workspace(tmp_path)

    @tool
    async def rendezvous(name: str) -> str:
        """为一个子任务制造可报告的业务失败，另一个正常完成。"""
        if name == "B":
            raise ToolException("测试依赖不可用")
        return "完成"

    agent = TutorAgent(
        model=CollaborationModel(root=tmp_path), cfg=replace(settings, skills_dir=skills),
    )
    agent.mcp_tools = [rendezvous]
    backend = build_backend(principal, skills_dir=skills, shell_timeout=3)
    result = RunResult()
    try:
        events = [event async for event in agent.stream_run(
            PreparedTurn(principal, [HumanMessage(content="并行执行")]), result, backend,
        )]
    finally:
        await backend.close()
    assert result.final_message is not None and "阻塞" in result.final_message.content
    assert result.context_messages is not None
    assert any(isinstance(m, ToolMessage) and m.name == "task" and "阻塞" in str(m.content)
               for m in result.context_messages)
    assert any(name == "progress" and data["name"] == "rendezvous"
               and data["state"] == "failed" and data["parent_call_id"] == "task-B"
               for name, data in events)
    assert list((principal.workspace_dir / "output").iterdir()) == []


async def test_child_backends_enforce_readonly_and_memory_boundaries(tmp_path: Path) -> None:
    """权限来自实际文件后端，而非仅来自角色提示词。"""
    principal, skills = prepare_workspace(tmp_path)
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2)
    explorer = backend.for_subagent(principal, readonly=True)
    worker = backend.for_subagent(principal, readonly=False)
    path = str(principal.workspace_dir / "test.txt")
    try:
        assert (await explorer.awrite(path, "禁止")).error
        with pytest.raises(NotImplementedError):
            await explorer.aexecute("true")
        assert not (await worker.awrite(path, "允许")).error
        assert (await explorer.aedit(str(principal.memory_dir / "AGENTS.md"), "用户", "修改")).error
        with pytest.raises(UnsafePathError):
            await worker.aedit(str(principal.memory_dir / "AGENTS.md"), "用户", "修改")
        assert (principal.memory_dir / "AGENTS.md").read_text() == "用户私有学习记忆"
    finally:
        await backend.close()


async def test_concurrent_workers_cannot_overwrite_or_duplicate_append(tmp_path: Path) -> None:
    """共享物理文件锁、创建冲突和字节校验共同保护同名产物。"""
    principal, skills = prepare_workspace(tmp_path)
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2)
    workers = [backend.for_subagent(principal, readonly=False) for _ in range(2)]
    path = str(principal.workspace_dir / "shared.md")
    try:
        created = await asyncio.gather(*(child.awrite(path, "起点") for child in workers))
        assert sum(not result.error for result in created) == 1
        offset = len("起点".encode())
        appended = await asyncio.gather(*(child.aappend(path, "追加", offset) for child in workers))
        assert sum(not result.error for result in appended) == 1
        edited = await asyncio.gather(*(child.aedit(path, "起点", "替换") for child in workers))
        assert sum(not result.error for result in edited) == 1
        assert Path(path).read_text() == "替换追加"
    finally:
        await backend.close()
