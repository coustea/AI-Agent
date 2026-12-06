"""附件摘要去重、原件恢复、事务清理和 HTTP 权限的隔离验收。"""

from __future__ import annotations

import asyncio
import hashlib
import subprocess
from io import BytesIO
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from docx import Document
from sqlalchemy.ext.asyncio import create_async_engine
from sqlmodel import SQLModel, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.repositories import chat as repo
from app.attachments import storage as storage_mod
from app.services.inputs import build_user_message
from app.attachments.storage import InvalidUploadError, get_attachment_path
from app.services.chat import ChatService
from app.models import Attachment
from app.config import settings
from tests.conftest import make_test_client, run_to_end
from tests.test_chat_api_sse import ScriptAgent, login

DATA = b"# original notes"
SHA = hashlib.sha256(DATA).hexdigest()


@pytest.mark.parametrize("max_bytes,expected_status", [(4, 400), (1024, 200)])
async def test_attachment_limit_uses_application_config(
    test_engine: Any, temp_roots: tuple[Path, Path], max_bytes: int, expected_status: int,
) -> None:
    """HTTP 读取和服务端校验共用应用配置，拒绝超限原件且不截断后成功保存。"""
    agent = ScriptAgent()
    agent.cfg = replace(settings, chat=replace(settings.chat, max_attachment_bytes=max_bytes))
    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        response = await client.post(
            "/api/v1/attachments", headers=headers,
            data={"conversation_id": conv, "sha256": SHA}, files={"file": ("notes.md", DATA)},
        )
        assert response.status_code == expected_status
        async with AsyncSession(test_engine) as session:
            rows = (await session.exec(select(Attachment))).all()
            assert len(rows) == (1 if expected_status == 200 else 0)


def test_attachment_types_share_supported_extensions() -> None:
    """所有支持格式的大小写分类与上传校验一致，不支持类型仍被拒绝。"""
    expected = {
        ".doc": "doc",
        ".docx": "docx",
        ".pdf": "pdf",
        **dict.fromkeys(".txt .md .log .csv .json .yaml .yml .toml .ini .xml .py .go .js .ts .sql".split(), "text"),
        ".png": "image",
        ".jpg": "image",
        ".jpeg": "image",
        ".webp": "image",
        ".gif": "image",
    }
    assert storage_mod.SUPPORTED_EXTS == set(expected)
    for ext, kind in expected.items():
        for suffix in (ext, ext.upper()):
            assert storage_mod.get_attachment_kind(suffix) == kind
            if kind == "text":
                assert storage_mod.validate_upload("文件" + suffix, DATA, SHA) == ext
            else:
                with pytest.raises(InvalidUploadError):
                    storage_mod.validate_upload("文件" + suffix, DATA, SHA)
    for ext in ("", ".exe", ".bin"):
        assert storage_mod.get_attachment_kind(ext) == "unknown"
        with pytest.raises(InvalidUploadError, match="不支持的文件类型"):
            storage_mod.validate_upload("文件" + ext, DATA, SHA)


async def upload(
    service: ChatService, session: AsyncSession, user: str, conv: str, **changes: Any
) -> Any:
    """提交一份默认合法附件，允许覆盖边界测试参数。"""
    values = dict(user_id=user, conversation_id=conv, filename="原件.MD", data=DATA, sha256=SHA)
    values.update(changes)
    return await service.upload_attachment(session, **values)


