"""集中配置加载模块：模型参数与 Agent 运行策略分离。"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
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
        "MENTORLY_LLM_API_KEY": "agent.llm.api_key",
        "MENTORLY_VISION_API_KEY": "agent.vision.api_key",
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
ModelProvider = Literal[
    "nvidia",
    "deepseek",
    "minimax",
    "openai",
    "dashscope",
    "llamacpp",
    "openai_compatible",
]
ReasoningEffort = Literal["minimal", "low", "medium", "high", "xhigh", "max"]

# extra_body 禁止覆盖由 Harness 独占管理的协议字段，防止破坏消息、工具或双预算冲突。
PROTECTED_EXTRA_BODY_KEYS = frozenset({
    "model",
    "messages",
    "tools",
    "tool_choice",
    "stream",
    "stream_options",
    "max_tokens",
    "max_completion_tokens",
})

_OPENAI_O_SERIES_RE = re.compile(r"^o[134](?:[-.]|$)")
_OPENAI_GPT5_RE = re.compile(r"^gpt-5(?:[-.]|$)")


def is_openai_o_series(model: str) -> bool:
    """判断模型 ID 是否属于 OpenAI 纯推理 o 系列（o1/o3/o4）。"""
    return _OPENAI_O_SERIES_RE.match(model.strip().lower()) is not None


def is_openai_gpt5(model: str) -> bool:
    """判断模型 ID 是否属于 OpenAI 混合推理 GPT-5 系列。"""
    return _OPENAI_GPT5_RE.match(model.strip().lower()) is not None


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

    # 供应商协议方言：驱动输出上限字段、思考编码与采样兼容策略。
    provider: ModelProvider = "llamacpp"
    # OpenAI 兼容 API 基础地址，不含 /chat/completions，不允许前端覆盖。
    base_url: ModelBaseUrl = ""
    # 服务端保存的供应商凭据，不允许返回给前端。
    api_key: str = field(default="", repr=False)
    # 服务端固定使用的模型 ID，不允许用户逐轮切换。
    model: str = ""
    # 默认生成温度；留空时使用供应商默认值。
    temperature: Temperature | None = None
    # 核采样概率上限；留空时使用供应商默认值。
    top_p: TopP | None = None
    # 推理思考强度；按供应商协议映射到对应字段，留空则不显式指定强度。
    reasoning_effort: ReasoningEffort | None = None
    # 单次模型响应允许生成的最大 Token 数，按供应商协议映射为 max_tokens 或 max_completion_tokens。
    max_output_tokens: PositiveInt = 8192
    # HTTP 各阶段与相邻流式分片的等待上限（秒），不是整次生成的总时限。
    timeout: Seconds = 300.0
    # 可选随机种子；仅显式配置时发送。
    seed: NonNegativeInt | None = None
    # 可选自定义网关扩展请求体；在协议编译最后一步递归深度合并，禁止覆写受保护协议字段。
    extra_body: dict[str, Any] = field(default_factory=dict)

    @property
    def enabled(self) -> bool:
        """判断当前模型端点是否已完整配置启用。"""
        return bool(self.base_url and self.api_key and self.model)

    @property
    def source_id(self) -> str:
        """生成模型来源标识，防止跨模型复用历史思考内容。"""
        source = f"{self.provider}:{self.base_url.rstrip('/')}:{self.model}"
        return hashlib.sha256(source.encode("utf-8")).hexdigest()

    def cache_key(self) -> str:
        """生成包含全部连接、采样与扩展参数的规范缓存键，确保任意参数变更命中独立客户端。"""
        payload = {
            "provider": self.provider,
            "base_url": self.base_url.rstrip("/"),
            "api_key": self.api_key,
            "model": self.model,
            "temperature": self.temperature,
            "top_p": self.top_p,
            "reasoning_effort": self.reasoning_effort,
            "max_output_tokens": self.max_output_tokens,
            "timeout": self.timeout,
            "seed": self.seed,
            "extra_body": self.extra_body,
        }
        return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))

    @model_validator(mode="after")
    def validate_endpoint(self) -> Self:
        """校验连接完整性、extra_body 边界以及跨厂商必然冲突的死配置。"""
        connection = (self.base_url, self.api_key, self.model)
        if any(connection) and not all(connection):
            raise ValueError("模型必须完整配置 base_url、api_key 和 model")

        # 拒绝在 extra_body 中覆写由 Harness 独占管理的字段，防止双预算或破坏工具协议。
        forbidden = sorted(PROTECTED_EXTRA_BODY_KEYS.intersection(self.extra_body))
        if forbidden:
            raise ValueError(
                f"extra_body 禁止覆写受保护协议字段：{', '.join(forbidden)}"
            )

        if not self.model:
            return self

        if self.provider == "openai":
            if is_openai_o_series(self.model):
                if self.temperature is not None or self.top_p is not None:
                    raise ValueError(
                        f"OpenAI o 系列推理模型（{self.model}）不支持 temperature / top_p，请移除这两个参数以避免请求 400"
                    )
            elif not is_openai_gpt5(self.model) and self.reasoning_effort is not None:
                raise ValueError(
                    f"OpenAI 非推理模型（{self.model}）不支持 reasoning_effort，请移除该参数以避免请求 400"
                )

        if self.provider == "minimax" and self.temperature is not None and self.temperature == 0:
            raise ValueError("MiniMax 官方 API 要求 temperature 大于 0，不能配置为 0")

        return self


@dataclass(frozen=True)
class ModelSettings(BaseModelEndpointSettings):
    """主对话、摘要与视觉审核共用的模型连接、生成与统一重试参数。"""

    # 模型层统一重试次数（额外重试，总尝试数 = 1 + max_retries）；主对话、摘要与视觉共用，0 表示关闭。
    max_retries: NonNegativeInt = 8
    # 主模型图片输入：true 强制原生多模态；false 强制纯文本；auto 读取 LangChain 模型画像，未知按纯文本。
    image_inputs: bool | Literal["auto"] = False
    # 主对话默认生成温度。
    temperature: Temperature | None = 0.2


@dataclass(frozen=True)
class VisionSettings(BaseModelEndpointSettings):
    """独立视觉审核模型配置，复用与主模型相同的跨厂商协议适配层。"""

    # 视觉模型默认协议方言。
    provider: ModelProvider = "openai"
    # 视觉审核默认关闭思考，避免推理链耗尽输出上限或拖慢审图。
    enable_thinking: bool = False
    # 视觉描述与图片审核共用的生成温度。
    temperature: Temperature | None = 1.0
    # 核采样概率上限；留空时使用供应商默认值。
    top_p: TopP | None = 0.95
    # 单次图片审核允许生成的最大 Token 数。
    max_output_tokens: PositiveInt = 4096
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


# 为协议封装和离线 Token 估算误差预留的内部安全比例，无需暴露到用户配置。
CONTEXT_SAFETY_RATIO = 0.05


@dataclass(frozen=True)
class ContextSettings(StrictSection):
    """Tutor、Explorer、Worker 共用的上下文容量与历史压缩策略。"""

    # 模型单次请求的总上下文容量；属于 Agent Harness 的输入预算管理。
    context_window: PositiveInt = 65536
    # 输入预算达到该比例时触发上下文压缩（先清旧工具历史，仍超限则触发滚动摘要）。
    summary_trigger_ratio: Ratio = 0.80
    # 清理旧工具历史时，最近保留多少条工具结果。
    tool_results_keep: PositiveInt = 3
    # 跨轮快照额外保留的最近历史用户图片张数；当前真实用户提问图片始终优先保留。
    image_history_keep: NonNegativeInt = 2


@dataclass(frozen=True)
class AgentSettings(StrictSection):
    """Agent Harness 的统一模型、执行、上下文、视觉与向量检索配置。"""

    tutor_mcp_tools: tuple[str, ...] = ()
    llm: ModelSettings = field(default_factory=ModelSettings)
    vision: VisionSettings = field(default_factory=VisionSettings)
    embedding: EmbeddingSettings = field(default_factory=EmbeddingSettings)
    execution: ExecutionSettings = field(default_factory=ExecutionSettings)
    context: ContextSettings = field(default_factory=ContextSettings)

    @property
    def input_budget(self) -> int:
        """计算 Tutor、Explorer、Worker 共用的实际模型输入预算。"""
        return (
            int(self.context.context_window * (1 - CONTEXT_SAFETY_RATIO))
            - self.llm.max_output_tokens
        )

    @model_validator(mode="after")
    def validate_context_budget(self) -> Self:
        """确保共享上下文窗口能够容纳输入预算和最大输出预算。"""
        if self.input_budget <= 0:
            raise ValueError("上下文窗口不足以容纳最大输出 Token，请调大 context_window 或调低 max_output_tokens")

        return self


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
