"""集中配置加载模块：模型参数与 Agent 运行策略分离。"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal, Self
from urllib.parse import urlsplit

import yaml
from pydantic import AfterValidator, ConfigDict, Field, TypeAdapter, ValidationError, model_validator

# server/app/core/config.py -> parents[2] == server/
SERVER_DIR = Path(__file__).resolve().parents[2]
CONFIG_FILE = SERVER_DIR / "config.yaml"
_RAW: dict[str, Any] = (
    yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8")) or {}
    if CONFIG_FILE.exists()
    else {}
)


def get_cfg(path: str, default: Any = None) -> Any:
    """按点号路径读取配置值，缺失时返回默认值。"""
    current: Any = _RAW
    for key in path.split("."):
        if isinstance(current, dict) and key in current:
            current = current[key]
        else:
            return default
    return current


PositiveInt = Annotated[int, Field(strict=True, gt=0)]
RetryCount = Annotated[int, Field(strict=True, ge=0)]
Seconds = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]
Ratio = Annotated[float, Field(strict=True, gt=0, lt=1)]
Temperature = Annotated[float, Field(strict=True, ge=0, le=2, allow_inf_nan=False)]
ModelProvider = Literal["nvidia", "deepseek", "llamacpp", "minimax", "openai"]


def validate_model_base_url(value: str) -> str:
    """拒绝完整聊天端点，避免 SDK 重复追加请求路径。"""
    if urlsplit(value).path.rstrip("/").endswith("/chat/completions"):
        raise ValueError(
            "base_url 必须填写 API 基础地址，不能包含 /chat/completions；"
            "SDK 会自动追加该路径（例如填写 https://api.example.com/v1）"
        )
    return value


ModelBaseUrl = Annotated[str, AfterValidator(validate_model_base_url)]


class AgentSection:
    """Agent 配置拒绝未声明字段，避免拼写错误静默失效。"""

    __pydantic_config__ = ConfigDict(extra="forbid", str_strip_whitespace=True)


@dataclass(frozen=True)
class ModelSettings(AgentSection):
    """主对话与辅助调用共用的模型连接和生成参数。"""

    # 模型供应商：NVIDIA、DeepSeek、llama.cpp、MiniMax 或标准 OpenAI 兼容端点。
    provider: ModelProvider = "llamacpp"
    # OpenAI 兼容 API 基础地址，不含 /chat/completions，不允许前端覆盖。
    base_url: ModelBaseUrl = ""
    # 服务端保存的供应商凭据，不允许返回给前端。
    api_key: str = field(default="", repr=False)
    # 服务端固定使用的模型 ID，不允许用户逐轮切换。
    model: str = ""
    # 主模型是否支持原生图片；文本模型通过独立 review 工具处理图片。
    image_inputs: bool = True
    # 默认生成温度；DeepSeek 思考模式可能忽略该参数。
    temperature: Temperature = 0.2
    # 核采样概率上限；留空时使用供应商默认值。
    top_p: Annotated[float, Field(strict=True, ge=0, le=1, allow_inf_nan=False)] | None = None
    # llama.cpp 非 Qwen3 模板与 MiniMax 启用思考时使用的强度。
    reasoning_effort: Annotated[str, Field(min_length=1)] = "high"
    # 单次模型响应允许生成的最大 Token 数，主 Agent、子 Agent 和摘要共用。
    max_output_tokens: PositiveInt = 8192
    # HTTP 各阶段与相邻流式分片的等待上限（秒），不是整次生成的总时限。
    timeout: Seconds = 300

    @property
    def source_id(self) -> str:
        """生成模型来源标识，防止跨模型复用历史思考内容。"""
        source = f"{self.provider}:{self.base_url.rstrip('/')}:{self.model}"
        return hashlib.sha256(source.encode("utf-8")).hexdigest()

    @model_validator(mode="after")
    def validate_model(self) -> Self:
        """校验模型连接信息。"""
        connection = (self.base_url, self.api_key, self.model)
        if any(connection) and not all(connection):
            raise ValueError("主模型必须完整配置 base_url、api_key 和 model")
        return self


@dataclass(frozen=True)
class VisionSettings(AgentSection):
    """独立 OpenAI 兼容视觉模型连接与审核限制，不参与主模型思考模式切换。"""

    # 视觉模型供应商（统一走 OpenAI 兼容协议）。
    provider: Literal["openai"] = "openai"
    # 视觉服务 OpenAI 兼容 API 基础地址，不含 /chat/completions。
    base_url: ModelBaseUrl = ""
    # 视觉服务凭据，仅保存在后端。
    api_key: str = field(default="", repr=False)
    # 视觉模型 ID。
    model: str = ""
    # 视觉描述与图片审核共用的生成温度。
    temperature: Temperature = 1.0
    # 核采样概率上限；留空时使用供应商默认值。
    top_p: Annotated[float, Field(strict=True, ge=0, le=1, allow_inf_nan=False)] | None = 0.95
    # 单次图片审核允许生成的最大 Token 数。
    max_tokens: PositiveInt = 4096
    # 图片分析使用的随机种子；仅显式配置时发送。
    seed: Annotated[int, Field(strict=True, ge=0)] | None = None
    # 思考强度；仅当确认托管端点支持并显式配置时发送。
    reasoning_effort: Annotated[str, Field(min_length=1)] | None = None
    # 单次视觉请求超时（秒）。
    timeout: Seconds = 120
    # 视觉服务临时失败后的额外重试次数。
    max_retries: RetryCount = 2
    # 当前进程允许同时执行的视觉请求数。
    max_concurrency: PositiveInt = 3

    @model_validator(mode="after")
    def validate_connection(self) -> Self:
        """视觉模型连接信息必须全部填写或全部留空。"""
        connection = (self.base_url, self.api_key, self.model)
        if any(connection) and not all(connection):
            raise ValueError("视觉模型必须完整配置 base_url、api_key 和 model")
        return self


@dataclass(frozen=True)
class ExecutionSettings(AgentSection):
    """Agent 执行边界：调用次数、并发、超时与统一模型重试策略。"""

    # Tutor 主智能体在单轮任务中允许发起的模型调用次数上限。
    max_model_calls: PositiveInt = 200
    # Explorer / Worker 子智能体在单次委派中允许的模型调用次数上限。
    subagent_max_model_calls: PositiveInt = 40
    # 单轮图执行允许同时运行的工具/子任务数量上限。
    max_concurrency: PositiveInt = 6
    # 模型遇到可恢复异常时的额外重试次数，首次等待 5 秒并指数退避。
    model_retries: RetryCount = 3
    # 单次 Shell 命令的默认超时时间及工具可指定超时的上限（秒）。
    shell_timeout: PositiveInt = 7200


@dataclass(frozen=True)
class ContextSettings(AgentSection):
    """Tutor、Explorer、Worker 共用的上下文容量与历史压缩策略。"""

    # 模型单次请求的总上下文容量；属于 Agent Harness 的输入预算管理。
    context_window: PositiveInt = 65536
    # 为协议封装和 Token 估算误差预留的上下文比例；工具 Schema 另行计入输入。
    safety_ratio: Ratio = 0.05
    # 官方工具输出落盘阈值，按约四字符一个 Token 判断；文件读取另有原生分页规则。
    tool_result_tokens: PositiveInt = 4096
    # 工具历史清理时，最近保留多少条工具结果。
    tool_results_keep: PositiveInt = 3
    # 达到工作预算该比例时，开始成批清理较早的工具历史。
    tool_clear_ratio: Ratio = 0.72
    # 每次触发工具历史清理时至少腾出的预算比例，避免每步改动前缀破坏 KV Cache。
    tool_clear_min_ratio: Ratio = 0.15
    # 达到工作预算该比例时，触发滚动摘要。
    summary_trigger_ratio: Ratio = 0.85
    # 扣除当前系统提示词和工具 Schema 后，用剩余预算的该比例保留最近原始历史。
    summary_target_ratio: Ratio = 0.45

    @model_validator(mode="after")
    def validate_ratios(self) -> Self:
        """工具历史裁剪和摘要目标必须早于摘要触发阈值。"""
        if max(self.tool_clear_ratio, self.summary_target_ratio) >= self.summary_trigger_ratio:
            raise ValueError(
                "tool_clear_ratio 和 summary_target_ratio 必须小于 summary_trigger_ratio"
            )
        return self


@dataclass(frozen=True)
class AgentSettings(AgentSection):
    """Agent Harness 的统一模型、执行、上下文与视觉审核配置。"""

    # 允许 Tutor 直接调用的 MCP 工具白名单；留空表示 MCP 工具仅授予 Worker。
    tutor_mcp_tools: tuple[str, ...] = ()
    llm: ModelSettings = field(default_factory=ModelSettings)
    vision: VisionSettings = field(default_factory=VisionSettings)
    execution: ExecutionSettings = field(default_factory=ExecutionSettings)
    context: ContextSettings = field(default_factory=ContextSettings)

    @property
    def input_budget(self) -> int:
        """计算 Tutor、Explorer、Worker 共用的实际模型输入预算。"""
        return (
            int(self.context.context_window * (1 - self.context.safety_ratio))
            - self.llm.max_output_tokens
        )

    @model_validator(mode="after")
    def validate_context_budget(self) -> Self:
        """确保共享上下文窗口能够容纳输入预算和最大输出预算。"""
        if self.input_budget <= 0:
            raise ValueError("上下文窗口不足以容纳最大输出 Token，请调大 context_window 或调低 max_output_tokens")

        return self


@dataclass(frozen=True)
class SearchSettings:
    """联网搜索配置；当前仅使用 Tavily。"""

    api_key: str  # Tavily API Key；留空时禁用联网搜索。
    max_results: int  # 单次搜索最多返回的结果数。


@dataclass(frozen=True)
class ChatSettings:
    """Chat 附件限制。"""

    max_attachment_bytes: int  # 单个附件最大字节数。
    max_extract_chars: int  # 文档提取文本最大字符数。
    max_attachments_per_message: int  # 单条消息允许关联的附件数量上限。


@dataclass(frozen=True)
class LoggingSettings:
    """Loguru 日志级别与文件轮转配置。"""

    level: str  # 日志级别。
    rotation: str  # 日志文件轮转规则。
    retention: str  # 日志保留周期。


@dataclass(frozen=True)
class AppSettings:
    """应用全量只读配置快照。"""

    app_name: str
    host: str
    port: int
    db_url: str
    db_echo: bool
    db_pool_size: int
    db_max_overflow: int
    db_pool_recycle: int
    jwt_secret: str
    jwt_algorithm: str
    jwt_expire_days: int
    workspace_dir: Path
    chat_workspace_dir: Path
    memory_dir: Path
    skills_dir: Path
    logs_dir: Path
    knowledge_base_dir: Path
    logging: LoggingSettings
    agent: AgentSettings
    search: SearchSettings
    chat: ChatSettings


def load_settings() -> AppSettings:
    """从 config.yaml 构建强类型、不可变配置对象。"""
    try:
        agent = TypeAdapter(AgentSettings).validate_python(get_cfg("agent", {}))
    except ValidationError as exc:
        errors = [
            "agent." + ".".join(map(str, error["loc"])) + ": " + error["msg"]
            for error in exc.errors(include_input=False)
        ]
        raise ValueError("；".join(errors)) from None

    workspace_root = (SERVER_DIR / str(get_cfg("paths.workspace", "workspace"))).resolve()
    skills_dir = (SERVER_DIR / str(get_cfg("paths.skills", ".agents/skills"))).resolve()
    logs_dir = (SERVER_DIR / str(get_cfg("paths.logs", "logs"))).resolve()
    knowledge_base_dir = (
        SERVER_DIR / str(get_cfg("paths.knowledge_base", "knowledge_base"))
    ).resolve()

    return AppSettings(
        app_name=str(get_cfg("app.name", "Mentorly")),
        host=str(get_cfg("app.host", "127.0.0.1")),
        port=int(get_cfg("app.port", 9999)),
        db_url=str(get_cfg("database.url", "")),
        db_echo=bool(get_cfg("database.echo", False)),
        db_pool_size=int(get_cfg("database.pool_size", 20)),
        db_max_overflow=int(get_cfg("database.max_overflow", 30)),
        db_pool_recycle=int(get_cfg("database.pool_recycle", 1800)),
        jwt_secret=str(get_cfg("jwt.secret_key", "")),
        jwt_algorithm=str(get_cfg("jwt.algorithm", "HS256")),
        jwt_expire_days=int(get_cfg("jwt.expire_days", 7)),
        workspace_dir=workspace_root,
        chat_workspace_dir=workspace_root / "chat",
        memory_dir=workspace_root / "memory",
        skills_dir=skills_dir,
        logs_dir=logs_dir,
        knowledge_base_dir=knowledge_base_dir,
        logging=LoggingSettings(
            level=str(get_cfg("logging.level", "INFO")).strip().upper() or "INFO",
            rotation=str(get_cfg("logging.rotation", "00:00")).strip() or "00:00",
            retention=str(get_cfg("logging.retention", "7 days")).strip() or "7 days",
        ),
        agent=agent,
        search=SearchSettings(
            api_key=str(get_cfg("search.api_key", "")).strip(),
            max_results=max(1, min(10, int(get_cfg("search.max_results", 5)))),
        ),
        chat=ChatSettings(
            max_attachment_bytes=max(
                1024, int(get_cfg("attachments.max_bytes", 10 * 1024 * 1024))
            ),
            max_extract_chars=max(
                1000, int(get_cfg("attachments.max_extract_chars", 24000))
            ),
            max_attachments_per_message=max(
                1, int(get_cfg("attachments.max_per_message", 5))
            ),
        ),
    )


settings = load_settings()
