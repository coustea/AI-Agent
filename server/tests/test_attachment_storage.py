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

from app.chat import repo
from app.chat.attachments import storage as storage_mod
from app.chat.attachments.pipeline import _prepare_attachment
from app.chat.attachments.storage import InvalidUploadError, get_attachment_path
from app.chat.context import prepare_turn
from app.chat.service import ChatService
from app.chat.workspace import ChatPrincipal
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
    service = ChatService(agent=ScriptAgent(), workspace_root=ws)
    conv = await repo.create_conversation(db_session, "u", "附件")
    conv_id = conv.id
    first = await upload(service, db_session, "u", conv_id)
    att = await db_session.get(Attachment, first.id)
    original = get_attachment_path(att, ws)
    assert original.relative_to(ws).as_posix() == f"u/{conv_id}/attachments/{first.id}.md"
    att.text = "已解析缓存"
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
    prepared = await prepare_turn(
        db_session,
        principal=ChatPrincipal("u", conv_id, ws / "u" / conv_id, mem / "u"),
        history=[],
        question="读取",
        attachments=[att],
        cfg=service.cfg,
    )
    assert "/attachments/" + Path(att.stored).name in str(prepared.messages[-1].content)
    assert "已解析缓存" in str(prepared.messages[-1].content)
    assert len((await db_session.exec(select(Attachment))).all()) == 1


async def test_dedup_scope_and_ownership(
    db_session: AsyncSession, temp_roots: tuple[Path, Path]
) -> None:
    """相同字节不能跨用户、跨会话复用，查询前严格验证会话归属。"""
    service = ChatService(agent=ScriptAgent(), workspace_root=temp_roots[0])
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
    """真实 HTTP 验证空白和重复 ID 规范化、附件顺序与缺失及越权拒绝。"""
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
            json={"content": "读取附件", "attachment_ids": [f" {second} ", first, second, "  "]},
        )
        assert response.status_code == 200 and len(agent.inputs) == 1
        history = (await client.get(url.removesuffix("/runs") + "/messages", headers=headers)).json()["data"]
        assert history[0]["attachment_ids"] == [second, first]
        assert [att["id"] for att in history[0]["attachments"]] == [second, first]
        prompt = str(agent.inputs[0].messages[-1].content)
        assert prompt.index('name="second.md"') < prompt.index('name="first.md"')

        async with AsyncSession(test_engine, expire_on_commit=False) as session:
            user_id = agent.inputs[0].principal.user_id
            other_conv = await repo.create_conversation(session, user_id)
            other_user_conv = await repo.create_conversation(session, "another-user")
            service = ChatService(agent=agent, workspace_root=temp_roots[0])
            cross_session = await upload(service, session, user_id, other_conv.id)
            cross_user = await upload(service, session, "another-user", other_user_conv.id)
            rows = await repo.find_attachments(
                session, user_id, conv, [second, first, second, "missing"]
            )
            assert [row.id for row in rows] == [second, first]
        for invalid in ("missing", cross_session.id, cross_user.id):
            response = await run_to_end(client, 
                url, headers=headers, json={"content": "禁止执行", "attachment_ids": [invalid]}
            )
            assert response.status_code == 400 and len(agent.inputs) == 1


@pytest.mark.parametrize(
    "changes", [{"sha256": "0" * 64}, {"sha256": "bad"}, {"data": b""}, {"filename": "run.exe"}]
)
async def test_invalid_upload_does_not_write(
    db_session: AsyncSession, temp_roots: tuple[Path, Path], changes: dict[str, Any]
) -> None:
    """摘要、格式或内容校验失败不创建附件原件或记录。"""
    service = ChatService(agent=ScriptAgent(), workspace_root=temp_roots[0])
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


@pytest.mark.parametrize("stored", ["../outside.md", "/etc/passwd", "missing.md"])
async def test_unreadable_attachment_degrades_without_aborting_turn(
    db_session: AsyncSession, temp_roots: tuple[Path, Path], stored: str,
) -> None:
    """非法路径和丢失原件只标记附件不可用，不重新解析路径后终止整轮提问。"""
    service = ChatService(agent=ScriptAgent(), workspace_root=temp_roots[0])
    conv = await repo.create_conversation(db_session, "u")
    response = await upload(service, db_session, "u", conv.id)
    attachment = await db_session.get(Attachment, response.id)
    attachment.stored = f"u/{conv.id}/attachments/missing.md" if stored == "missing.md" else stored
    principal = ChatPrincipal("u", conv.id, temp_roots[0] / "u" / conv.id, temp_roots[1] / "u")
    prepared, update = await _prepare_attachment(
        attachment, principal=principal, question="请读取", cfg=service.cfg,
        text_budget=4000,
    )
    assert prepared.status == ("original_missing" if stored == "missing.md" else "read_failed")
    assert prepared.body and not update


