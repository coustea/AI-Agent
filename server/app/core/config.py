"""集中配置加载模块：模型参数与 Agent 运行策略分离。"""

from __future__ import annotations

import copy
import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal, Self
from urllib.parse import urlsplit

import yaml
from pydantic import (
    AfterValidator,
    AliasChoices,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    model_validator,
)

# server/app/core/config.py -> parents[2] == server/
SERVER_DIR = Path(__file__).resolve().parents[2]
CONFIG_FILE = SERVER_DIR / "config.yaml"
_RAW: dict[str, Any] = (
    yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8")) or {}
    if CONFIG_FILE.exists()
    else {}
)


def _set_nested(root: dict[str, Any], path: str, value: Any) -> None:
    """按点号路径写入嵌套字典，缺少中间节点时自动创建。"""
    current = root
    keys = path.split(".")
    for key in keys[:-1]:
        node = current.get(key)
        if not isinstance(node, dict):
            node = {}
            current[key] = node
        current = node
    current[keys[-1]] = value


def _apply_env_overrides(raw: dict[str, Any]) -> dict[str, Any]:
    """用 MENTORLY_* 环境变量覆写敏感配置项，避免生产部署将密钥硬编码进文件。"""
    merged = copy.deepcopy(raw)
    mapping = {
        "MENTORLY_DB_URL": "database.url",
        "MENTORLY_REDIS_URL": "redis.url",
        "MENTORLY_JWT_SECRET": "jwt.secret_key",
        "MENTORLY_MODEL_GATE_API_KEY": "agent.llm.api_key",
        "MENTORLY_EMBEDDING_API_KEY": "agent.embedding.api_key",
        "MENTORLY_SEARCH_API_KEY": "search.api_key",
    }
    for env_key, cfg_path in mapping.items():
        if (val := os.environ.get(env_key)) is not None and val.strip():
            _set_nested(merged, cfg_path, val.strip())
    # 逗号分隔的允许跨域源白名单，非空时覆写 security.cors_origins。
    if (origins := os.environ.get("MENTORLY_CORS_ORIGINS")) is not None and origins.strip():
        parsed = [item.strip() for item in origins.split(",") if item.strip()]
        if parsed:
            _set_nested(merged, "security.cors_origins", parsed)
    return merged


PositiveInt = Annotated[int, Field(strict=True, gt=0)]
NonNegativeInt = Annotated[int, Field(strict=True, ge=0)]
Seconds = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]
Ratio = Annotated[float, Field(strict=True, gt=0, lt=1)]
Temperature = Annotated[float, Field(strict=True, ge=0, le=2, allow_inf_nan=False)]
TopP = Annotated[float, Field(strict=True, ge=0, le=1, allow_inf_nan=False)]
ReasoningEffort = Literal["minimal", "low", "medium", "high", "xhigh", "max"]

# extra_body 禁止覆盖由 Harness 独占管理的协议字段，防止破坏消息、工具或双预算冲突。
PROTECTED_EXTRA_BODY_KEYS = frozenset({
    "model",
    "messages",
    "tools",
    "tool_choice",
    "stream",
    "stream_options",
    "reasoning_effort",
    "max_tokens",
    "max_completion_tokens",
})

def validate_model_base_url(value: str) -> str:
    """拒绝完整聊天端点，避免 SDK 重复追加请求路径。"""
    if urlsplit(value).path.rstrip("/").endswith("/chat/completions"):
        raise ValueError(
            "base_url 必须填写 API 基础地址，不能包含 /chat/completions；"
            "SDK 会自动追加该路径（例如填写 https://api.example.com/v1）"
        )
    return value


ModelBaseUrl = Annotated[str, AfterValidator(validate_model_base_url)]


class StrictSection:
    """严格配置段基类：拒绝未声明字段，避免拼写错误静默失效。"""

    __pydantic_config__ = ConfigDict(extra="forbid", str_strip_whitespace=True, populate_by_name=True)


