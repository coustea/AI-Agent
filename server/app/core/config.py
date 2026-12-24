"""集中配置加载模块：读取 YAML 配置段并绑定为运行所需的只读类型。"""

from __future__ import annotations

import copy
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from pydantic import PositiveInt, TypeAdapter, ValidationError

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


@dataclass(frozen=True)
class ModelGatewaySettings:
    """调用 ModelGate 所需的连接配置；当前模型由网关目录与选择决定。"""

    # SDK 基地址（以 /v1 结尾）；SDK 自行追加 /chat/completions，控制面从 root_url 拼接。
    base_url: str = ""
    # 调网关的 HTTP 分阶段超时（秒）。
    timeout_seconds: float = 300.0
    # 客户端模型重试次数（额外重试，总尝试数 = 1 + max_retries）。
    max_retries: int = 8

    @property
    def enabled(self) -> bool:
        """判断网关地址是否已配置。"""
        return bool(self.base_url)

    @property
    def root_url(self) -> str:
        """返回去掉 SDK 基地址 /v1 后缀的网关根地址，供根路径管理接口使用。"""
        return self.base_url.rstrip("/").removesuffix("/v1")


@dataclass(frozen=True)
class VisionSettings:
    """应用层视觉审核角色配置：模型选择，连接与默认参数由网关提供。"""

    # 视觉审核模型 ID；由调用方的用户默认凭据与网关全局配置提供连接。
    model: str = ""

    @property
    def enabled(self) -> bool:
        """判断视觉审核模型是否已配置。"""
        return bool(self.model)


@dataclass(frozen=True)
class RagSettings:
    """知识库切分、OpenCode Go 嵌入与本地 Chroma 存储（凭据由环境变量 OPENCODE_API_KEY 提供）。"""

    # 相对于 paths.workspace 的 Chroma 持久化目录名；按嵌入模型区分，切换模型时重建到新目录。
    directory: str = "chroma-qwen3-embedding-8b"
    # OpenCode Go 兼容 OpenAI 协议的嵌入接口基地址。
    base_url: str = "https://opencode.ai/inference/go/openai/v1"
    # 嵌入向量模型名称；默认 Qwen3 Embedding 8B，输出 4096 维向量。
    model: str = "qwen3-embedding-8b"
    # 单片段最大字符数。
    chunk_chars: PositiveInt = 800
    # 单次嵌入请求的最大片段批次大小。
    batch_size: PositiveInt = 64
    # 默认向量检索返回条数。
    top_k: PositiveInt = 4


@dataclass(frozen=True)
class ExecutionSettings:
    """Agent 执行边界：调用次数、并发与超时。"""

    # Tutor 主 Agent 单次运行（一次 Tutor 图执行）的正常模型调用上限；Worker、Explorer、
    # 上下文摘要与 review 的直接模型请求不计入该预算。
    max_model_calls: int = 200
    # 单轮图执行中允许同时运行的工具/子任务并发上限。
    max_concurrency: int = 6
    # 单次本地 Shell 命令的默认超时及 execute 可指定上限（秒）。
    shell_timeout: int = 7200


@dataclass(frozen=True)
class ContextSettings:
    """主 Agent（Tutor）上下文治理策略：全部阈值由后端配置驱动，0 表示禁用对应动作。"""

    clear_tools_ratio: float = 0.72
    summarize_ratio: float = 0.85
    tool_results_keep: int = 5
    summarize_keep_messages: int = 8

    def __post_init__(self) -> None:
        """校验阈值比例与保留条数的合法区间。"""
        for name in ("clear_tools_ratio", "summarize_ratio"):
            value = getattr(self, name)
            if value < 0.0 or value > 1.0:
                raise ValueError(f"agent.context.{name} 必须在 0.0 到 1.0 之间")
        for name in ("tool_results_keep", "summarize_keep_messages"):
            if getattr(self, name) < 0:
                raise ValueError(f"agent.context.{name} 不能为负数")


@dataclass(frozen=True)
class MCPSettings:
    """MCP 工具的角色授权规则（默认拒绝）、加载数量与 Schema 总字节上限。"""

    # 角色 -> 授权模式（"*"、"server/*"、"server/tool"）；未列出的角色拒绝全部 MCP 工具。
    allow: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # 单次模型请求内最多可见的 MCP 工具数。
    max_loaded: int = 6
    # 已加载 MCP 工具的近似字节预算上限（仅计描述 + inputSchema，不含最终请求包装与元数据）。
    max_schema_bytes: int = 32768

    def allow_for(self, role: str) -> frozenset[str]:
        """取角色的授权规则；未配置即空集（默认拒绝）。"""
        return frozenset(self.allow.get(role, ()))


@dataclass(frozen=True)
class AgentSettings:
    """Agent 引擎的执行、上下文、视觉工具与扩展配置；模型能力由 ModelGate 目录提供。"""

    mcp: MCPSettings = field(default_factory=MCPSettings)
    vision: VisionSettings = field(default_factory=VisionSettings)
    execution: ExecutionSettings = field(default_factory=ExecutionSettings)
    context: ContextSettings = field(default_factory=ContextSettings)


