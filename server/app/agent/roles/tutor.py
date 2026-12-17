"""装配 Tutor 主智能体，复用模型与工具客户端并转发每轮执行输出。"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, aclosing
from typing import Any

from deepagents.middleware._state import private_state_field_names
from deepagents.middleware.skills import SkillsMiddleware
from deepagents.middleware.subagents import SubAgentMiddleware
from langchain.agents import create_agent
from langchain.agents.middleware import (
    AgentMiddleware,
    ModelCallLimitMiddleware,
    ModelRefusalMiddleware,
    TodoListMiddleware,
    ToolErrorMiddleware,
)
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage
from langchain_core.tools import BaseTool
from langgraph.graph.state import CompiledStateGraph

from app.agent.harness.context.images import (
    CONTENT_READABLE_STATES,
    TURN_ATTACHMENT_STATE,
    TurnAttachmentState,
    mark_current_attachment_accessed,
)
from deepagents.middleware.unsupported_content import UnsupportedContentMiddleware
from app.agent.harness.middleware.context import ToolHistoryMiddleware
from app.agent.harness.middleware.filesystem import (
    FileMutationMiddleware,
    WorkspaceFilesystemMiddleware,
)
from app.agent.harness.middleware.mcp import MCPToolsMiddleware
from app.agent.harness.middleware.media import ToolMediaMiddleware
from app.agent.harness.middleware.response import ModelResponseMiddleware
from app.agent.harness.middleware.summary import build_summary_middleware
from app.agent.harness.middleware.tool_guard import ShellGuardMiddleware
from app.agent.harness.middleware.trace import ModelTraceMiddleware, ToolTraceMiddleware
from app.agent.prompts.loader import build_workspace_prompt, join_blocks, load_prompt
from app.agent.roles.explorer import build_explorer_agent
from app.agent.roles.worker import build_worker_agent
from app.agent.runtime.backend import ProcessTracker, build_backend
from app.agent.runtime.contracts import (
    AgentOutput,
    AgentRunContext,
    AttachmentFinder,
    AttachmentResolver,
    ChatPrincipal,
    PersonalKnowledgeFinder,
)
from app.agent.runtime.errors import format_tool_error
from app.agent.runtime.model import (
    build_chat_model,
    build_chat_model_for,
    configure_model_spec,
    configure_model_thinking,
)
from app.agent.runtime.model_gate import (
    ModelRuntime,
    get_default_model_runtime,
    load_model_runtime,
    set_default_model_runtime,
)
from app.agent.runtime.stream import stream_graph
from app.agent.tools.attachments import (
    build_find_attachments_tool,
    build_search_document_tool,
)
from app.agent.runtime.mcp import DEFAULT_MCP_CONFIG, MCPRuntime
from app.agent.tools.search import build_search_knowledge_tool, web_search
from app.agent.tools.vision import build_review_tool
from app.core.config import CONFIG_FILE, SERVER_DIR, AppSettings, settings


def build_tutor_agent(
    model: BaseChatModel,
    run_ctx: AgentRunContext,
) -> CompiledStateGraph[Any, Any]:
    """使用同一本轮模型装配 Tutor、Explorer 与 Worker。"""
    cfg = run_ctx.cfg
    runtime = run_ctx.runtime or get_default_model_runtime()
    model = configure_model_spec(model, runtime.spec)
    execution = cfg.agent.execution
    context = cfg.agent.context
    budget = runtime.input_budget
    backend = build_backend(
        run_ctx.principal, skills_dir=cfg.skills_dir,
        shell_timeout=execution.shell_timeout, role="tutor",
        process_tracker=run_ctx.process_tracker,
    )
    prompt = load_prompt("agents/tutor")
    todo_prompt = load_prompt("middleware/todo")
    if todo_prompt.tool_description is None:
        raise ValueError("Todo 提示词缺少 tool_description")

    # 知识库检索始终可用；联网搜索与视觉审核分别依赖各自配置密钥/模型是否启用。
    tools: list[BaseTool] = [build_search_knowledge_tool(run_ctx.search_personal_knowledge)]
    if cfg.search.api_key:
        tools.append(web_search)
    if cfg.agent.vision.enabled:
        tools.append(build_review_tool(
            backend, agent_name="tutor", resolve_attachment=run_ctx.resolve_attachment,
        ))
    if run_ctx.find_attachments is not None:
        tools.append(build_find_attachments_tool(run_ctx.find_attachments))
        tools.append(build_search_document_tool(
            run_ctx.find_attachments, backend, agent_name="tutor",
        ))
    tools.extend(run_ctx.extra_tools)

    # 子智能体复用同一模型与运行上下文，各自装配独立后端与中间件。
    explorer = build_explorer_agent(model, run_ctx)
    worker = build_worker_agent(model, run_ctx)

    # 中间件顺序决定包裹层次：靠前者更外层，观测器必须包住错误转换与媒体落盘，
    # 模型输入定稿必须先于重试与观测，摘要则位于历史裁剪之后、最终输入准备之前。
    middleware: list[AgentMiddleware] = [
        TodoListMiddleware(
            system_prompt=todo_prompt.body,
            tool_description=todo_prompt.tool_description,
        ),
        SkillsMiddleware(
            backend=backend,
            sources=["/skills/"],
            system_prompt=load_prompt(
                "middleware/skills",
                variables=(
                    "skills_locations",
                    "skills_load_warnings",
                    "skills_list",
                ),
            ).body,
        ),
        ModelCallLimitMiddleware(
            run_limit=execution.max_model_calls,
            exit_behavior="error",
        ),
        ToolTraceMiddleware("tutor", principal=run_ctx.principal),
        ToolErrorMiddleware(on_error=format_tool_error),
        ToolMediaMiddleware(run_ctx.principal.workspace_dir),
        *(
            [MCPToolsMiddleware(
                session=run_ctx.mcp_session,
                allow=cfg.agent.mcp.allow_for("tutor"),
                max_loaded=cfg.agent.mcp.max_loaded,
                max_schema_bytes=cfg.agent.mcp.max_schema_bytes,
            )]
            if run_ctx.mcp_session is not None and cfg.agent.mcp.allow_for("tutor") else []
        ),
        ToolHistoryMiddleware(
            trigger=max(1, int(budget * context.summary_trigger_ratio)),
            keep=context.tool_results_keep,
            runtime=runtime,
        ),
        build_summary_middleware(model, name="tutor", backend=backend, cfg=cfg, runtime=runtime),
        WorkspaceFilesystemMiddleware(
            backend=backend,
            role="tutor",
            max_execute_timeout=execution.shell_timeout,
            allowed_roots=(
                run_ctx.principal.workspace_dir,
                cfg.skills_dir,
                run_ctx.principal.memory_dir,
            ),
            resolve_attachment=run_ctx.resolve_attachment,
        ),
        UnsupportedContentMiddleware(),
        ModelTraceMiddleware(
            "tutor", principal=run_ctx.principal, runtime=runtime,
        ),
        ModelResponseMiddleware(
            agent_name="tutor",
            source_id=cfg.agent.llm.source_id,
            resolve_attachment=run_ctx.resolve_attachment,
            emit_response=True,
        ),
        ModelRefusalMiddleware(),
        # 最小护栏：仅拦截明确越界路径与宿主机高危操作，工作区内正常命令放行。
        ShellGuardMiddleware(
            workspace_dir=run_ctx.principal.workspace_dir,
            protected_files=(CONFIG_FILE, DEFAULT_MCP_CONFIG),
            isolated_roots=(
                (cfg.chat_workspace_dir, run_ctx.principal.user_id),
                (cfg.memory_dir, run_ctx.principal.user_id),
                (cfg.personal_kb_dir, run_ctx.principal.user_id),
            ),
            readonly_roots=(cfg.skills_dir,),
            server_root=SERVER_DIR,
        ),
        FileMutationMiddleware(backend=backend),
    ]

    # 获取不应该传递给子智能体的私有状态字段。
    private_state_keys = private_state_field_names(
        *(item.state_schema for item in middleware)
    )

    # 子智能体中间件排在最外层，task 工具调用由它分发给 Explorer/Worker。
    return create_agent(
        model=model,
        tools=tools,
        middleware=[
            SubAgentMiddleware(
                backend=backend,
                subagents=[explorer, worker],
                task_description=load_prompt(
                    "middleware/subagent",
                    variables=("available_agents",),
                ).body,
                private_state_keys=private_state_keys,
            ),
            *middleware,
        ],
        name=prompt.name,
        # 系统提示词由角色正文、记忆使用说明与工作区路径规范三段拼接。
        system_prompt=join_blocks(
            prompt.body,
            load_prompt("middleware/memory").body,
            build_workspace_prompt(run_ctx.principal, cfg, role="tutor"),
        ),
        context_schema=ChatPrincipal,
    )


class TutorAgent:
    """管理共享模型客户端、默认模型运行时与进程级 MCP 运行时。"""

    def __init__(
        self,
        *,
        cfg: AppSettings | None = None,
        mcp: MCPRuntime | None = None,
        extra_tools: tuple[BaseTool, ...] = (),
    ) -> None:
        """初始化共享模型客户端并保存显式注入的 MCP 运行时与额外工具。"""
        self.cfg = cfg or settings
        self.mcp = mcp
        self.extra_tools = tuple(extra_tools)
        self.model = build_chat_model(self.cfg)
        self._runtime: ModelRuntime | None = None
        self._select_lock = asyncio.Lock()

    @property
    def enabled(self) -> bool:
        """判断对话模型是否已配置。"""
        return self.model is not None

    async def ensure_runtime(self) -> ModelRuntime:
        """查询并缓存 ModelGate 模型规格，同时注册为进程默认模型运行时。"""
        if self._runtime is None:
            self._runtime = await load_model_runtime(self.cfg)
        set_default_model_runtime(self._runtime)
        return self._runtime

    async def select_model(self, model: str) -> ModelRuntime:
        """切换当前进程的后续运行模型，并同步更新模型客户端与默认运行时。

        模型列表/规格仍由 ModelGate 唯一提供；这里只接受网关能够解析的模型，
        并复用原 ModelGateClient，切换失败时保持旧模型不变。
        """
        model = model.strip()
        async with self._select_lock:
            current = await self.ensure_runtime()
            if current.spec.model == model:
                return current
            # ModelGateClient.spec 会验证模型目录并在未知模型时抛 ModelGateError。
            spec = await current.client.spec(model)
            if spec.model != model:
                raise ValueError("ModelGate 返回了不一致的模型标识")
            selected_model = build_chat_model_for(self.cfg, spec.model)
            if selected_model is None:
                raise ValueError("当前模型客户端未启用")
            selected_runtime = ModelRuntime(spec, current.client)
            self.model = selected_model
            self._runtime = selected_runtime
            set_default_model_runtime(selected_runtime)
            return selected_runtime

    async def stream_run(
        self,
        messages: list[BaseMessage],
        *,
        principal: ChatPrincipal,
        enable_thinking: bool = False,
        find_attachments: AttachmentFinder | None = None,
        resolve_attachment: AttachmentResolver | None = None,
        search_personal_knowledge: PersonalKnowledgeFinder | None = None,
        enable_checkpoint: bool = True,
    ) -> AsyncIterator[AgentOutput]:
        """创建当前会话的独立 Graph，并通过单一输出流返回事件、检查点与终态。"""
        if self.model is None:
            raise RuntimeError("对话能力未启用")
        runtime = await self.ensure_runtime()
        # Agent 的 source_id / 推理历史归属仍由实际选择的模型决定；替换浅拷贝
        # 配置，不修改进程级原始配置对象。
        cfg = (
            replace(
                self.cfg,
                agent=replace(
                    self.cfg.agent,
                    llm=replace(self.cfg.agent.llm, model=runtime.spec.model),
                ),
            )
            if runtime.spec.model != self.cfg.agent.llm.model
            else self.cfg
        )

        # 按当前请求切换思考模式，不重新创建底层模型客户端。
        model = configure_model_thinking(
            self.model,
            enable_thinking=enable_thinking,
        )
        model = configure_model_spec(model, runtime.spec)
        # 单轮状态保存图片编码/附件解析缓存与已读集合，结束即释放，不跨会话共享。
        turn_state = TurnAttachmentState()
        process_tracker = ProcessTracker()
        state_token = TURN_ATTACHMENT_STATE.set(turn_state)
        image_supported = runtime.spec.supports_vision
        for message in messages:
            content = message.content
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict):
                    continue
                extras = block.get("extras")
                if not isinstance(extras, dict):
                    continue
                attachment_id = extras.get("attachment_id")
                if not isinstance(attachment_id, str) or not attachment_id:
                    continue
                if block.get("type") == "image" and image_supported:
                    mark_current_attachment_accessed("tutor", attachment_id)
                elif block.get("type") == "text" and extras.get("kind") != "image" and extras.get("content_state") in CONTENT_READABLE_STATES:
                    mark_current_attachment_accessed("tutor", attachment_id)

        try:
            # MCP 按 Run 生命周期绑定当前会话工作区，结束、取消或异常时统一回收。
            async with AsyncExitStack() as stack:
                session = (
                    self.mcp.open_session(principal.workspace_dir)
                    if self.mcp is not None and self.mcp.enabled else None
                )
                if session is not None:
                    stack.push_async_callback(session.aclose)
                run_ctx = AgentRunContext(
                    principal=principal,
                    cfg=cfg,
                    mcp_session=session,
                    extra_tools=self.extra_tools,
                    find_attachments=find_attachments,
                    resolve_attachment=resolve_attachment,
                    search_personal_knowledge=search_personal_knowledge,
                    process_tracker=process_tracker,
                    runtime=runtime,
                )
                # 每轮重新装配图：不同会话的工作区、记忆目录与角色挂载互不相同。
                graph = build_tutor_agent(model, run_ctx)

                # 显式关闭内层 stream_graph，保证消费端中断时先停止图与工具，再回收本轮进程组。
                async with aclosing(stream_graph(
                    graph,
                    messages,
                    principal=principal,
                    cfg=cfg,
                    enable_checkpoint=enable_checkpoint,
                    root_agent=graph.name or "tutor",
                    runtime=runtime,
                )) as outputs:
                    async for output in outputs:
                        yield output

        finally:
            try:
                # 在返回给 RunService 释放会话占用前，确保本轮全部前台命令进程组已终止并回收。
                await process_tracker.terminate_all()
            finally:
                # 即使进程回收异常也要清空缓存并恢复 ContextVar，防止状态泄露到下一个请求。
                turn_state.clear()
                TURN_ATTACHMENT_STATE.reset(state_token)