@dataclass(frozen=True)
class BaseModelEndpointSettings(StrictSection):
    """主模型与视觉模型共用的 OpenAI 兼容端点连接与生成参数基类。"""

    # 启动默认模型；运行时可经 /api/v1/models/select 切换后续运行的进程当前模型。
    model: str = ""
    # 默认生成温度；留空时使用供应商默认值。
    temperature: Temperature | None = None
    # 核采样概率上限；留空时使用供应商默认值。
    top_p: TopP | None = None
    # 推理思考强度；按供应商协议映射到对应字段，留空则不显式指定强度。
    reasoning_effort: ReasoningEffort | None = None
    # HTTP 各阶段与相邻流式分片的等待上限（秒），不是整次生成的总时限。
    timeout: Seconds = 300.0
    # 可选随机种子；仅显式配置时发送。
    seed: NonNegativeInt | None = None
    # 可选自定义网关扩展请求体；在协议编译最后一步递归深度合并，禁止覆写受保护协议字段。
    extra_body: dict[str, Any] = field(default_factory=dict)

    @property
    def enabled(self) -> bool:
        """判断当前模型端点是否已完整配置启用。"""
        return bool(self.model)

    @model_validator(mode="after")
    def validate_endpoint(self) -> Self:
        """校验连接完整性、extra_body 边界以及跨厂商必然冲突的死配置。"""
        # 拒绝在 extra_body 中覆写由 Harness 独占管理的字段，防止双预算或破坏工具协议。
        forbidden = sorted(PROTECTED_EXTRA_BODY_KEYS.intersection(self.extra_body))
        if forbidden:
            raise ValueError(
                f"extra_body 禁止覆写受保护协议字段：{', '.join(forbidden)}"
            )

        return self


@dataclass(frozen=True)
class ModelSettings(BaseModelEndpointSettings):
    """主对话、摘要与视觉审核共用的模型连接、生成与统一重试参数。"""

    base_url: ModelBaseUrl = ""
    api_key: str = field(default="", repr=False)

    @property
    def source_id(self) -> str:
        """标识模型与网关，限制历史推理内容的复用范围。"""
        return hashlib.sha256(f"{self.base_url.rstrip('/')}:{self.model}".encode()).hexdigest()

    @model_validator(mode="after")
    def validate_connection(self) -> Self:
        """启用模型时要求配置网关地址与凭据。"""
        if self.model and not (self.base_url and self.api_key):
            raise ValueError("模型必须完整配置 base_url、api_key 和 model")
        return self

    # 模型层统一重试次数（额外重试，总尝试数 = 1 + max_retries）；主对话、摘要与视觉共用，0 表示关闭。
    max_retries: NonNegativeInt = 8
    # 主对话默认生成温度。
    temperature: Temperature | None = 0.2


@dataclass(frozen=True)
class VisionSettings(BaseModelEndpointSettings):
    """独立视觉审核模型配置，复用与主模型相同的跨厂商协议适配层。"""

    # 视觉审核默认关闭思考，避免推理链耗尽输出上限或拖慢审图。
    enable_thinking: bool = False
    # 视觉描述与图片审核共用的生成温度。
    temperature: Temperature | None = 1.0
    # 核采样概率上限；留空时使用供应商默认值。
    top_p: TopP | None = 0.95
    # 单次视觉请求超时（秒）。
    timeout: Seconds = 120.0
    # 当前进程允许同时执行的视觉请求数。
    max_concurrency: PositiveInt = 3

    @model_validator(mode="after")
    def validate_vision_thinking(self) -> Self:
        """关闭视觉思考时拒绝配置 reasoning_effort，杜绝静默失效参数。"""
        if self.model and not self.enable_thinking and self.reasoning_effort is not None:
            raise ValueError(
                "agent.vision.enable_thinking 为 false 时不能配置 reasoning_effort；"
                "如需控制视觉思考强度，请先将 enable_thinking 设为 true"
            )
        return self


