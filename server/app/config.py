"""集中配置加载模块，仅从 server/config.yaml 读取配置。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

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


@dataclass(frozen=True)
class ModelSettings:
    """主文本模型配置。"""

    provider: str
    base_url: str
    api_key: str
    model_name: str
    context_window: int
    max_output_tokens: int
    timeout: float
    max_retries: int


@dataclass(frozen=True)
class VisionSettings:
    """视觉模型配置（glm-4.6v-flash）。"""

    base_url: str
    api_key: str
    model_name: str
    max_tokens: int
    timeout: float
    max_retries: int


@dataclass(frozen=True)
class SearchSettings:
    """联网搜索配置。"""

    provider: str
    api_key: str
    max_results: int


@dataclass(frozen=True)
class ChatSettings:
    """Chat 运行控制与附件限制配置。"""

    max_steps: int
    shell_timeout: int
    run_timeout: int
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
    text_model: ModelSettings
    vision_model: VisionSettings
    search: SearchSettings
    chat: ChatSettings


def _parse_context_window(raw: Any, *, model_enabled: bool) -> int:
    """校验主模型上下文窗口配置；启用主模型时必须显式提供正整数，禁止隐式硬编码兜底。"""
    if raw is None or raw == "":
        if model_enabled:
            raise ValueError("config.yaml 必须显式配置正整数 models.text.context_window")
        return 0
    if isinstance(raw, bool):
        raise ValueError("config.yaml 中 models.text.context_window 必须为正整数")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("config.yaml 中 models.text.context_window 必须为正整数") from exc
    if value <= 0:
        raise ValueError("config.yaml 中 models.text.context_window 必须为正整数")
    return value


def load_settings() -> AppSettings:
    """从 config.yaml 构建强类型配置对象。"""
    workspace_root = (SERVER_DIR / str(get_cfg("paths.workspace", "workspace"))).resolve()
    skills_dir = (SERVER_DIR / str(get_cfg("paths.skills", ".agents/skills"))).resolve()
    logs_dir = (SERVER_DIR / str(get_cfg("paths.logs", "logs"))).resolve()
    text_base_url = str(get_cfg("models.text.base_url", "")).strip()
    text_api_key = str(get_cfg("models.text.api_key", "")).strip()
    text_model_name = str(get_cfg("models.text.model_name", "")).strip()
    text_enabled = bool(text_base_url and text_api_key and text_model_name)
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
        text_model=ModelSettings(
            provider=str(get_cfg("models.text.provider", "")).strip().lower(),
            base_url=text_base_url,
            api_key=text_api_key,
            model_name=text_model_name,
            context_window=_parse_context_window(
                get_cfg("models.text.context_window"),
                model_enabled=text_enabled,
            ),
            max_output_tokens=max(512, int(get_cfg("models.text.max_output_tokens", 16384))),
            timeout=float(get_cfg("models.text.timeout", 60)),
            max_retries=max(0, int(get_cfg("models.text.max_retries", 1))),
        ),
        vision_model=VisionSettings(
            base_url=str(get_cfg("models.vision.base_url", "")).strip(),
            api_key=str(get_cfg("models.vision.api_key", "")).strip(),
            model_name=str(get_cfg("models.vision.model_name", "glm-4.6v-flash")).strip(),
            max_tokens=max(256, int(get_cfg("models.vision.max_tokens", 2048))),
            timeout=float(get_cfg("models.vision.timeout", 60)),
            max_retries=max(0, int(get_cfg("models.vision.max_retries", 1))),
        ),
        search=SearchSettings(
            provider=str(get_cfg("search.provider", "tavily")).strip().lower(),
            api_key=str(get_cfg("search.api_key", "")).strip(),
            max_results=max(1, min(10, int(get_cfg("search.max_results", 5)))),
        ),
        chat=ChatSettings(
            max_steps=max(1, int(get_cfg("chat.max_steps", 40))),
            shell_timeout=max(5, int(get_cfg("chat.shell_timeout", 7200))),
            run_timeout=max(30, int(get_cfg("chat.run_timeout", 14400))),
            heartbeat_seconds=max(5.0, float(get_cfg("chat.heartbeat_seconds", 15))),
            max_attachment_bytes=max(1024, int(get_cfg("attachments.max_bytes", 10 * 1024 * 1024))),
            max_extract_chars=max(1000, int(get_cfg("attachments.max_extract_chars", 24000))),
            max_attachments_per_message=max(1, int(get_cfg("attachments.max_per_message", 5))),
        ),
    )


settings = load_settings()
