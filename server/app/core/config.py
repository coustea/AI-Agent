"""集中配置加载模块：模型参数与 Agent 运行策略分离。"""

from __future__ import annotations

import copy
import hashlib
import os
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


def _get_from(root: dict[str, Any], path: str, default: Any = None) -> Any:
    """按点号路径从指定配置字典读取值，缺失时返回默认值。"""
    current: Any = root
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
class EmbeddingSettings(AgentSection):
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
class ExecutionSettings(AgentSection):
    """Agent 执行边界：调用次数、并发、超时与统一模型重试策略。"""

    # 主 Agent 单轮运行允许发起的模型调用次数上限。
    max_model_calls: PositiveInt = 200
    # 子 Agent（Explorer/Worker）单次委派允许发起的模型调用次数上限。
    subagent_max_model_calls: PositiveInt = 40
    # 单轮图执行中允许同时运行的工具/子任务并发上限。
    max_concurrency: PositiveInt = 6
    # 模型临时网络/限流失败后的额外重试次数。
    model_retries: RetryCount = 3
    # 单次本地 Shell 命令的默认超时及 execute 可指定上限（秒）。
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


_DEFAULT_CORS_ORIGINS = ("http://localhost:5173", "http://127.0.0.1:5173")


@dataclass(frozen=True)
class SecuritySettings(AgentSection):
    """多用户接入安全、限流与用户级资源配额配置。"""

    # 允许跨域访问的浏览器源白名单；留空时自动回退到本地开发源。
    cors_origins: tuple[str, ...] = _DEFAULT_CORS_ORIGINS
    # 业务接口单用户（未登录按 IP）每分钟最大请求数。
    rate_limit_rpm: PositiveInt = 120
    # 认证接口（登录/注册）单 IP 每分钟最大请求数。
    auth_rate_limit_rpm: PositiveInt = 20
    # 单用户同时处于运行中的对话任务上限。
    max_concurrent_runs_per_user: PositiveInt = 3
    # 单用户自然日（UTC）累计 Token 消耗上限。
    daily_token_limit_per_user: Annotated[int, Field(strict=True, ge=1000)] = 2_000_000
    # 单用户个人知识库累计文件字节上限（默认 200 MB）。
    max_kb_bytes_per_user: Annotated[int, Field(strict=True, ge=1024 * 1024)] = 200 * 1024 * 1024
    # 单用户个人知识库最多入库文档篇数。
    max_kb_docs_per_user: PositiveInt = 200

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
class MaintenanceSettings(AgentSection):
    """后台过期事件与已软删除会话资源的定期清理策略。"""

    # 已终结运行的 SSE 事件流保留天数。
    run_event_retention_days: PositiveInt = 30
    # 已软删除会话及其磁盘工作区物理回收前的保留天数。
    deleted_conversation_retention_days: PositiveInt = 30
    # 后台清理协程的周期触发间隔（小时）。
    cleanup_interval_hours: PositiveInt = 6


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
    personal_kb_dir: Path
    skills_dir: Path
    logs_dir: Path
    knowledge_base_dir: Path
    logging: LoggingSettings
    agent: AgentSettings
    search: SearchSettings
    chat: ChatSettings
    security: SecuritySettings = field(default_factory=SecuritySettings)
    maintenance: MaintenanceSettings = field(default_factory=MaintenanceSettings)


def _validate_section[T](section_type: type[T], prefix: str, raw: Any) -> T:
    """使用 Pydantic TypeAdapter 校验声明式配置段，并将字段路径格式化为易读错误。"""
    try:
        return TypeAdapter(section_type).validate_python(raw or {})
    except ValidationError as exc:
        errors = [
            f"{prefix}." + ".".join(map(str, error["loc"])) + ": " + error["msg"]
            for error in exc.errors(include_input=False)
        ]
        raise ValueError("；".join(errors)) from None


def load_settings(raw: dict[str, Any] | None = None) -> AppSettings:
    """从 config.yaml 与环境变量构建强类型、不可变配置对象。"""
    source = _apply_env_overrides(_RAW if raw is None else raw)
    agent = _validate_section(AgentSettings, "agent", _get_from(source, "agent", {}))
    security = _validate_section(SecuritySettings, "security", _get_from(source, "security", {}))
    maintenance = _validate_section(
        MaintenanceSettings, "maintenance", _get_from(source, "maintenance", {}),
    )

    workspace_root = (SERVER_DIR / str(_get_from(source, "paths.workspace", "workspace"))).resolve()
    skills_dir = (SERVER_DIR / str(_get_from(source, "paths.skills", ".agents/skills"))).resolve()
    logs_dir = (SERVER_DIR / str(_get_from(source, "paths.logs", "logs"))).resolve()
    knowledge_base_dir = (
        SERVER_DIR / str(_get_from(source, "paths.knowledge_base", "knowledge_base"))
    ).resolve()

    return AppSettings(
        app_name=str(_get_from(source, "app.name", "Mentorly")),
        host=str(_get_from(source, "app.host", "127.0.0.1")),
        port=int(_get_from(source, "app.port", 9999)),
        db_url=str(_get_from(source, "database.url", "")),
        db_echo=bool(_get_from(source, "database.echo", False)),
        db_pool_size=int(_get_from(source, "database.pool_size", 20)),
        db_max_overflow=int(_get_from(source, "database.max_overflow", 30)),
        db_pool_recycle=int(_get_from(source, "database.pool_recycle", 1800)),
        jwt_secret=str(_get_from(source, "jwt.secret_key", "")),
        jwt_algorithm=str(_get_from(source, "jwt.algorithm", "HS256")),
        jwt_expire_days=int(_get_from(source, "jwt.expire_days", 7)),
        workspace_dir=workspace_root,
        chat_workspace_dir=workspace_root / "chat",
        memory_dir=workspace_root / "memory",
        personal_kb_dir=workspace_root / "knowledge",
        skills_dir=skills_dir,
        logs_dir=logs_dir,
        knowledge_base_dir=knowledge_base_dir,
        logging=LoggingSettings(
            level=str(_get_from(source, "logging.level", "INFO")).strip().upper() or "INFO",
            rotation=str(_get_from(source, "logging.rotation", "00:00")).strip() or "00:00",
            retention=str(_get_from(source, "logging.retention", "7 days")).strip() or "7 days",
        ),
        agent=agent,
        search=SearchSettings(
            api_key=str(_get_from(source, "search.api_key", "")).strip(),
            max_results=max(1, min(10, int(_get_from(source, "search.max_results", 5)))),
        ),
        chat=ChatSettings(
            max_attachment_bytes=max(
                1024, int(_get_from(source, "attachments.max_bytes", 10 * 1024 * 1024))
            ),
            max_extract_chars=max(
                1000, int(_get_from(source, "attachments.max_extract_chars", 24000))
            ),
            max_attachments_per_message=max(
                1, int(_get_from(source, "attachments.max_per_message", 5))
            ),
        ),
        security=security,
        maintenance=maintenance,
    )


settings = load_settings()