@dataclass(frozen=True)
class EmbeddingSettings(StrictSection):
    """可选 OpenAI 兼容向量模型配置；留空时知识库自动降级为纯 FTS5 词法检索。"""

    # 向量服务 OpenAI 兼容基础地址，不含 /embeddings 后缀。
    base_url: ModelBaseUrl = ""
    # 向量服务凭据，仅保存在后端。
    api_key: str = field(default="", repr=False)
    # 向量模型 ID；与 base_url、api_key 同时填写时启用语义召回。
    model: str = ""
    # 可选输出维度；留空时使用模型默认维度。
    dimensions: PositiveInt | None = None
    # 单次向量化 HTTP 请求超时（秒）。
    timeout: Seconds = 60.0
    # 单批向量化的最大片段数量。
    batch_size: PositiveInt = 32

    @property
    def enabled(self) -> bool:
        """判断是否已启用向量检索能力。"""
        return bool(self.base_url and self.api_key and self.model)

    @model_validator(mode="after")
    def validate_connection(self) -> Self:
        """向量模型连接信息必须全部填写或全部留空。"""
        connection = (self.base_url, self.api_key, self.model)
        if any(connection) and not all(connection):
            raise ValueError("向量模型必须完整配置 base_url、api_key 和 model")
        return self


@dataclass(frozen=True)
class ExecutionSettings(StrictSection):
    """Agent 执行边界：调用次数、并发与超时。"""

    # 主 Agent 单轮运行允许发起的模型调用次数上限。
    max_model_calls: PositiveInt = 200
    # 子 Agent（Explorer/Worker）单次委派允许发起的模型调用次数上限。
    subagent_max_model_calls: PositiveInt = 40
    # 单轮图执行中允许同时运行的工具/子任务并发上限。
    max_concurrency: PositiveInt = 6
    # 单次本地 Shell 命令的默认超时及 execute 可指定上限（秒）。
    shell_timeout: PositiveInt = 7200


# 输入预算由 ModelGate 按模型规格与 token.safety_ratio 统一计算，Mentorly 不再保留本地安全比例。

@dataclass(frozen=True)
class ContextSettings(StrictSection):
    """Tutor、Explorer、Worker 共用的上下文容量与历史压缩策略。"""

    # 输入预算达到该比例时触发上下文压缩（先清旧工具历史，仍超限则触发滚动摘要）。
    summary_trigger_ratio: Ratio = 0.80
    # 清理旧工具历史时，最近保留多少条工具结果。
    tool_results_keep: PositiveInt = 3
    # 跨轮快照额外保留的最近历史用户图片张数；当前真实用户提问图片始终优先保留。
    image_history_keep: NonNegativeInt = 2


@dataclass(frozen=True)
class MCPSettings(StrictSection):
    """MCP 工具的角色授权规则（默认拒绝）、加载数量与 Schema 总字节上限。"""

    # 角色 -> 授权模式（"*"、"server/*"、"server/tool"）；未列出的角色拒绝全部 MCP 工具。
    allow: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # 单次模型请求内最多可见的 MCP 工具数。
    max_loaded: PositiveInt = 6
    # 已加载 MCP 工具的近似字节预算上限（仅计描述 + inputSchema，不含最终请求包装与元数据）。
    max_schema_bytes: PositiveInt = 32768

    def allow_for(self, role: str) -> frozenset[str]:
        """取角色的授权规则；未配置即空集（默认拒绝）。"""
        return frozenset(self.allow.get(role, ()))


@dataclass(frozen=True)
class AgentSettings(StrictSection):
    """Agent Harness 的统一模型、执行、上下文、视觉与向量检索配置。"""

    llm: ModelSettings = field(default_factory=ModelSettings)
    mcp: MCPSettings = field(default_factory=MCPSettings)
    vision: VisionSettings = field(default_factory=VisionSettings)
    embedding: EmbeddingSettings = field(default_factory=EmbeddingSettings)
    execution: ExecutionSettings = field(default_factory=ExecutionSettings)
    context: ContextSettings = field(default_factory=ContextSettings)



@dataclass(frozen=True)
class SearchSettings(StrictSection):
    """联网搜索配置；当前仅使用 Tavily。"""

    api_key: str = field(default="", repr=False)
    max_results: Annotated[int, Field(strict=True, ge=1, le=10)] = 5