async def test_dedup_restore_and_parse_cache(
    db_session: AsyncSession, temp_roots: tuple[Path, Path]
) -> None:
    """相同内容复用 ID、名称和解析缓存，丢失或损坏原件可原子恢复。"""
    ws, mem = temp_roots
    agent = ScriptAgent()
    agent.cfg = replace(settings, chat_workspace_dir=ws, memory_dir=temp_roots[1])
    service = ChatService(agent=agent)
    conv = await repo.create_conversation(db_session, "u", "附件")
    conv_id = conv.id
    first = await upload(service, db_session, "u", conv_id)
    att = await db_session.get(Attachment, first.id)
    original = get_attachment_path(att, ws / "u" / conv_id)
    assert original.relative_to(ws).as_posix() == f"u/{conv_id}/attachments/{first.id}.md"
    extracted = ws / "u" / conv_id / att.extracted_path
    extracted.write_text("已解析缓存")
    att.text_length = len("已解析缓存")
    db_session.add(att)
    await db_session.commit()
    assert (await upload(service, db_session, "u", conv_id, filename="改名.md")).id == first.id
    hit = await service.lookup_attachment(
        db_session, user_id="u", conversation_id=conv_id, sha256=SHA, size=len(DATA)
    )
    assert hit.filename == "原件.MD" and hit.text_length == len("已解析缓存")
    for damage in (None, b"wrong bytes"):
        if damage is None:
            original.unlink()
        else:
            original.write_bytes(damage)
        assert (
            await service.lookup_attachment(
                db_session, user_id="u", conversation_id=conv_id, sha256=SHA, size=len(DATA)
            )
            is None
        )
        restored = await upload(service, db_session, "u", conv_id)
        assert restored.id == first.id and original.read_bytes() == DATA
        assert restored.text_length == len("已解析缓存")
    message = await build_user_message(
        [{"type": "text", "text": "读取"}, {"type": "file", "attachment_id": att.id}],
        workspace_dir=ws / "u" / conv_id, attachments={att.id: att}, text_budget=4000,
    )
    assert "/attachments/" + Path(att.stored).name in str(message.content)
    assert "已解析缓存" in str(message.content)
    assert len((await db_session.exec(select(Attachment))).all()) == 1


async def test_dedup_scope_and_ownership(
    db_session: AsyncSession, temp_roots: tuple[Path, Path]
) -> None:
    """相同字节不能跨用户、跨会话复用，查询前严格验证会话归属。"""
    agent = ScriptAgent()
    agent.cfg = replace(settings, chat_workspace_dir=temp_roots[0], memory_dir=temp_roots[1])
    service = ChatService(agent=agent)
    ids = []
    for user in ("u", "u", "other"):
        conv = await repo.create_conversation(db_session, user)
        ids.append((await upload(service, db_session, user, conv.id)).id)
    assert len(set(ids)) == 3
    with pytest.raises(repo.ConversationNotFoundError):
        await service.lookup_attachment(
            db_session, user_id="u", conversation_id=conv.id, sha256=SHA, size=len(DATA)
        )


async def test_attachment_references_normalize_once_and_preserve_ownership(
    test_engine: Any, temp_roots: tuple[Path, Path]
) -> None:
    """真实 HTTP 验证内容块附件顺序、元数据装配与缺失及越权拒绝。"""
    agent = ScriptAgent()
    async with make_test_client(
        agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]
    ) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        attachments = []
        for filename in ("first.md", "second.md"):
            data = filename.encode()
            response = await client.post(
                "/api/v1/attachments",
                headers=headers,
                data={"conversation_id": conv, "sha256": hashlib.sha256(data).hexdigest()},
                files={"file": (filename, data)},
            )
            assert response.status_code == 200
            attachments.append(response.json()["data"]["id"])
        first, second = attachments
        url = f"/api/v1/conversations/{conv}/runs"
        response = await run_to_end(client, 
            url,
            headers=headers,
            json={'action': 'send', 'content': [{'type': 'text', 'text': "读取附件"}] + [{ 'type': 'file', 'attachment_id': aid} for aid in [second, first]]},
        )
        assert response.status_code == 200 and len(agent.inputs) == 1
        history = (await client.get(url.removesuffix("/runs") + "/messages", headers=headers)).json()["data"]
        assert [block["attachment_id"] for block in history[0]["content"] if block["type"] == "file"] == [second, first]
        assert [block["attachment"]["id"] for block in history[0]["content"] if block["type"] == "file"] == [second, first]
        prompt = str(agent.inputs[0][-1].content)
        assert prompt.index('second.md') < prompt.index('first.md')

        async with AsyncSession(test_engine, expire_on_commit=False) as session:
            user_id = agent.principals[0].user_id
            other_conv = await repo.create_conversation(session, user_id)
            other_user_conv = await repo.create_conversation(session, "another-user")
            agent = agent
            agent.cfg = replace(settings, chat_workspace_dir=temp_roots[0], memory_dir=temp_roots[1])
            service = ChatService(agent=agent)
            cross_session = await upload(service, session, user_id, other_conv.id)
            cross_user = await upload(service, session, "another-user", other_user_conv.id)
            rows = await repo.find_attachments(
                session, conv, [second, first, second, "missing"]
            )
            assert [row.id for row in rows] == [second, first]
        for invalid in ("missing", cross_session.id, cross_user.id):
            response = await run_to_end(client, 
                url, headers=headers, json={'action': 'send', 'content': [{'type': 'text', 'text': "禁止执行"}] + [{ 'type': 'file', 'attachment_id': aid} for aid in [invalid]]}
            )
            assert response.status_code == 400 and len(agent.inputs) == 1


