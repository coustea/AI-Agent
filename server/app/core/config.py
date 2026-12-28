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
        "MENTORLY_JWT_SECRET": "jwt.secret_key",
        "MENTORLY_LLM_BASE_URL": "llm.base_url",
        "MENTORLY_LLM_API_KEY": "llm.api_key",
        "MENTORLY_LLM_DEFAULT_MODEL": "llm.default",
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
class ModelSpecSettings:
    """单个 OpenAI 兼容模型的连接覆盖与能力声明。"""

    id: str
    provider: str = "openai"
    base_url: str = ""
    api_key: str = field(default="", repr=False)
    vision: bool = False
    context_window: PositiveInt = 128000
    max_output_tokens: PositiveInt = 8192
    input_budget: int = 0

    @property
    def effective_input_budget(self) -> int:
        """返回可用输入预算：显式配置优先，否则按上下文窗口留 5% 余量并扣减输出上限。"""
        if self.input_budget > 0:
            return self.input_budget
        return max(1, int(self.context_window * 0.95) - self.max_output_tokens)


@dataclass(frozen=True)
class LLMSettings:
    """OpenAI 兼容 LLM 配置：统一管理默认连接、可选模型清单与默认模型。"""

    default: str = ""
    base_url: str = ""
    api_key: str = field(default="", repr=False)
    timeout_seconds: float = 300.0
    max_retries: int = 3
    models: tuple[ModelSpecSettings, ...] = ()

    def __post_init__(self) -> None:
        """规范化模型列表、补齐默认模型并校验无重复模型 ID。"""
        seen: set[str] = set()
        normalized: list[ModelSpecSettings] = []
        for spec in self.models:
            model_id = spec.id.strip()
            if not model_id:
                raise ValueError("llm.models[].id 不能为空")
            if model_id in seen:
                raise ValueError(f"llm.models 存在重复模型 ID：{model_id}")
            seen.add(model_id)
            normalized.append(
                ModelSpecSettings(
                    id=model_id,
                    provider=spec.provider.strip() or "openai",
                    base_url=spec.base_url.strip(),
                    api_key=spec.api_key.strip(),
                    vision=spec.vision,
                    context_window=spec.context_window,
                    max_output_tokens=spec.max_output_tokens,
                    input_budget=spec.input_budget,
                )
            )
        default_id = self.default.strip()
        if not normalized and default_id:
            normalized.append(ModelSpecSettings(id=default_id))
        if not default_id and normalized:
            default_id = normalized[0].id
        object.__setattr__(self, "default", default_id)
        object.__setattr__(self, "base_url", self.base_url.strip())
        object.__setattr__(self, "api_key", self.api_key.strip())
        object.__setattr__(self, "models", tuple(normalized))

    def find_model(self, model_id: str | None = None) -> ModelSpecSettings | None:
        """按模型 ID 查找声明；未传入时返回默认模型声明。"""
        target = (model_id or self.default).strip()
        for spec in self.models:
            if spec.id == target:
                return spec
        return None

    def effective_connection(self, spec: ModelSpecSettings) -> tuple[str, str]:
        """解析单个模型生效的 (base_url, api_key)，单模型配置优先于顶层默认值。"""
        return (spec.base_url or self.base_url, spec.api_key or self.api_key)

    @property
    def enabled(self) -> bool:
        """判断默认模型是否已配置且具备有效的 base_url 与 api_key。"""
        target = self.find_model()
        if target is None:
            return False
        base_url, api_key = self.effective_connection(target)
        return bool(base_url and api_key)


@dataclass(frozen=True)
class VisionSettings:
    """应用层图片分析模型配置：可选指定配置目录中的视觉模型覆盖。"""

    # review 图片分析模型覆盖；留空时当前模型具备视觉能力则复用，否则回退目录首个视觉模型。
    model: str = ""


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

    # 主 Agent 单次运行（一次图执行）的正常模型调用上限，超限按错误终止本轮。
    max_model_calls: int = 200
    # 单轮图执行中允许同时运行的工具并发上限。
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
    # 摘要触发后需先回落到该输入占比以下才能重新触发摘要；0 表示关闭冷却线。
    target_ratio: float = 0.5

    def __post_init__(self) -> None:
        """校验阈值比例与保留条数的合法区间。"""
        for name in ("clear_tools_ratio", "summarize_ratio", "target_ratio"):
            value = getattr(self, name)
            if value < 0.0 or value > 1.0:
                raise ValueError(f"agent.context.{name} 必须在 0.0 到 1.0 之间")
        for name in ("tool_results_keep", "summarize_keep_messages"):
            if getattr(self, name) < 0:
                raise ValueError(f"agent.context.{name} 不能为负数")


@dataclass(frozen=True)
class MCPSettings:
    """MCP 工具授权规则（默认拒绝）、加载数量与 Schema 总字节上限。"""

    # 授权模式列表（"*"、"server/*"、"server/tool"）；空集合拒绝全部 MCP 工具。
    allow: tuple[str, ...] = ()
    # 单次模型请求内最多可见的 MCP 工具数。
    max_loaded: int = 6
    # 已加载 MCP 工具的近似字节预算上限（仅计描述 + inputSchema，不含最终请求包装与元数据）。
    max_schema_bytes: int = 32768


@dataclass(frozen=True)
class AgentSettings:
    """Agent 引擎的执行、上下文、图片分析工具与扩展配置。"""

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
    jwt: JwtSettings = field(default_factory=JwtSettings)
    security: SecuritySettings = field(default_factory=SecuritySettings)
    agent: AgentSettings = field(default_factory=AgentSettings)
    rag: RagSettings = field(default_factory=RagSettings)
    llm: LLMSettings = field(default_factory=LLMSettings)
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
    llm: LLMSettings
    search: SearchSettings
    chat: ChatSettings
    rag: RagSettings = field(default_factory=RagSettings)
    security: SecuritySettings = field(default_factory=SecuritySettings)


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
        llm=root.llm,
        search=root.search,
        chat=root.attachments,
        security=root.security,
    )


settings = load_settings()
