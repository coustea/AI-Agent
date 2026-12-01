"""集中配置加载模块，仅从 server/config.yaml 读取配置。"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Self

import yaml
from pydantic import ConfigDict, Field, StringConstraints, TypeAdapter, ValidationError, model_validator

SERVER_DIR = Path(__file__).resolve().parents[1]
CONFIG_FILE = SERVER_DIR / "config.yaml"
_RAW: dict[str, Any] = (
    yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8")) or {} if CONFIG_FILE.exists() else {}
)


def get_cfg(path: str, default: Any = None) -> Any:
    """按点号路径读取配置值，缺失时返回默认值。"""
    cur: Any = _RAW
    for key in path.split("."):
        if isinstance(cur, dict) and key in cur:
            cur = cur[key]
        else:
            return default
    return cur


# Agent 配置按 YAML 原有类型检查，字段拼错或越界时在启动阶段定位。
PositiveInt = Annotated[int, Field(strict=True, gt=0)]
RetryCount = Annotated[int, Field(strict=True, ge=0)]
Seconds = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]
Ratio = Annotated[float, Field(strict=True, gt=0, lt=1)]
EnvName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]


class AgentSection:
    """拒绝 Agent 分组中未声明的键，避免拼写错误静默失效。"""

    __pydantic_config__ = ConfigDict(extra="forbid", str_strip_whitespace=True)


@dataclass(frozen=True)
class EndpointSettings(AgentSection):
    """文本和视觉模型都通过开发者指定的端点与模型名建立连接。"""

    base_url: str = ""
    api_key: str = field(default="", repr=False)
    model: str = ""
    max_retries: RetryCount = 1
    timeout: Seconds = 60

    @model_validator(mode="after")
    def validate_connection(self) -> Self:
        """校验连接三项全部填写或全部留空。"""
        values = (self.base_url, self.api_key, self.model)
        if any(values) and not all(values):
            raise ValueError("必须完整配置 base_url、api_key 和 model")
        return self


@dataclass(frozen=True)
class ModelSettings(EndpointSettings):
    """声明文本模型连接、实际请求字段和本轮思考的附加参数。"""

    context_window: Annotated[int, Field(strict=True, ge=0)] = 0
    max_tokens: PositiveInt | None = None
    max_completion_tokens: PositiveInt | None = None
    connect_timeout: Seconds = 10
    read_timeout: Seconds = 120
    stream_chunk_timeout: Seconds = 120
    stream_usage: bool = False
    extra_body: dict[str, Any] = field(default_factory=dict)
    thinking_extra_body: dict[str, Any] = field(default_factory=dict)

    @property
    def max_output_tokens(self) -> int:
        """返回两个互斥请求字段中选定的输出预算。"""
        return self.max_tokens or self.max_completion_tokens or 0

    @property
    def source_id(self) -> str:
        """标记端点与模型，防止工具续写混入其他模型的思考。"""
        return hashlib.sha256(f"{self.base_url.rstrip('/')}:{self.model}".encode()).hexdigest()

    @model_validator(mode="after")
    def validate_request(self) -> Self:
        """检查输出预算与附加参数，保护 Agent 管理的消息及工具字段。"""
        if self.max_tokens is not None and self.max_completion_tokens is not None:
            raise ValueError("max_tokens 和 max_completion_tokens 只能填写一个")
        if self.model and not 0 < self.max_output_tokens < int(self.context_window * 0.95):
            raise ValueError("必须配置 context_window 和一个输出上限，并为模型输入保留空间")
        reserved = {"model", "messages", "tools", "tool_choice", "parallel_tool_calls", "functions",
                    "function_call", "stream", "stream_options", "max_tokens", "max_completion_tokens",
                    "extra_body", "api_key", "base_url"}
        if reserved.intersection(self.extra_body) or reserved.intersection(self.thinking_extra_body):
            raise ValueError("额外参数不能覆盖模型、消息、工具、流式开关或输出预算")
        return self


@dataclass(frozen=True)
class VisionSettings(EndpointSettings):
    """视觉模型的输出与审核并发限制。"""

    max_tokens: PositiveInt = 2048
    max_concurrency: PositiveInt = 2


@dataclass(frozen=True)
class ExecutionSettings(AgentSection):
    """单轮 Agent 执行和 Shell 的资源限制。"""

    max_steps: PositiveInt = 40
    max_concurrency: PositiveInt = 3
    run_timeout: Seconds = 14400
    shell_timeout: PositiveInt = 7200
    shell_env_passthrough: list[EnvName] = field(default_factory=list)


@dataclass(frozen=True)
class ContextSettings(AgentSection):
    """控制 Agent 工作预算以及工具裁剪、摘要的触发时机。"""

    working_tokens: PositiveInt = 65536
    explorer_working_tokens: PositiveInt = 32768
    explorer_max_output_tokens: PositiveInt = 4096
    tool_results_keep: PositiveInt = 4
    tool_clear_ratio: Ratio = 0.65
    summary_trigger_ratio: Ratio = 0.85
    summary_target_ratio: Ratio = 0.45
    summary_max_output_tokens: PositiveInt = 4096

    @model_validator(mode="after")
    def validate_ratios(self) -> Self:
        """确保工具裁剪阈值和摘要目标均低于摘要触发阈值。"""
        if max(self.tool_clear_ratio, self.summary_target_ratio) >= self.summary_trigger_ratio:
            raise ValueError("tool_clear_ratio、summary_target_ratio 必须小于 summary_trigger_ratio")
        return self


@dataclass(frozen=True)
class AgentSettings(AgentSection):
    """按模型、执行与上下文三个职责组织 Agent 配置。"""

    llm: ModelSettings = field(default_factory=ModelSettings)
    vision: VisionSettings = field(default_factory=VisionSettings)
    execution: ExecutionSettings = field(default_factory=ExecutionSettings)
    context: ContextSettings = field(default_factory=ContextSettings)


@dataclass(frozen=True)
class SearchSettings:
    """联网搜索配置。"""

    provider: str
    api_key: str
    max_results: int


@dataclass(frozen=True)
class ChatSettings:
    """Chat 运行控制与附件限制配置。"""

    heartbeat_seconds: float
    max_attachment_bytes: int
    max_extract_chars: int
    max_attachments_per_message: int


@dataclass(frozen=True)
class LoggingSettings:
    """Loguru 日志级别与文件轮转配置。"""

    level: str
    rotation: str
    retention: str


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
    db_pool_timeout: int
    jwt_secret: str
    jwt_algorithm: str
    jwt_expire_days: int
    workspace_dir: Path
    chat_workspace_dir: Path
    memory_dir: Path
    skills_dir: Path
    logs_dir: Path
    logging: LoggingSettings
    agent: AgentSettings
    search: SearchSettings
    chat: ChatSettings


def load_settings() -> AppSettings:
    """从 config.yaml 构建强类型配置对象。"""
    try:
        agent = TypeAdapter(AgentSettings).validate_python(get_cfg("agent", {}))
    except ValidationError as exc:
        # Pydantic 的默认错误包含整个输入；日志只允许出现字段路径与原因。
        errors = ["agent." + ".".join(map(str, err["loc"])) + ": " + err["msg"]
                  for err in exc.errors(include_input=False)]
        raise ValueError("；".join(errors)) from None
    workspace_root = (SERVER_DIR / str(get_cfg("paths.workspace", "workspace"))).resolve()
    skills_dir = (SERVER_DIR / str(get_cfg("paths.skills", ".agents/skills"))).resolve()
    logs_dir = (SERVER_DIR / str(get_cfg("paths.logs", "logs"))).resolve()
    return AppSettings(
        app_name=str(get_cfg("app.name", "Mentorly")),
        host=str(get_cfg("app.host", "127.0.0.1")),
        port=int(get_cfg("app.port", 9999)),
        db_url=str(get_cfg("database.url", "")),
        db_echo=bool(get_cfg("database.echo", False)),
        db_pool_size=int(get_cfg("database.pool_size", 20)),
        db_max_overflow=int(get_cfg("database.max_overflow", 30)),
        db_pool_recycle=int(get_cfg("database.pool_recycle", 1800)),
        db_pool_timeout=int(get_cfg("database.pool_timeout", 30)),
        jwt_secret=str(get_cfg("jwt.secret_key", "")),
        jwt_algorithm=str(get_cfg("jwt.algorithm", "HS256")),
        jwt_expire_days=int(get_cfg("jwt.expire_days", 7)),
        workspace_dir=workspace_root,
        chat_workspace_dir=workspace_root / "chat",
        memory_dir=workspace_root / "memory",
        skills_dir=skills_dir,
        logs_dir=logs_dir,
        logging=LoggingSettings(
            level=str(get_cfg("logging.level", "INFO")).strip().upper() or "INFO",
            rotation=str(get_cfg("logging.rotation", "00:00")).strip() or "00:00",
            retention=str(get_cfg("logging.retention", "7 days")).strip() or "7 days",
        ),
        agent=agent,
        search=SearchSettings(
            provider=str(get_cfg("search.provider", "tavily")).strip().lower(),
            api_key=str(get_cfg("search.api_key", "")).strip(),
            max_results=max(1, min(10, int(get_cfg("search.max_results", 5)))),
        ),
        chat=ChatSettings(
            heartbeat_seconds=max(5.0, float(get_cfg("chat.heartbeat_seconds", 15))),
            max_attachment_bytes=max(1024, int(get_cfg("attachments.max_bytes", 10 * 1024 * 1024))),
            max_extract_chars=max(1000, int(get_cfg("attachments.max_extract_chars", 24000))),
            max_attachments_per_message=max(1, int(get_cfg("attachments.max_per_message", 5))),
        ),
    )


settings = load_settings()