@dataclass(frozen=True)
class ChatSettings(StrictSection):
    """Chat 附件限制。"""

    max_attachment_bytes: Annotated[
        int,
        Field(
            strict=True,
            ge=1024,
            validation_alias=AliasChoices("max_attachment_bytes", "max_bytes"),
        ),
    ] = 10 * 1024 * 1024
    max_extract_chars: Annotated[int, Field(strict=True, ge=1000)] = 24000
    max_attachments_per_message: Annotated[
        int,
        Field(
            strict=True,
            ge=1,
            validation_alias=AliasChoices("max_attachments_per_message", "max_per_message"),
        ),
    ] = 5


@dataclass(frozen=True)
class LoggingSettings(StrictSection):
    """Loguru 日志级别与文件轮转配置。"""

    level: Annotated[str, Field(min_length=1)] = "INFO"
    rotation: Annotated[str, Field(min_length=1)] = "00:00"
    retention: Annotated[str, Field(min_length=1)] = "7 days"

    @model_validator(mode="after")
    def normalize_level(self) -> Self:
        """统一规范日志级别为大写。"""
        object.__setattr__(self, "level", self.level.upper())
        return self


_DEFAULT_CORS_ORIGINS = ("http://localhost:5173", "http://127.0.0.1:5173")


@dataclass(frozen=True)
class SecuritySettings(StrictSection):
    """跨域访问白名单配置。"""

    # 允许跨域访问的浏览器源白名单；留空时自动回退到本地开发源。
    cors_origins: tuple[str, ...] = _DEFAULT_CORS_ORIGINS

    @model_validator(mode="after")
    def normalize_origins(self) -> Self:
        """过滤空白源地址，若配置为空列表则回退到默认本地开发源。"""
        cleaned = tuple(item.strip() for item in self.cors_origins if item.strip())
        if not cleaned:
            object.__setattr__(self, "cors_origins", _DEFAULT_CORS_ORIGINS)
        elif cleaned != self.cors_origins:
            object.__setattr__(self, "cors_origins", cleaned)
        return self


@dataclass(frozen=True)
class RedisSettings(StrictSection):
    """Redis 运行态事件流与工作记忆断点配置。"""

    # Redis 连接 URL；生产环境可通过 MENTORLY_REDIS_URL 覆写。
    url: Annotated[str, Field(min_length=1)] = "redis://127.0.0.1:6379/0"
    # 运行结束后事件流在 Redis 中的保留秒数（默认 24 小时）。
    event_ttl_seconds: PositiveInt = 86400
    # 运行中断点工作记忆在 Redis 中的保留秒数（默认 7 天）。
    checkpoint_ttl_seconds: PositiveInt = 604800


@dataclass(frozen=True)
class MaintenanceSettings(StrictSection):
    """后台已软删除会话资源的定期清理策略。"""

    # 已软删除会话及其磁盘工作区物理回收前的保留天数。
    deleted_conversation_retention_days: PositiveInt = 30
    # 后台清理协程的周期触发间隔（小时）。
    cleanup_interval_hours: PositiveInt = 6


@dataclass(frozen=True)
class AppSectionSettings(StrictSection):
    """HTTP 应用基础信息与监听地址。"""

    name: Annotated[str, Field(min_length=1)] = "Mentorly"
    host: Annotated[str, Field(min_length=1)] = "127.0.0.1"
    port: Annotated[int, Field(strict=True, ge=1, le=65535)] = 9999


@dataclass(frozen=True)
class DatabaseSettings(StrictSection):
    """异步数据库连接与连接池配置。"""

    url: str = ""
    echo: bool = False
    pool_size: PositiveInt = 20
    max_overflow: NonNegativeInt = 30
    pool_recycle: PositiveInt = 1800


@dataclass(frozen=True)
class JwtSettings(StrictSection):
    """JWT 令牌签名与有效期配置。"""

    secret_key: str = ""
    algorithm: Annotated[str, Field(min_length=1)] = "HS256"
    expire_days: PositiveInt = 7