@pytest.mark.parametrize(
    "changes", [{"sha256": "0" * 64}, {"sha256": "bad"}, {"data": b""}, {"filename": "run.exe"}]
)
async def test_invalid_upload_does_not_write(
    db_session: AsyncSession, temp_roots: tuple[Path, Path], changes: dict[str, Any]
) -> None:
    """摘要、格式或内容校验失败不创建附件原件或记录。"""
    agent = ScriptAgent()
    agent.cfg = replace(settings, chat_workspace_dir=temp_roots[0], memory_dir=temp_roots[1])
    service = ChatService(agent=agent)
    conv = await repo.create_conversation(db_session, "u")
    with pytest.raises(InvalidUploadError):
        await upload(service, db_session, "u", conv.id, **changes)
    assert not list(temp_roots[0].rglob("attachments/*"))
    assert not (await db_session.exec(select(Attachment))).all()


def test_docx_extraction_preserves_tables_between_sections() -> None:
    """表格保留在所属标题之后，后续正文和另一章节仍按原始顺序排列。"""
    doc = Document()
    doc.add_heading("第一节", level=1)
    doc.add_paragraph("表格前")
    doc.add_table(rows=1, cols=1).cell(0, 0).text = "第一节数据"
    doc.add_paragraph("表格后")
    doc.add_heading("第二节", level=1)
    doc.add_paragraph("第二节正文")
    buffer = BytesIO()
    doc.save(buffer)
    assert storage_mod.extract_document_text(".docx", buffer.getvalue(), timeout=30).splitlines() == [
        "# 第一节", "表格前", "第一节数据", "表格后", "# 第二节", "第二节正文",
    ]


