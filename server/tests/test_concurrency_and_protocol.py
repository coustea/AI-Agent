"""并发委派、预算一致性、异常隔离与工具注册的回归测试。"""

from __future__ import annotations

from unittest.mock import patch

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.exceptions import ModelConnectionError
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage, AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import ToolException
from pydantic import Field

from app.agent.runtime.contracts import AgentRunContext, ChatPrincipal, RunOutcome, StreamEvent
from app.agent.roles.tutor import TutorAgent, build_tutor_agent
from app.agent.runtime.errors import format_tool_error
from app.agent.runtime.model import ModelOutputTruncatedError, ModelProtocolError, validate_model_response
from app.agent.runtime.backend import build_backend
from app.core.config import settings


class ConcurrentModel(BaseChatModel):
    """只决定步骤；并发、状态与文件操作全部使用生产实现。"""

    root: Path
    started: set[str] = Field(default_factory=set)
    both_started: Any = None
    release: Any = None
    captured: list[list[BaseMessage]] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        """声明独立测试模型类型。"""
        return "concurrent-test"

    def bind_tools(self, tools: Any, **kwargs: Any) -> BaseChatModel:
        """允许框架绑定生产工具。"""
        return self

    def _generate(
        self, messages: list[BaseMessage], stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None, **kwargs: Any,
    ) -> ChatResult:
        """主代理一次响应发出两个 task，Worker 通过屏障证明真实并发。"""
        self.captured.append(messages)
        system = str(messages[0].content)
        replies = [m for m in messages if isinstance(m, ToolMessage)]
        description = str(next(m.content for m in messages if isinstance(m, HumanMessage)))
        calls: list[dict[str, Any]] = []
        content = ""
        if "Mentorly 学习助手" in system:
            tasks = [m for m in replies if m.name == "task"]
            if not tasks:
                # 同一次模型响应内发起三个独立 task 调用。
                calls = [
                    {"name": "task", "id": f"task-{name}",
                     "args": {"subagent_type": "worker", "description": name}}
                    for name in ("A", "B", "C")
                ]
            else:
                content = "主代理汇总：" + " / ".join(sorted(str(m.content) for m in tasks))
        elif any(m.status == "error" for m in replies):
            # 工具失败后 Worker 如实报告阻塞，不假装成功。
            content = f"阻塞 {description}"
        elif not any(m.name == "rendezvous" for m in replies):
            # Worker 在写入文件前先进入屏障，串行执行会超时。
            calls = [{"name": "rendezvous", "id": f"rz-{description}", "args": {"name": description}}]
        elif not any(m.name == "write_file" for m in replies):
            calls = [{"name": "write_file", "id": f"w-{description}", "args": {
                "file_path": f"/{description}.md",
                "content": f"# {description}\n已完成",
            }}]
        else:
            content = f"完成 {description}"
        return ChatResult(generations=[ChatGeneration(message=AIMessage(
            content=content, tool_calls=calls,
            usage_metadata={"input_tokens": 10, "output_tokens": 2, "total_tokens": 12},
        ))])


def prepare(tmp_path: Path) -> tuple[ChatPrincipal, Path]:
    """创建最小技能目录与隔离工作区。"""
    skills = tmp_path / "skills"
    skills.mkdir()
    (tmp_path / "work").mkdir()
    return ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory"), skills


