"""集中配置加载模块：仅从 server/config.yaml 读取配置段并绑定为运行所需的只读类型。"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import PositiveInt, TypeAdapter, ValidationError

# server/app/config/config.py -> parents[2] == server/
SERVER_DIR = Path(__file__).resolve().parents[2]
CONFIG_FILE = SERVER_DIR / "config.yaml"
_RAW: dict[str, Any] = yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8"))
if not isinstance(_RAW, dict):
    raise ValueError(f"配置文件格式错误：{CONFIG_FILE} 顶层必须是对象")


@dataclass(frozen=True)
class VisionSettings:
    """应用层图片分析模型配置：必须指定目录中支持图片输入的视觉模型。"""

    # 视觉分析模型 ID；必须存在于 models.json 且支持图片输入。
    model: str


@dataclass(frozen=True)
class RagSettings:
    """知识库切分、OpenCode Go 嵌入与本地 Chroma 存储配置。"""

    # OpenCode Go 嵌入接口访问凭据。
    api_key: str = field(repr=False)
    # 相对于 paths.workspace 的 Chroma 持久化目录名；按嵌入模型区分，切换模型时重建到新目录。
    directory: str
    # OpenCode Go 兼容 OpenAI 协议的嵌入接口基地址。
    base_url: str
    # 嵌入向量模型名称。
    model: str
    # 单片段最大字符数。
    chunk_chars: PositiveInt
    # 单次嵌入请求的最大片段批次大小。
    batch_size: PositiveInt
    # 向量检索返回条数。
    top_k: PositiveInt


@dataclass(frozen=True)
class ExecutionSettings:
    """Agent 执行边界：调用次数、并发与超时。"""

    # 主 Agent 单次运行（一次图执行）的正常模型调用上限，超限按错误终止本轮。
    max_model_calls: int
    # 单轮图执行中允许同时运行的工具并发上限。
    max_concurrency: int
    # 单次本地 Shell 命令的默认超时及 execute 可指定上限（秒）。
    shell_timeout: int
    # OS 级沙箱策略：required（强制启用并启动自检）| disabled（显式关闭）。
    sandbox: Literal["required", "disabled"]


@dataclass(frozen=True)
class MCPSettings:
    """MCP 工具授权规则（默认拒绝）、加载数量与 Schema 总字节上限。"""

    # 授权模式列表（"*"、"server/*"、"server/tool"）；空集合拒绝全部 MCP 工具。
    allow: tuple[str, ...]
    # 单次模型请求内最多可见的 MCP 工具数。
    max_loaded: int
    # 已加载 MCP 工具的近似字节预算上限（仅计描述 + inputSchema，不含最终请求包装与元数据）。
    max_schema_bytes: int


@dataclass(frozen=True)
class AgentSettings:
    """Agent 引擎的主模型、视觉模型、执行限制与扩展配置。"""

    # 系统主模型 ID；用户未选择模型时使用。
    model: str
    mcp: MCPSettings
    vision: VisionSettings
    execution: ExecutionSettings


@dataclass(frozen=True)
class SearchSettings:
    """联网搜索配置；当前仅使用 Tavily。"""

    api_key: str = field(repr=False)
    max_results: int


@dataclass(frozen=True)
class ChatSettings:
    """Chat 附件提取与发送限制。"""

    max_attachment_bytes: int
    max_extract_chars: int


@dataclass(frozen=True)
class LoggingSettings:
    """Loguru 日志级别与文件轮转配置。"""

    level: str
    rotation: str
    retention: str


@dataclass(frozen=True)
class SecuritySettings:
    """跨域访问白名单配置。"""

    # 允许跨域访问的浏览器源白名单。
    cors_origins: tuple[str, ...]


@dataclass(frozen=True)
class AppSectionSettings:
    """HTTP 应用基础信息与监听地址。"""

    name: str
    host: str
    port: int


@dataclass(frozen=True)
class DatabaseSettings:
    """异步数据库连接与连接池配置。"""

    url: str
    echo: bool
    pool_size: int
    max_overflow: int
    pool_recycle: int


@dataclass(frozen=True)
class JwtSettings:
    """JWT 令牌签名与有效期配置。"""

    secret_key: str
    algorithm: str
    expire_days: int


@dataclass(frozen=True)
class PathsSettings:
    """工作区、技能、日志与公共知识库根目录路径。"""

    workspace: str
    skills: str
    logs: str
    knowledge_base: str


@dataclass(frozen=True)
class RootConfigSettings:
    """config.yaml 各配置段的数据结构。"""

    app: AppSectionSettings
    database: DatabaseSettings
    jwt: JwtSettings
    security: SecuritySettings
    agent: AgentSettings
    rag: RagSettings
    search: SearchSettings
    paths: PathsSettings
    logging: LoggingSettings
    attachments: ChatSettings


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
    search: SearchSettings
    chat: ChatSettings
    rag: RagSettings
    security: SecuritySettings
    server_dir: Path


def _validate_root(raw: Any) -> RootConfigSettings:
    """按配置段字段读取 YAML 并绑定为数据类型。"""
    try:
        return TypeAdapter(RootConfigSettings).validate_python(raw)
    except ValidationError as exc:
        errors = [
            (".".join(map(str, error["loc"])) or "config") + ": " + error["msg"]
            for error in exc.errors(include_input=False)
        ]
        raise ValueError("；".join(errors)) from None


def load_settings(raw: dict[str, Any] | None = None) -> AppSettings:
    """从 config.yaml 内容构建强类型、不可变配置对象。"""
    base = _RAW if raw is None else raw
    root = _validate_root(base)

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
        search=root.search,
        chat=root.attachments,
        security=root.security,
        server_dir=SERVER_DIR,
    )


settings = load_settings()