async def test_doc_converter_timeout_does_not_abort_turn(
    db_session: AsyncSession, temp_roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """外部 DOC 转换器超时进入附件解析失败分支，原件仍保留供后续处理。"""
    service = ChatService(agent=ScriptAgent(), workspace_root=temp_roots[0])
    conv = await repo.create_conversation(db_session, "u")
    data = bytes.fromhex("D0CF11E0A1B11AE1") + DATA
    response = await upload(service, db_session, "u", conv.id, filename="sample.doc",
                            data=data, sha256=hashlib.sha256(data).hexdigest())
    attachment = await db_session.get(Attachment, response.id)

    def timeout(command: list[str], **kwargs: Any) -> Any:
        """在实际转换器边界注入超时，不调用宿主机应用。"""
        raise subprocess.TimeoutExpired(command, 30)

    def converter(name: str) -> str:
        """提供隔离的转换器路径。"""
        return "/test/converter"

    monkeypatch.setattr(storage_mod.shutil, "which", converter)
    monkeypatch.setattr(storage_mod.subprocess, "run", timeout)
    principal = ChatPrincipal("u", conv.id, temp_roots[0] / "u" / conv.id, temp_roots[1] / "u")
    prepared, update = await _prepare_attachment(
        attachment, principal=principal, question="提取文本", cfg=service.cfg,
        text_budget=4000,
    )
    assert prepared.status == "extraction_failed" and "转换超时" in prepared.body
    assert update is None
    assert get_attachment_path(attachment, temp_roots[0]).read_bytes() == data


async def test_attachment_removed_during_read_does_not_cache_io_error(
    db_session: AsyncSession, temp_roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """存在性检查后的读取失败应降级，瞬时 I/O 错误不写入永久解析缓存。"""
    service = ChatService(agent=ScriptAgent(), workspace_root=temp_roots[0])
    conv = await repo.create_conversation(db_session, "u")
    response = await upload(service, db_session, "u", conv.id)
    attachment = await db_session.get(Attachment, response.id)

    def missing(path: Path) -> bytes:
        """模拟文件在检查后被移走。"""
        raise FileNotFoundError("文件已移走")

    monkeypatch.setattr(Path, "read_bytes", missing)
    principal = ChatPrincipal("u", conv.id, temp_roots[0] / "u" / conv.id, temp_roots[1] / "u")
    prepared, update = await _prepare_attachment(
        attachment, principal=principal, question="提取文本", cfg=service.cfg,
        text_budget=4000,
    )
    assert prepared.status == "read_failed" and update is None


async def test_commit_failure_only_removes_candidate(
    db_session: AsyncSession, temp_roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """提交失败回滚新记录且清理候选原件，不影响已经存在的附件。"""
    ws, _ = temp_roots
    service = ChatService(agent=ScriptAgent(), workspace_root=ws)
    conv = await repo.create_conversation(db_session, "u")
    conv_id = conv.id
    first = await upload(service, db_session, "u", conv_id)
    existing = get_attachment_path(await db_session.get(Attachment, first.id), ws)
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
    assert list(existing.parent.iterdir()) == [existing]
    assert len((await db_session.exec(select(Attachment))).all()) == 1


async def test_concurrent_first_uploads_use_unique_constraint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """独立连接并发首传由真实唯一约束收敛，冲突候选文件被清理。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'race.db'}")
    service = ChatService(agent=ScriptAgent(), workspace_root=tmp_path / "chat")
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        conv = await repo.create_conversation(session, "u")
        conv_id = conv.id
        await session.commit()
    original_find = repo.find_attachment_by_hash
    barrier = asyncio.Barrier(2)
    seen: set[int] = set()

    async def find(session: AsyncSession, user: str, conv: str, sha: str) -> Attachment | None:
        """让两个首次查询同时未命中，确定触发数据库冲突路径。"""
        result = await original_find(session, user, conv, sha)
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
        assert len(files) == 1 and files[0].read_bytes() == DATA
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

    from app.chat.attachments import storage

    started, release = threading.Event(), threading.Event()
    write = storage.write_atomic

    def slow_write(path: Path, data: bytes) -> None:
        """在磁盘写入前等待测试释放。"""
        started.set()
        assert release.wait(2)
        write(path, data)

    monkeypatch.setattr(storage, "write_atomic", slow_write)
    service = ChatService(agent=ScriptAgent(), workspace_root=temp_roots[0])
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

    service = ChatService(agent=ScriptAgent(), workspace_root=temp_roots[0])
    conv = await repo.create_conversation(db_session, "u")
    response = await upload(service, db_session, "u", conv.id)
    att = await db_session.get(Attachment, response.id)
    original = get_attachment_path(att, temp_roots[0])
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


def test_doc_converter_keeps_exit_code_and_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    """DOC 转换失败保留可定位的退出码和 stderr，不暴露文档正文。"""
    import subprocess

    from app.chat.attachments import storage
    from app.logger import error_reason

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        """模拟转换器失败，避免调用宿主转换工具。"""
        return subprocess.CompletedProcess(command, 27, "private document body", "converter root cause")

    monkeypatch.setattr(storage.shutil, "which", lambda name: "/test/converter")
    monkeypatch.setattr(storage.subprocess, "run", run)
    with pytest.raises(subprocess.CalledProcessError) as raised:
        storage.extract_document_text(".doc", b"test document", timeout=1)
    reason = error_reason(raised.value)
    assert "27" in reason and "converter root cause" in reason
    assert "private document body" not in reason