async def test_tutor_issues_multiple_tasks_and_workers_overlap(tmp_path: Path) -> None:
    """主模型一次响应包含三个 task，三个同名 Worker 的执行时间真实重叠。"""
    principal, skills = prepare(tmp_path)
    arrived: set[str] = set()
    both = asyncio.Event()

    from langchain_core.tools import tool

    @tool
    async def rendezvous(name: str) -> str:
        """三个 Worker 都进入后才放行；串行执行会等到超时。"""
        arrived.add(name)
        if len(arrived) == 3:
            both.set()
        await asyncio.wait_for(both.wait(), 5)
        return f"{name} 已并行执行"

    cfg = replace(settings, skills_dir=skills)
    with patch("app.agent.roles.tutor.build_chat_model", return_value=ConcurrentModel(root=tmp_path)):
        agent = TutorAgent(cfg=cfg)
    agent.mcp_tools = [rendezvous]
    outcome: RunOutcome | None = None
    events: list[tuple[str, dict[str, Any]]] = []
    async for item in agent.stream_run([HumanMessage(content='并行完成两个模块')], principal=principal):
        if isinstance(item, RunOutcome):
            outcome = item
        elif isinstance(item, StreamEvent):
            events.append((item.name, item.data))

    # 三个 Worker 都真实启动并完成，说明 task 调用是并发执行的。
    assert arrived == {"A", "B", "C"}
    # 并发度来自实际工具进度事件，而不是配置声明。
    assert outcome is not None and outcome.peak_concurrency >= 3
    task_progress = [
        data for kind, data in events
        if kind == "progress" and data["name"] == "task" and data["state"] == "completed"
    ]
    assert {data["parent_call_id"] for data in task_progress} == {None}
    assert len(task_progress) == 3
    assert outcome.final_message is not None and "主代理汇总" in str(outcome.final_message.content)
    assert {path.name for path in (principal.workspace_dir).glob("*.md")} == {"A.md", "B.md", "C.md"}
    # 主代理只调用一次模型来发出三个 task，而不是串行三次。
    tutor_inputs = [m for m in agent.model.captured if "Mentorly 学习助手" in str(m[0].content)]
    assert len(tutor_inputs) == 2
    # 主代理与三名并发 Worker 均注入工作区虚拟路径与本地执行路径。
    for messages in agent.model.captured:
        system = str(messages[0].content)
        assert 'files_workspace="/"' in system
        assert "shell_skills=" in system
        assert "当前会话工作目录内完整的任务执行权限" in system


async def test_cancelling_the_run_cancels_every_subtask(tmp_path: Path) -> None:
    """用户取消整轮时，所有并发子任务同步收到取消，不留下失去监管的协程。"""
    principal, skills = prepare(tmp_path)
    started: set[str] = set()
    cancelled: set[str] = set()
    entered = asyncio.Event()

    from langchain_core.tools import tool

    @tool
    async def rendezvous(name: str) -> str:
        """进入后一直等待，直到外层取消。"""
        started.add(name)
        if len(started) == 3:
            entered.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.add(name)
            raise
        return f"{name} 未被取消"

    cfg = replace(settings, skills_dir=skills)
    with patch("app.agent.roles.tutor.build_chat_model", return_value=ConcurrentModel(root=tmp_path)):
        agent = TutorAgent(cfg=cfg)
    agent.mcp_tools = [rendezvous]
    backend = build_backend(principal, skills_dir=skills, shell_timeout=5, role='tutor')

    cancelled_outcome: RunOutcome | None = None

    async def run() -> None:
        """消费整轮事件，直到被外层取消并收到唯一取消终态。"""
        nonlocal cancelled_outcome
        async for event in agent.stream_run([HumanMessage(content='并行完成两个模块')], principal=principal):
            if isinstance(event, RunOutcome):
                cancelled_outcome = event

    task = asyncio.create_task(run())
    await asyncio.wait_for(entered.wait(), 10)
    task.cancel()
    await task

    assert cancelled_outcome is not None and cancelled_outcome.status == "cancelled"
    assert started == {"A", "B", "C"}
    # 取消沿图传播到每个正在执行的子任务，而不是只停止主循环。
    assert cancelled == {"A", "B", "C"}


async def test_worker_and_tutor_share_the_same_budget() -> None:
    """主子 Agent 共用的输入预算完全来自 ModelGate 模型规格的 input_budget。"""
    from app.agent.runtime.model_gate import get_default_model_runtime

    runtime = get_default_model_runtime()
    assert runtime.input_budget == runtime.spec.input_budget > 0