@dataclass(frozen=True)
class PathsSettings(StrictSection):
    """工作区、技能、日志与公共知识库根目录路径。"""

    workspace: Annotated[str, Field(min_length=1)] = "workspace"
    skills: Annotated[str, Field(min_length=1)] = ".agents/skills"
    logs: Annotated[str, Field(min_length=1)] = "logs"
    knowledge_base: Annotated[str, Field(min_length=1)] = "knowledge_base"


@dataclass(frozen=True)
class RootConfigSettings(StrictSection):
    """config.yaml 顶层严格契约：拦截顶层及任意子段未声明字段与拼写错误。"""

    app: AppSectionSettings = field(default_factory=AppSectionSettings)
    database: DatabaseSettings = field(default_factory=DatabaseSettings)
    redis: RedisSettings = field(default_factory=RedisSettings)
    jwt: JwtSettings = field(default_factory=JwtSettings)
    security: SecuritySettings = field(default_factory=SecuritySettings)
    agent: AgentSettings = field(default_factory=AgentSettings)
    search: SearchSettings = field(default_factory=SearchSettings)
    paths: PathsSettings = field(default_factory=PathsSettings)
    logging: LoggingSettings = field(default_factory=LoggingSettings)
    attachments: ChatSettings = field(default_factory=ChatSettings)
    maintenance: MaintenanceSettings = field(default_factory=MaintenanceSettings)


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
    chat_workspace_dir: Path
    memory_dir: Path
    personal_kb_dir: Path
    skills_dir: Path
    logs_dir: Path
    knowledge_base_dir: Path
    logging: LoggingSettings
    agent: AgentSettings
    search: SearchSettings
    chat: ChatSettings
    security: SecuritySettings = field(default_factory=SecuritySettings)
    redis: RedisSettings = field(default_factory=RedisSettings)
    maintenance: MaintenanceSettings = field(default_factory=MaintenanceSettings)


def _validate_root(raw: Any) -> RootConfigSettings:
    """使用 Pydantic TypeAdapter 对整份 config.yaml 执行严格全量校验。"""
    try:
        return TypeAdapter(RootConfigSettings).validate_python(raw or {})
    except ValidationError as exc:
        errors = [
            (".".join(map(str, error["loc"])) or "config") + ": " + error["msg"]
            for error in exc.errors(include_input=False)
        ]
        raise ValueError("；".join(errors)) from None


def load_settings(raw: dict[str, Any] | None = None) -> AppSettings:
    """从 config.yaml 与环境变量构建强类型、不可变配置对象。"""
    source = _apply_env_overrides(_RAW if raw is None else raw)
    root = _validate_root(source)

    workspace_root = (SERVER_DIR / root.paths.workspace).resolve()
    skills_dir = (SERVER_DIR / root.paths.skills).resolve()
    logs_dir = (SERVER_DIR / root.paths.logs).resolve()
    knowledge_base_dir = (SERVER_DIR / root.paths.knowledge_base).resolve()

    return AppSettings(
        app_name=root.app.name,
        host=root.app.host,
        port=root.app.port,
        db_url=root.database.url,
        db_echo=root.database.echo,
        db_pool_size=root.database.pool_size,
        db_max_overflow=root.database.max_overflow,
        db_pool_recycle=root.database.pool_recycle,
        jwt_secret=root.jwt.secret_key,
        jwt_algorithm=root.jwt.algorithm,
        jwt_expire_days=root.jwt.expire_days,
        chat_workspace_dir=workspace_root / "chat",
        memory_dir=workspace_root / "memory",
        personal_kb_dir=workspace_root / "knowledge",
        skills_dir=skills_dir,
        logs_dir=logs_dir,
        knowledge_base_dir=knowledge_base_dir,
        logging=root.logging,
        agent=root.agent,
        search=root.search,
        chat=root.attachments,
        security=root.security,
        redis=root.redis,
        maintenance=root.maintenance,
    )


settings = load_settings()
