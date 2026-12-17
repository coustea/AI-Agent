"""网关配置的字段边界。"""

import pytest

from app.core import config as config_mod
from app.core.config import load_settings


def test_strict_config_and_fail_fast_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    """全量 config.yaml 拒绝未知顶层/子段字段。"""
    # 1. 顶层与 database/jwt/app/paths 拼写错误必须直接拒绝。
    for bad_raw, match in [
        ({"llm": {}}, "llm"),
        ({"agent": {"vision": {"base_url": "https://example.test"}}}, "base_url"),
        ({"agent": {"llm": {"provider": "openai"}}}, "provider"),
        ({"database": {"pool_sz": 10}}, "pool_sz"),
        ({"app": {"unknown_flag": True}}, "unknown_flag"),
        ({"jwt": {"ttl": 7}}, "ttl"),
        ({"paths": {"work_dir": "x"}}, "work_dir"),
        ({"agent": {"vision": {"max_tokens": 4096}}}, "max_tokens"),
        ({"agent": {"vision": {"max_retries": 2}}}, "max_retries"),
    ]:
        monkeypatch.setattr(config_mod, "_RAW", bad_raw)
        with pytest.raises(ValueError, match=match):
            load_settings()