@pytest.mark.parametrize("truncated", [True, False])
def test_model_response_validation_distinguishes_truncation_and_protocol(
    truncated: bool,
) -> None:
    """输出截断与残缺工具调用分别报明确异常，正常响应通过校验。"""
    if truncated:
        message = AIMessage(
            content="未完成正文", response_metadata={"finish_reason": "length"},
        )
        with pytest.raises(ModelOutputTruncatedError, match="最大长度"):
            validate_model_response(message)
        return
    message = AIMessage(
        content="",
        response_metadata={"finish_reason": "tool_calls"},
        invalid_tool_calls=[{"id": "bad", "name": "write_file", "args": "{", "error": "parse"}],
    )
    # 只有 invalid_tool_calls 时框架会直接结束图，必须在此给出明确的协议错误，
    # 而不是让任务以“未返回有效回答”失败。
    with pytest.raises(ModelProtocolError, match="无法解析"):
        validate_model_response(message)
    validate_model_response(
        AIMessage(content="完成", response_metadata={"finish_reason": "stop"})
    )


def test_subagent_model_failure_is_converted_at_task_boundary() -> None:
    """子智能体模型连接异常在 task 边界转换为可恢复结果，其他工具错误仍原样传播。"""
    from langchain.agents.middleware.types import ToolCallRequest

    def request(name: str) -> ToolCallRequest:
        """构造只带工具名称的最小请求。"""
        return ToolCallRequest(
            tool_call={"name": name, "args": {}, "id": "call"}, tool=None, state={}, runtime=None,
        )

    converted = format_tool_error(ModelConnectionError("断连"), request("task"))
    assert converted is not None and "子任务执行失败" in converted
    assert "已经生成的文件保留" in converted
    # 非 task 工具的同名异常不被吞掉。
    assert format_tool_error(ModelConnectionError("断连"), request("execute")) is None
    # 未列入可恢复分类的异常继续传播。
    assert format_tool_error(RuntimeError("未知错误"), request("task")) is None


async def test_one_worker_failure_does_not_cancel_the_other(tmp_path: Path) -> None:
    """一个 Worker 失败后，另一个 Worker 的结果与文件仍然保留并交给 Tutor。"""
    from langchain_core.tools import tool

    principal, skills = prepare(tmp_path)
    started: set[str] = set()
    both = asyncio.Event()

    @tool
    async def rendezvous(name: str) -> str:
        """B 制造业务失败，A 与 C 正常完成；三者都必须真实并发启动。"""
        started.add(name)
        if len(started) == 3:
            both.set()
        await asyncio.wait_for(both.wait(), 5)
        if name == "B":
            raise ToolException("测试依赖不可用")
        return "完成"

    cfg = replace(settings, skills_dir=skills)
    with patch("app.agent.roles.tutor.build_chat_model", return_value=ConcurrentModel(root=tmp_path)):
        agent = TutorAgent(cfg=cfg)
    agent.mcp_tools = [rendezvous]
    backend = build_backend(principal, skills_dir=skills, shell_timeout=5, role='tutor')
    outcome: RunOutcome | None = None
    events: list[tuple[str, dict[str, Any]]] = []
    async for item in agent.stream_run([HumanMessage(content='并行执行')], principal=principal):
        if isinstance(item, RunOutcome):
            outcome = item
        elif isinstance(item, StreamEvent):
            events.append((item.name, item.data))

    assert started == {"A", "B", "C"}
    assert outcome is not None and outcome.final_message is not None
    # Tutor 同时收到成功与失败结果。
    summary = str(outcome.final_message.content)
    assert "阻塞" in summary and "完成" in summary
    assert (principal.workspace_dir / "A.md").is_file()
    assert (principal.workspace_dir / "C.md").is_file()
    assert not (principal.workspace_dir / "B.md").exists()
    failed = [data for kind, data in events
              if kind == "progress" and data["name"] == "rendezvous" and data["state"] == "failed"]
    assert failed and failed[0]["parent_call_id"] == "task-B"


