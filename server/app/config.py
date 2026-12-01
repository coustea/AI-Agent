"""集中配置加载模块：模型参数与 Agent 运行策略分离。"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal, Self

import yaml
from pydantic import ConfigDict, Field, StringConstraints, TypeAdapter, ValidationError, model_validator

SERVER_DIR = Path(__file__).resolve().parents[1]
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
EnvName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]
ModelProvider = Literal["spark", "deepseek", "llamacpp"]


class AgentSection:
    """Agent 配置拒绝未声明字段，避免拼写错误静默失效。"""

    __pydantic_config__ = ConfigDict(extra="forbid", str_strip_whitespace=True)


@dataclass(frozen=True)
class ModelSettings(AgentSection):
    """主对话模型连接与模型自身限制；思考开关由每轮请求决定。"""

    provider: ModelProvider = "llamacpp"
    base_url: str = ""
    api_key: str = field(default="", repr=False)
    model: str = ""
    temperature: Temperature = 0.2
    context_window: PositiveInt = 65536
    max_output_tokens: PositiveInt = 8192
    request_timeout: Seconds = 120
    total_timeout: Seconds = 900
    stream_chunk_timeout: Seconds = 120

    @property
    def source_id(self) -> str:
        """生成模型来源标识，防止跨模型复用历史思考内容。"""
        source = f"{self.provider}:{self.base_url.rstrip('/')}:{self.model}"
        return hashlib.sha256(source.encode("utf-8")).hexdigest()

    @model_validator(mode="after")
    def validate_model(self) -> Self:
        """校验连接完整性、供应商与模型名称是否匹配，以及上下文预算。"""
        connection = (self.base_url, self.api_key, self.model)
        if any(connection) and not all(connection):
            raise ValueError("主模型必须完整配置 base_url、api_key 和 model")
        if self.model and self.max_output_tokens >= self.context_window:
            raise ValueError("max_output_tokens 必须小于 context_window")

        model_name = self.model.lower()
        if self.provider == "spark" and not model_name.startswith("spark"):
            raise ValueError("provider=spark 时，model 应使用 Spark 模型名称，例如 spark-x")
        if self.provider == "deepseek" and not model_name.startswith("deepseek"):
            raise ValueError("provider=deepseek 时，model 应使用 DeepSeek 模型名称")
        return self


@dataclass(frozen=True)
class VisionSettings(AgentSection):
    """独立视觉模型连接与审核限制，不参与主模型思考模式切换。"""

    base_url: str = ""
    api_key: str = field(default="", repr=False)
    model: str = ""
    max_tokens: PositiveInt = 2048
    timeout: Seconds = 60
    max_retries: RetryCount = 1
    max_concurrency: PositiveInt = 2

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

    max_steps: PositiveInt = 200
    max_concurrency: PositiveInt = 3
    model_retries: RetryCount = 1
    run_timeout: Seconds = 14400
    shell_timeout: PositiveInt = 7200
    shell_env_passthrough: list[EnvName] = field(default_factory=list)


@dataclass(frozen=True)
class ContextSettings(AgentSection):
    """主 Agent、Explorer 与摘要模型的上下文预算及历史压缩策略。"""

    working_tokens: PositiveInt = 65536
    explorer_working_tokens: PositiveInt = 32768
    explorer_max_output_tokens: PositiveInt = 4096
    summary_max_output_tokens: PositiveInt = 4096
    tool_results_keep: PositiveInt = 3
    tool_clear_ratio: Ratio = 0.55
    summary_trigger_ratio: Ratio = 0.85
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
    """Agent 的模型、执行、上下文与视觉审核配置。"""

    llm: ModelSettings = field(default_factory=ModelSettings)
    vision: VisionSettings = field(default_factory=VisionSettings)
    execution: ExecutionSettings = field(default_factory=ExecutionSettings)
    context: ContextSettings = field(default_factory=ContextSettings)


@dataclass(frozen=True)
class SearchSettings:
    """联网搜索配置；当前仅使用 Tavily。"""

    api_key: str
    max_results: int


@dataclass(frozen=True)
class ChatSettings:
    """Chat 心跳与附件限制。"""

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
            api_key=str(get_cfg("search.api_key", "")).strip(),
            max_results=max(1, min(10, int(get_cfg("search.max_results", 5)))),
        ),
        chat=ChatSettings(
            heartbeat_seconds=max(5.0, float(get_cfg("chat.heartbeat_seconds", 15))),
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