@dataclass(frozen=True)
class SearchSettings:
    """联网搜索配置；当前仅使用 Tavily。"""

    api_key: str = field(default="", repr=False)
    max_results: int = 5


@dataclass(frozen=True)
class ChatSettings:
    """Chat 附件提取与发送限制。"""

    max_attachment_bytes: int = 10 * 1024 * 1024
    max_extract_chars: int = 24000


@dataclass(frozen=True)
class LoggingSettings:
    """Loguru 日志级别与文件轮转配置。"""

    level: str = "INFO"
    rotation: str = "00:00"
    retention: str = "7 days"


_DEFAULT_CORS_ORIGINS = ("http://localhost:5173", "http://127.0.0.1:5173")


@dataclass(frozen=True)
class SecuritySettings:
    """跨域访问白名单配置。"""

    # 允许跨域访问的浏览器源白名单；留空时自动回退到本地开发源。
    cors_origins: tuple[str, ...] = _DEFAULT_CORS_ORIGINS


@dataclass(frozen=True)
class RedisSettings:
    """运行实时事件流配置；模型选择由 ModelGate 独占保存，不在 Mentorly Redis 中维护。"""

    # Redis 连接 URL；生产环境可通过 MENTORLY_REDIS_URL 覆写。
    url: str = "redis://127.0.0.1:6379/0"
    # 收到结束帧后事件流在 Redis 中的保留秒数（默认 24 小时）。
    event_ttl_seconds: int = 86400


@dataclass(frozen=True)
class AppSectionSettings:
    """HTTP 应用基础信息与监听地址。"""

    name: str = "Mentorly"
    host: str = "127.0.0.1"
    port: int = 9999


@dataclass(frozen=True)
class DatabaseSettings:
    """异步数据库连接与连接池配置。"""

    url: str = ""
    echo: bool = False
    pool_size: int = 20
    max_overflow: int = 30
    pool_recycle: int = 1800


@dataclass(frozen=True)
class JwtSettings:
    """JWT 令牌签名与有效期配置。"""

    secret_key: str = ""
    algorithm: str = "HS256"
    expire_days: int = 7


@dataclass(frozen=True)
class PathsSettings:
    """工作区、技能、日志与公共知识库根目录路径。"""

    workspace: str = "workspace"
    skills: str = ".agents/skills"
    logs: str = "logs"
    knowledge_base: str = "knowledge_base"


@dataclass(frozen=True)
class RootConfigSettings:
    """config.yaml 各配置段的数据结构。"""

    app: AppSectionSettings = field(default_factory=AppSectionSettings)
    database: DatabaseSettings = field(default_factory=DatabaseSettings)
    redis: RedisSettings = field(default_factory=RedisSettings)
    jwt: JwtSettings = field(default_factory=JwtSettings)
    security: SecuritySettings = field(default_factory=SecuritySettings)
    agent: AgentSettings = field(default_factory=AgentSettings)
    rag: RagSettings = field(default_factory=RagSettings)
    model_gate: ModelGatewaySettings = field(default_factory=ModelGatewaySettings)
    search: SearchSettings = field(default_factory=SearchSettings)
    paths: PathsSettings = field(default_factory=PathsSettings)
    logging: LoggingSettings = field(default_factory=LoggingSettings)
    attachments: ChatSettings = field(default_factory=ChatSettings)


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
    chroma_dir: Path
    skills_dir: Path
    logs_dir: Path
    knowledge_base_dir: Path
    logging: LoggingSettings
    agent: AgentSettings
    model_gate: ModelGatewaySettings
    search: SearchSettings
    chat: ChatSettings
    rag: RagSettings = field(default_factory=RagSettings)
    security: SecuritySettings = field(default_factory=SecuritySettings)
    redis: RedisSettings = field(default_factory=RedisSettings)


def _validate_root(raw: Any) -> RootConfigSettings:
    """按配置段字段读取 YAML 并绑定为数据类型。"""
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
    base = _RAW if raw is None else raw
    source = _apply_env_overrides(base)
    root = _validate_root(source)
    # 规范化只影响展示与浏览器匹配，不改配置字段含义。
    object.__setattr__(root.logging, "level", root.logging.level.upper())
    cleaned_origins = tuple(
        item.strip() for item in root.security.cors_origins if item.strip()
    )
    object.__setattr__(
        root.security, "cors_origins", cleaned_origins or _DEFAULT_CORS_ORIGINS,
    )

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
        chroma_dir=workspace_root / root.rag.directory,
        skills_dir=skills_dir,
        logs_dir=logs_dir,
        knowledge_base_dir=knowledge_base_dir,
        logging=root.logging,
        agent=root.agent,
        rag=root.rag,
        model_gate=root.model_gate,
        search=root.search,
        chat=root.attachments,
        security=root.security,
        redis=root.redis,
    )


settings = load_settings()