def test_build_tutor_agent_registers_tools_explicitly(tmp_path: Path) -> None:
    """主图和 Worker 默认显式注册全部文件、委派与本地命令工具。"""
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
    from app.agent.harness.middleware.filesystem import WorkspaceFilesystemMiddleware
    from app.agent.roles.worker import build_worker_agent

    class Model(FakeMessagesListChatModel):
        """允许绑定工具的离线模型。"""

        def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
            """复用既定响应。"""
            return self

    principal, skills = prepare(tmp_path)
    model = Model(responses=[AIMessage(content="完成")])
    cfg = replace(settings, skills_dir=skills)
    run_ctx = AgentRunContext(principal=principal, cfg=cfg)
    graph = build_tutor_agent(model, run_ctx)
    names = {tool.name for tool in graph.nodes["tools"].bound.tools_by_name.values()}
    # 项目内置工具：知识库、联网检索与视觉审核按配置显式注册。
    assert {"search_knowledge", "web_search", "review"} <= names
    # 框架中间件提供的工具，不能重复注册。
    assert {"task", "write_todos", "ls", "read_file", "write_file", "edit_file", "glob", "grep", "execute"} <= names
    worker = build_worker_agent(model, run_ctx)
    filesystem = next(item for item in worker["middleware"] if isinstance(item, WorkspaceFilesystemMiddleware))
    worker_names = {tool.name for tool in filesystem.tools}
    assert {"read_file", "write_file", "edit_file", "execute"} <= worker_names


@pytest.mark.parametrize(
    ("first", "second", "blocked"),
    [
        ("src/main.py", "ABS", True),
        ("src/main.py", "./src/main.py", True),
        ("src/a.py", "src/b.py", False),
        ("src/main.py", "OUTSIDE", False),
    ],
)
async def test_relative_and_absolute_paths_resolve_to_the_same_file(
    tmp_path: Path, first: str, second: str, blocked: bool, guard: FileMutationMiddleware) -> None:
    """同一响应对同一物理文件的两次修改被拒绝，相对路径不以进程 cwd 解析。"""
    from types import SimpleNamespace

    from langchain.agents.middleware.types import ToolCallRequest

    from app.agent.harness.middleware.filesystem import FileMutationMiddleware

    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    principal.workspace_dir.mkdir(parents=True)
    other = {
        "ABS": "/" + first,
        "OUTSIDE": str(tmp_path / "outside" / first),
    }.get(second, second)
    state = {"messages": [AIMessage(content="", tool_calls=[
        {"id": "a", "name": "write_file", "args": {"file_path": first, "content": "x"}},
        {"id": "b", "name": "write_file", "args": {"file_path": other, "content": "y"}},
    ])]}
    request = ToolCallRequest(
        tool_call={"id": "b", "name": "write_file", "args": {"file_path": other, "content": "y"}},
        tool=None, state=state, runtime=SimpleNamespace(context=principal),
    )

    async def handler(_request: ToolCallRequest) -> AIMessage:
        """模拟真实写入，只观察是否被预检拦截。"""
        return AIMessage(content="executed")

    result = await guard.awrap_tool_call(request, handler)
    assert (getattr(result, "status", None) == "error") is blocked


