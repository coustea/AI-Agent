"""会话 output 目录的列举、路径约束与鉴权下载验收。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models import Conversation
from app.storage.workspace import MAX_OUTPUT_BYTES, UnsafePathError, list_output_files, resolve_output_file
from tests.conftest import make_test_client
from tests.test_chat_api_sse import ScriptAgent, login


def make_session_dir(root: Path, user: str, conversation: str) -> Path:
    """创建隔离的会话工作区与 output 目录。"""
    session_dir = root / user / conversation
    (session_dir / "output").mkdir(parents=True)
    return session_dir


def test_list_output_files_filters_hidden_and_symlinks(tmp_path: Path) -> None:
    """递归列举 output 内非隐藏、非链接的常规文件，跳过隐藏目录、.temp 与工作区其他目录。"""
    session = make_session_dir(tmp_path, "u", "c")
    output = session / "output"
    (output / "报告.md").write_text("a")
    (output / "讲义.pdf").write_bytes(b"%PDF")
    (output / "第一份").mkdir()
    (output / "第一份" / "报告.md").write_text("bb")
    (output / "video").mkdir()
    (output / "video" / "index.html").write_text("<html></html>")
    (output / ".hidden").mkdir()
    (output / ".hidden" / "raw.md").write_text("hidden")
    (output / ".dotfile").write_text("dot")
    (output / "link.md").symlink_to(output / "报告.md")
    (output / "linkdir").symlink_to(output / "第一份")
    (session / ".temp" / "video").mkdir(parents=True)
    (session / ".temp" / "video" / "index.html").write_text("temp")
    (session / "attachments").mkdir()
    (session / "attachments" / "原件.md").write_text("attachment")
    (session / "script.cjs").write_text("script")

    entries = list_output_files(tmp_path, "u", "c")
    assert {entry.name for entry in entries} == {
        "报告.md", "讲义.pdf", "第一份/报告.md", "video/index.html",
    }
    assert {entry.name: entry.size for entry in entries} == {
        "报告.md": 1,
        "讲义.pdf": 4,
        "第一份/报告.md": 2,
        "video/index.html": 13,
    }


def test_resolve_output_file_enforces_scope_and_size(tmp_path: Path) -> None:
    """下载路径允许 output 内相对子目录，拒绝隐藏项、穿越、符号链接、空文件与超限文件。"""
    session = make_session_dir(tmp_path, "u", "c")
    output = session / "output"
    (output / "ok.md").write_text("ok")
    (output / "第一份").mkdir()
    (output / "第一份" / "报告.md").write_text("nested")
    assert resolve_output_file(tmp_path, "u", "c", "ok.md") == output / "ok.md"
    assert resolve_output_file(tmp_path, "u", "c", "第一份/报告.md") == output / "第一份" / "报告.md"

    (tmp_path / "secret.md").write_text("secret")
    for bad in (
        "../secret.md", ".dot", ".hidden/raw.md", "/etc/passwd",
        "第一份/../../secret.md", "第一份/../ok.md", "a\\b.txt",
    ):
        with pytest.raises(UnsafePathError):
            resolve_output_file(tmp_path, "u", "c", bad)

    (output / "link.md").symlink_to(output / "ok.md")
    with pytest.raises(UnsafePathError):
        resolve_output_file(tmp_path, "u", "c", "link.md")

    (output / "empty.md").write_bytes(b"")
    with pytest.raises(UnsafePathError):
        resolve_output_file(tmp_path, "u", "c", "empty.md")

    (output / "large.bin").write_bytes(b"")
    with open(output / "large.bin", "r+b") as handle:
        handle.truncate(MAX_OUTPUT_BYTES + 1)
    with pytest.raises(UnsafePathError):
        resolve_output_file(tmp_path, "u", "c", "large.bin")

    with pytest.raises(FileNotFoundError):
        resolve_output_file(tmp_path, "u", "c", "missing.md")


async def test_outputs_http_listing_download_and_permissions(
    test_engine: Any, temp_roots: tuple[Path, Path]
) -> None:
    """递归列举并下载 output 中文成品；忽略 .temp，其他用户与删除后返回 404。"""
    async with make_test_client(
        agent=ScriptAgent(), workspace_root=temp_roots[0], memory_root=temp_roots[1]
    ) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        async with AsyncSession(test_engine, expire_on_commit=False) as session:
            row = await session.get(Conversation, conv)
        session_dir = temp_roots[0] / row.user_id / conv
        output = session_dir / "output"
        (output / "工程").mkdir(parents=True)
        (output / "工程" / "index.html").write_text("<html></html>")
        (session_dir / ".temp" / "video").mkdir(parents=True)
        (session_dir / ".temp" / "video" / "index.html").write_text("<html></html>")
        (output / "报告.md").write_text("第一份正文")
        (output / "讲义.pdf").write_bytes(b"%PDF")
        other = await client.post("/api/v1/auth/register", json={"username": "Other", "email": "other@example.com", "password": "password123"})
        other_headers = {"Authorization": "Bearer " + other.json()["data"]["token"]}

        files = (await client.get(f"/api/v1/conversations/{conv}/outputs", headers=headers)).json()["data"]
        assert {item["name"] for item in files} == {"报告.md", "讲义.pdf", "工程/index.html"}
        for item in files:
            response = await client.get(item["download_url"], headers=headers)
            assert response.status_code == 200 and len(response.content) == item["size"]
            disposition = response.headers["content-disposition"].lower()
            if Path(item["name"]).name.isascii():
                assert "filename=" in disposition
            else:
                assert "filename*=utf-8''" in disposition
            assert (await client.get(item["download_url"], headers=other_headers)).status_code == 404
        assert (await client.get(f"/api/v1/conversations/{conv}/outputs", headers=other_headers)).status_code == 404
        assert (await client.get(f"/api/v1/conversations/{conv}/outputs/missing/index.html", headers=headers)).status_code == 404

        target = next(item for item in files if item["name"] == "报告.md")
        assert (await client.get(target["download_url"], headers=headers)).text == "第一份正文"
        (output / "报告.md").unlink()
        assert (await client.get(target["download_url"], headers=headers)).status_code == 404
        remaining = (await client.get(f"/api/v1/conversations/{conv}/outputs", headers=headers)).json()["data"]
        assert {item["name"] for item in remaining} == {"讲义.pdf", "工程/index.html"}


@pytest.mark.parametrize("external", [False, True])
def test_output_directory_itself_cannot_be_a_symlink(tmp_path: Path, external: bool) -> None:
    """output 本身是链接时不列举、不下载，目标在工作区根目录内也必须拒绝。"""
    root = tmp_path / "chat"
    session = make_session_dir(root, "u", "c")
    target = tmp_path / "outside" if external else root / "other" / "private"
    target.mkdir(parents=True)
    (target / "secret.md").write_text("不属于当前 output 的文件")
    output = session / "output"
    output.rmdir()
    output.symlink_to(target, target_is_directory=True)

    assert list_output_files(root, "u", "c") == []
    with pytest.raises(UnsafePathError, match="符号链接"):
        resolve_output_file(root, "u", "c", "secret.md")


@pytest.mark.parametrize("file_path", [" .hidden/secret.md ", " link.md "])
def test_output_path_checks_use_the_same_normalized_path(tmp_path: Path, file_path: str) -> None:
    """前导空白不能让检查阶段与实际下载阶段分别使用不同的路径。"""
    output = make_session_dir(tmp_path, "u", "c") / "output"
    (output / ".hidden").mkdir()
    (output / ".hidden" / "secret.md").write_text("隐藏文件")
    (output / "link.md").symlink_to(output / ".hidden" / "secret.md")
    with pytest.raises(UnsafePathError):
        resolve_output_file(tmp_path, "u", "c", file_path)