async def test_doc_converter_timeout_preserves_original_and_warning(
    db_session: AsyncSession, temp_roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """上传期提取超时仍保存原件，提问时使用警告而不重新提取。"""
    agent = ScriptAgent()
    agent.cfg = replace(settings, chat_workspace_dir=temp_roots[0], memory_dir=temp_roots[1])
    service = ChatService(agent=agent)
    conv = await repo.create_conversation(db_session, "u")
    data = bytes.fromhex("D0CF11E0A1B11AE1") + DATA

    def timeout(command: list[str], **kwargs: Any) -> Any:
        """在外部转换器边界模拟超时。"""
        raise subprocess.TimeoutExpired(command, 30)

    monkeypatch.setattr(storage_mod.shutil, "which", lambda name: "/test/converter")
    monkeypatch.setattr(storage_mod.subprocess, "run", timeout)
    response = await upload(service, db_session, "u", conv.id, filename="sample.doc",
                            data=data, sha256=hashlib.sha256(data).hexdigest())
    attachment = await db_session.get(Attachment, response.id)
    workspace = temp_roots[0] / "u" / conv.id
    assert response.extract_error and get_attachment_path(attachment, workspace).read_bytes() == data
    assert response.text_length == 0
    message = await build_user_message(
        [{"type": "file", "attachment_id": attachment.id}], attachments={attachment.id: attachment},
        workspace_dir=workspace, text_budget=4000,
    )
    assert response.extract_error in str(message.content)
    assert all(path.is_relative_to(workspace) for path in workspace.rglob("*"))


async def test_commit_failure_only_removes_candidate(
    db_session: AsyncSession, temp_roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """提交失败回滚新记录且清理候选原件，不影响已经存在的附件。"""
    ws, _ = temp_roots
    agent = ScriptAgent()
    agent.cfg = replace(settings, chat_workspace_dir=ws, memory_dir=temp_roots[1])
    service = ChatService(agent=agent)
    conv = await repo.create_conversation(db_session, "u")
    conv_id = conv.id
    first = await upload(service, db_session, "u", conv_id)
    existing = get_attachment_path(await db_session.get(Attachment, first.id), ws / "u" / conv_id)
    commit = db_session.commit
    calls = 0

    async def fail_second_commit() -> None:
        """模拟新附件元数据提交失败，授权查询仍成功。"""
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("commit failed")
        await commit()

    monkeypatch.setattr(db_session, "commit", fail_second_commit)
    new = b"other content"
    with pytest.raises(RuntimeError, match="commit failed"):
        await upload(
            service, db_session, "u", conv_id, data=new, sha256=hashlib.sha256(new).hexdigest()
        )
    assert existing.read_bytes() == DATA
    assert {path.name for path in existing.parent.iterdir()} == {existing.name, existing.stem + ".extracted.md"}
    assert len((await db_session.exec(select(Attachment))).all()) == 1


async def test_concurrent_first_uploads_use_unique_constraint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """独立连接并发首传由真实唯一约束收敛，冲突候选文件被清理。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'race.db'}")
    agent = ScriptAgent()
    agent.cfg = replace(settings, chat_workspace_dir=tmp_path / "chat", memory_dir=tmp_path / "memory")
    service = ChatService(agent=agent)
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        conv = await repo.create_conversation(session, "u")
        conv_id = conv.id
        await session.commit()
    original_find = repo.find_attachment_by_hash
    barrier = asyncio.Barrier(2)
    seen: set[int] = set()

    async def find(session: AsyncSession, conv: str, sha: str) -> Attachment | None:
        """让两个首次查询同时未命中，确定触发数据库冲突路径。"""
        result = await original_find(session, conv, sha)
        if id(session) not in seen:
            seen.add(id(session))
            await barrier.wait()
        return result

    monkeypatch.setattr(repo, "find_attachment_by_hash", find)

    async def send() -> Any:
        """通过独立事务上传相同内容。"""
        async with AsyncSession(engine, expire_on_commit=False) as session:
            return await upload(service, session, "u", conv_id)

    try:
        first, second = await asyncio.gather(send(), send())
        assert first.id == second.id
        async with AsyncSession(engine) as session:
            assert len((await session.exec(select(Attachment))).all()) == 1
        files = list((tmp_path / "chat").rglob("*.md"))
        assert len(files) == 2
        assert sum(path.read_bytes() == DATA for path in files) == 2
    finally:
        await engine.dispose()


async def test_http_lookup_upload_and_history_download(
    test_engine: Any, temp_roots: tuple[Path, Path]
) -> None:
    """真实 HTTP 验证 multipart 摘要必填、未命中、复用和附件下载路径。"""
    async with make_test_client(
        agent=ScriptAgent(), workspace_root=temp_roots[0], memory_root=temp_roots[1]
    ) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        payload = {"conversation_id": conv, "sha256": SHA, "size": len(DATA)}
        assert (
            await client.post("/api/v1/attachments/lookup", headers=headers, json=payload)
        ).json()["data"] == {"attachment": None}
        missing = await client.post(
            "/api/v1/attachments",
            headers=headers,
            data={"conversation_id": conv},
            files={"file": ("原件.MD", DATA)},
        )
        assert missing.status_code == 400
        bad = await client.post(
            "/api/v1/attachments",
            headers=headers,
            data={"conversation_id": conv, "sha256": "0" * 64},
            files={"file": ("原件.MD", DATA)},
        )
        assert bad.status_code == 400
        response = await client.post(
            "/api/v1/attachments",
            headers=headers,
            data={"conversation_id": conv, "sha256": SHA},
            files={"file": ("原件.MD", DATA)},
        )
        assert response.status_code == 200
        att = response.json()["data"]
        hit = (
            await client.post("/api/v1/attachments/lookup", headers=headers, json=payload)
        ).json()["data"]["attachment"]
        assert att["id"] == hit["id"]
        assert (await client.get(att["download_url"], headers=headers)).content == DATA
        assert (await client.get(f"/api/v1/conversations/{conv}/outputs", headers=headers)).json()[
            "data"
        ] == []


async def test_top_level_output_http_downloads(
    test_engine: Any, temp_roots: tuple[Path, Path]
) -> None:
    """只列举并按路径下载 output 顶层中文成品；嵌套工程、隐藏项、.temp、草稿和附件不会混入。"""
    async with make_test_client(
        agent=ScriptAgent(), workspace_root=temp_roots[0], memory_root=temp_roots[1]
    ) as client:
        headers = await login(client)
        created = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]
        conv = created["id"]
        async with AsyncSession(test_engine, expire_on_commit=False) as session:
            row = await session.get(repo.Conversation, conv)
            directory = temp_roots[0] / row.user_id / conv
        for name in [
            "output/学习报告.md",
            "output/课程讲义.md",
            "output/工程/index.html",
            "output/.hidden/raw.md",
            ".temp/video/index.html",
            "attachments/原件.md",
            "script.cjs",
        ]:
            path = directory / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(name)
        files = (await client.get(f"/api/v1/conversations/{conv}/outputs", headers=headers)).json()[
            "data"
        ]
        assert {item["path"] for item in files} == {"学习报告.md", "课程讲义.md"}
        assert len({item["download_url"] for item in files}) == 2
        for item in files:
            response = await client.get(item["download_url"], headers=headers)
            assert response.text == f"output/{item['path']}"
            assert "filename*=utf-8''" in response.headers["content-disposition"].lower()


async def test_cancelled_upload_waits_for_disk_then_cleans_candidate(
    db_session: AsyncSession,
    temp_roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """取消上传先等待实际磁盘写入，再回滚清理，防止后台线程留下孤儿文件。"""
    import threading

    from app.attachments import storage

    started, release = threading.Event(), threading.Event()
    write = storage.write_atomic

    def slow_write(path: Path, data: bytes) -> None:
        """在磁盘写入前等待测试释放。"""
        started.set()
        assert release.wait(2)
        write(path, data)

    monkeypatch.setattr(storage, "write_atomic", slow_write)
    agent = ScriptAgent()
    agent.cfg = replace(settings, chat_workspace_dir=temp_roots[0], memory_dir=temp_roots[1])
    service = ChatService(agent=agent)
    conv = await repo.create_conversation(db_session, "u")
    task = asyncio.create_task(upload(service, db_session, "u", conv.id))
    assert await asyncio.to_thread(started.wait, 2)
    task.cancel()
    await asyncio.sleep(0.01)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not list(temp_roots[0].rglob("attachments/*"))
    assert not (await db_session.exec(select(Attachment))).all()


async def test_restore_replace_failure_preserves_original(
    db_session: AsyncSession,
    temp_roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """恢复原件的替换失败保留原记录、现存字节及解析缓存，并清理临时文件。"""
    import os

    agent = ScriptAgent()
    agent.cfg = replace(settings, chat_workspace_dir=temp_roots[0], memory_dir=temp_roots[1])
    service = ChatService(agent=agent)
    conv = await repo.create_conversation(db_session, "u")
    response = await upload(service, db_session, "u", conv.id)
    att = await db_session.get(Attachment, response.id)
    original = get_attachment_path(att, temp_roots[0] / "u" / conv.id)
    original.write_bytes(b"damaged")

    def fail_replace(source: Path, target: Path) -> None:
        """模拟原子替换发生磁盘错误。"""
        raise OSError("disk failure")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError, match="disk failure"):
        await upload(service, db_session, "u", conv.id)
    assert original.read_bytes() == b"damaged"
    assert not list(original.parent.glob(".upload-*"))
    assert len((await db_session.exec(select(Attachment))).all()) == 1


def test_doc_converter_keeps_exit_code_and_stderr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """DOC 转换失败保留可定位的退出码和 stderr，不暴露文档正文。"""
    import subprocess

    from app.attachments import storage
    from app.logger import error_reason

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        """模拟转换器失败，避免调用宿主转换工具。"""
        raise subprocess.CalledProcessError(27, command, "private document body", "converter root cause")

    monkeypatch.setattr(storage.shutil, "which", lambda name: "/test/converter")
    monkeypatch.setattr(storage.subprocess, "run", run)
    with pytest.raises(subprocess.CalledProcessError) as raised:
        storage.extract_document_text(".doc", b"test document", temp_dir=tmp_path, timeout=1)
    reason = error_reason(raised.value)
    assert "27" in reason and "converter root cause" in reason
    assert "private document body" not in reason