async def test_snapshot_keeps_messages_created_after_summarization(tmp_path: Path) -> None:
    """摘要后产生的新工具结果与最终回答持续进入有效快照，不被摘要事件永久锁定。"""
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel

    from app.agent.harness.context.messages import dump_messages, load_messages, validate_messages
    from app.agent.runtime.stream import stream_graph

    class Model(FakeMessagesListChatModel):
        """允许绑定工具的离线模型。"""

        def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
            """复用既定响应。"""
            return self

        def _generate(
            self, messages: list[BaseMessage], stop: list[str] | None = None,
            run_manager: CallbackManagerForLLMRun | None = None, **kwargs: Any,
        ) -> ChatResult:
            """摘要提示固定返回摘要正文，避免摘要次数变化打乱脚本响应顺序。"""
            last = messages[-1]
            if isinstance(last, HumanMessage) and "# 摘要任务" in str(last.content):
                return ChatResult(
                    generations=[ChatGeneration(message=AIMessage(content="摘要：保留最初约束"))],
                )
            return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

    principal, skills = prepare(tmp_path)
    (principal.memory_dir).mkdir(parents=True, exist_ok=True)
    (principal.memory_dir / "AGENTS.md").write_text("")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=5, role='tutor')
    # 工作预算压到历史长度以下，强制本轮先摘要再继续。
    # 摘要阈值固定为本用例设计时的取值，避免部署配置变化导致摘要次数改变、打乱假模型响应顺序。
    from tests.token_support import install_runtime

    install_runtime(context_window=32768, max_output_tokens=8192)
    cfg = replace(settings, skills_dir=skills, agent=replace(
        settings.agent,
        context=replace(
            settings.agent.context,
            summary_trigger_ratio=0.85,
        ),
    ))
    history: list[BaseMessage] = [HumanMessage(content="最初约束：必须保留")]
    for index in range(5):
        history += [
            AIMessage(content="", tool_calls=[{"id": f"old{index}", "name": "write_file", "args": {
                "file_path": f"/old{index}.md",
                "content": "旧正文" * 900,
            }}]),
            ToolMessage(content="ok", tool_call_id=f"old{index}", name="write_file"),
        ]
    history.append(HumanMessage(content="现在写新文件"))
    model = Model(responses=[
        AIMessage(content="", tool_calls=[{"id": "new", "name": "write_file", "args": {
            "file_path": "/new.md", "content": "新内容",
        }}]),
        AIMessage(content="最终回答：已完成"),
    ])
    outcome: RunOutcome | None = None
    run_ctx = AgentRunContext(principal=principal, cfg=cfg)
    graph = build_tutor_agent(model, run_ctx)
    async for item in stream_graph(graph, history, principal=principal, cfg=cfg):
        if isinstance(item, RunOutcome):
            outcome = item
    assert outcome is not None and outcome.snapshot is not None
    snapshot = outcome.snapshot.messages
    assert snapshot[0].additional_kwargs.get("lc_source") == "summarization"
    # 摘要之后产生的工具结果与最终回答都必须在有效快照里。
    assert any(isinstance(m, ToolMessage) and m.tool_call_id == "new" for m in snapshot)
    assert outcome.final_message is not None and "最终回答" in str(outcome.final_message.content)
    assert any("最终回答" in str(m.content) for m in snapshot)
    validate_messages(load_messages(dump_messages(snapshot)))


@pytest.mark.parametrize(
    "written",
    ["/output/report.md", "output/report.md", "ABS"],
)
async def test_framework_normalized_virtual_path_writes_real_workspace_file(
    tmp_path: Path, written: str,
) -> None:
    """框架规范化出的前导斜杠虚拟路径、相对路径与授权绝对路径写入同一真实文件。"""
    principal, skills = prepare(tmp_path)
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role='tutor')
    target = principal.workspace_dir / "output/report.md"
    (principal.workspace_dir / "output").mkdir(exist_ok=True)
    path = "/./output/report.md" if written == "ABS" else written
    result = await backend.awrite(path, "正文")
    assert not result.error
    assert target.read_text() == "正文"


@pytest.mark.parametrize("path", ["/etc/passwd", "/workspace/chat/u/c/x.cjs", "/skills/note.md"])
async def test_virtual_paths_map_to_workspace_or_protected_mount(tmp_path: Path, path: str) -> None:
    """前导斜杠表示虚拟根，宿主文件不会被修改；技能挂载由原生权限保护。"""
    from tests.test_file_writing import call, run_tools
    principal, skills = prepare(tmp_path)
    (skills / "note.md").write_text("技能资料")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role="tutor")
    before = Path("/etc/passwd").read_bytes()
    result = await run_tools(backend, [call("write_file", {"file_path": path, "content": "changed"})])
    assert (result[0].status == "error") == path.startswith("/skills/")
    if not path.startswith("/skills/"):
        assert (principal.workspace_dir / path.lstrip("/")).read_text() == "changed"
    assert (skills / "note.md").read_text() == "技能资料"
    assert Path("/etc/passwd").read_bytes() == before
