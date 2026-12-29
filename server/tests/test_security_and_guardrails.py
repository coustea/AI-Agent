"""验证配置仅从文件读取、必需 JWT 密钥检查与最小环境自定义变量边界。"""

from __future__ import annotations

import copy
from pathlib import Path

import pytest

from app.agent.sandbox import minimal_shell_env
from app.config import config as config_mod
from app.core.security import validate_jwt_secret


def test_config_ignores_env_and_requires_all_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    """环境变量不覆写配置；缺失必填段直接报错，仅 JWT 密钥做启动校验。"""
    monkeypatch.setenv("MENTORLY_JWT_SECRET", "prod-secret-key-with-more-than-thirty-two-bytes-1234")
    monkeypatch.setenv("MENTORLY_CORS_ORIGINS", "https://a.example.edu, https://b.example.edu")
    cfg = config_mod.load_settings()
    assert cfg.jwt_secret == config_mod._RAW["jwt"]["secret_key"]
    assert "https://a.example.edu" not in cfg.security.cors_origins
    assert not hasattr(cfg, "llm")
    assert cfg.agent.execution.sandbox == "required"
    validate_jwt_secret(cfg.jwt_secret)
    validate_jwt_secret("too-short")
    validate_jwt_secret("REPLACE_WITH_A_RANDOM_SECRET_AT_LEAST_32_BYTES")

    with pytest.raises(RuntimeError):
        validate_jwt_secret("")
    incomplete = copy.deepcopy(config_mod._RAW)
    del incomplete["jwt"]
    with pytest.raises(ValueError):
        config_mod.load_settings(incomplete)


def test_minimal_shell_env_preserves_fontconfig_and_skills_dir(tmp_path: Path) -> None:
    """显式指定的字体配置与 skills_dir 正常透传，同时仍过滤宿主敏感变量。"""
    workspace = tmp_path / "work"
    workspace.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    custom = minimal_shell_env(
        workspace,
        {
            "PATH": "/usr/bin",
            "FONTCONFIG_FILE": "/custom/fonts.conf",
            "SECRET": "x",
        },
        skills_dir=skills,
    )
    assert custom["FONTCONFIG_FILE"] == "/custom/fonts.conf"
    assert custom["SKILLS_DIR"] == str(skills.resolve())
    assert "SECRET" not in custom
