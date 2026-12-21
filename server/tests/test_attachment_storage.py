"""附件摘要去重、原件恢复、事务清理和 HTTP 权限的隔离验收。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
from io import BytesIO
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from docx import Document
from langchain_core.tools import ToolException
from sqlalchemy.ext.asyncio import create_async_engine
from sqlmodel import SQLModel, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.agent.execution.contracts import AgentRunContext, ChatPrincipal, tool_scope
from app.agent.tools.attachments import list_attachments, read_document
from app.repositories import chat as repo
from app.services.chat import build_user_message
from app.services.runs import RunToolBridge
from app.storage import files as storage_mod
from app.storage.documents import READ_PAGE_BYTES
from app.storage.files import AttachmentMeta, InvalidUploadError
from app.storage.workspace import UnsafePathError, read_verified_bytes, safe_join
from app.services import chat as attachments_service
from app.models import Attachment
from app.core.config import settings
from tests.conftest import make_test_client, run_to_end
from tests.test_chat_api_sse import ScriptAgent, login

DATA = b"# original notes"
SHA = hashlib.sha256(DATA).hexdigest()


def _parse_page(content: str) -> tuple[int | None, int, str]:
    """解析 read_document 的纯文本页头，返回下一页游标、总字节数与正文。"""
    header, separator, body = content.partition("\n")
    assert separator == "\n" and header.startswith("@@ ") and header.endswith(" @@")
    fields = dict(part.strip().split("=", 1) for part in header[3:-3].split("|"))
    assert set(fields) == {"next_offset", "total_bytes"}
    next_offset = None if fields["next_offset"] == "null" else int(fields["next_offset"])
    return next_offset, int(fields["total_bytes"]), body


def _tool_context(execution: Any, *, workspace_dir: Path, memory_dir: Path) -> AgentRunContext:
    """构造绑定真实只读附件桥与工作区路径的测试运行上下文。"""
    return AgentRunContext(
        principal=ChatPrincipal(execution.user_id, execution.conversation_id, workspace_dir, memory_dir),
        cfg=settings,
        reasoning="off",
        tools=RunToolBridge(execution),
    )


def attachment_meta(attachment: Attachment) -> AttachmentMeta:
    """把测试中的 ORM 附件转换为服务层消息组装元数据。"""
    return AttachmentMeta(
        attachment_id=attachment.id,
        filename=attachment.filename,
        kind=attachment.kind,
        mime=attachment.mime,
        stored=attachment.stored,
        sha256=attachment.sha256,
        extracted_path=attachment.extracted_path or None,
        text_length=attachment.text_length,
        extract_error=attachment.extract_error or None,
    )


@pytest.mark.parametrize("max_bytes,expected_status", [(4, 400), (1024, 200)])
async def test_attachment_limit_uses_application_config(
    test_engine: Any, temp_roots: tuple[Path, Path], max_bytes: int, expected_status: int,
) -> None:
    """HTTP 读取和服务端大小上限共用应用配置，拒绝超限原件且不截断后成功保存。"""
    agent = ScriptAgent()
    agent.cfg = replace(settings, chat=replace(settings.chat, max_attachment_bytes=max_bytes))
    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        response = await client.post(
            "/api/v1/attachments", headers=headers,
            data={"conversation_id": conv}, files={"file": ("notes.md", DATA)},
        )
        assert response.status_code == expected_status
        async with AsyncSession(test_engine) as session:
            rows = (await session.exec(select(Attachment))).all()
            assert len(rows) == (1 if expected_status == 200 else 0)


def test_attachment_types_share_supported_extensions() -> None:
    """所有支持格式的大小写分类与上传类型分派一致，不支持类型仍被拒绝。"""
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
            assert storage_mod.validate_upload(
                "文件" + suffix, DATA, max_bytes=settings.chat.max_attachment_bytes,
            ) == ext
    for ext in ("", ".exe", ".bin"):
        assert storage_mod.get_attachment_kind(ext) == "unknown"
        with pytest.raises(InvalidUploadError, match="不支持的文件类型"):
            storage_mod.validate_upload("文件" + ext, DATA, max_bytes=settings.chat.max_attachment_bytes)


async def upload(
    cfg: Any, session: AsyncSession, user: str, conv: str, **changes: Any
) -> Any:
    """提交一份默认合法附件，允许覆盖边界测试参数。"""
    values = dict(user_id=user, conversation_id=conv, filename="原件.MD", data=DATA, cfg=cfg)
    values.update(changes)
    return await attachments_service.upload_attachment(session, **values)


async def test_dedup_reuses_existing_attachment_and_parse_cache(
    db_session: AsyncSession, temp_roots: tuple[Path, Path]
) -> None:
    """相同内容按数据库摘要复用 ID、名称和解析缓存，不重复写入原件。"""
    ws, mem = temp_roots
    cfg = replace(settings, chat_workspace_dir=ws, memory_dir=mem)
    conv = await repo.create_conversation(db_session, "u")
    conv_id = conv.id
    first = await upload(cfg, db_session, "u", conv_id)
    att = await db_session.get(Attachment, first.id)
    original = safe_join(ws / "u" / conv_id, att.stored)
    assert original.relative_to(ws).as_posix() == f"u/{conv_id}/attachments/{first.id}.md"
    extracted = ws / "u" / conv_id / att.extracted_path
    extracted.write_text("已解析缓存")
    att.text_length = len("已解析缓存")
    db_session.add(att)
    await db_session.commit()
    duplicate = await upload(cfg, db_session, "u", conv_id, filename="改名.md")
    assert duplicate.id == first.id and duplicate.filename == "原件.MD"
    hit = await attachments_service.lookup_attachment(
        db_session, user_id="u", conversation_id=conv_id, sha256=SHA
    )
    assert hit.filename == "原件.MD" and hit.text_length == len("已解析缓存")
    assert original.read_bytes() == DATA
    message = await build_user_message(
        [{"type": "text", "text": "读取"}, {"type": "file", "attachment_id": att.id}],
        workspace_dir=ws / "u" / conv_id, attachments={att.id: attachment_meta(att)},
        text_budget=4000,
    )
    assert "/attachments/" + Path(att.stored).name in str(message.text)
    assert "已解析缓存" in str(message.text)
    assert len((await db_session.exec(select(Attachment))).all()) == 1


async def test_dedup_scope_and_ownership(
    db_session: AsyncSession, temp_roots: tuple[Path, Path]
) -> None:
    """相同字节不能跨用户、跨会话复用，查询前严格验证会话归属。"""
    cfg = replace(settings, chat_workspace_dir=temp_roots[0], memory_dir=temp_roots[1])
    ids = []
    for user in ("u", "u", "other"):
        conv = await repo.create_conversation(db_session, user)
        ids.append((await upload(cfg, db_session, user, conv.id)).id)
    assert len(set(ids)) == 3
    with pytest.raises(repo.ConversationNotFoundError):
        await attachments_service.lookup_attachment(
            db_session, user_id="u", conversation_id=conv.id, sha256=SHA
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
                data={"conversation_id": conv},
                files={"file": (filename, data)},
            )
            assert response.status_code == 200
            attachments.append(response.json()["data"]["id"])
        first, second = attachments
        url = f"/api/v1/conversations/{conv}/runs"
        response = await run_to_end(client, 
            url,
            headers=headers,
            json={'action': 'send', 'content': [{'type': 'text', 'text': "读取附件"}] + [{ 'type': 'file', 'attachment_id': aid} for aid in [second, first]], 'reasoning': 'off'},
        )
        assert response.status_code == 200 and len(agent.inputs) == 1
        history = (await client.get(url.removesuffix("/runs") + "/messages", headers=headers)).json()["data"]
        assert [ref["attachment"]["id"] for ref in history[0]["attachments"]] == [second, first]
        prompt = str(agent.inputs[0][-1].content)
        assert prompt.index('second.md') < prompt.index('first.md')

        async with AsyncSession(test_engine, expire_on_commit=False) as session:
            user_id = agent.principals[0].user_id
            other_conv = await repo.create_conversation(session, user_id)
            other_user_conv = await repo.create_conversation(session, "another-user")
            cfg = replace(settings, chat_workspace_dir=temp_roots[0], memory_dir=temp_roots[1])
            cross_session = await upload(cfg, session, user_id, other_conv.id)
            cross_user = await upload(cfg, session, "another-user", other_user_conv.id)
            rows = await repo.find_attachments(
                session, conv, [second, first, second, "missing"]
            )
            assert [row.id for row in rows] == [second, first]
        for invalid in ("missing", cross_session.id, cross_user.id):
            response = await run_to_end(client, 
                url, headers=headers, json={'action': 'send', 'content': [{'type': 'text', 'text': "禁止执行"}] + [{ 'type': 'file', 'attachment_id': aid} for aid in [invalid]], 'reasoning': 'off'}
            )
            assert response.status_code == 400 and len(agent.inputs) == 1


@pytest.mark.parametrize("changes", [{"filename": "run.exe"}])
async def test_invalid_upload_does_not_write(
    db_session: AsyncSession, temp_roots: tuple[Path, Path], changes: dict[str, Any]
) -> None:
    """不支持的扩展名不创建附件原件或记录。"""
    cfg = replace(settings, chat_workspace_dir=temp_roots[0], memory_dir=temp_roots[1])
    conv = await repo.create_conversation(db_session, "u")
    with pytest.raises(InvalidUploadError):
        await upload(cfg, db_session, "u", conv.id, **changes)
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
    cfg = replace(settings, chat_workspace_dir=temp_roots[0], memory_dir=temp_roots[1])
    conv = await repo.create_conversation(db_session, "u")
    data = bytes.fromhex("D0CF11E0A1B11AE1") + DATA

    def timeout(command: list[str], **kwargs: Any) -> Any:
        """在外部转换器边界模拟超时。"""
        raise subprocess.TimeoutExpired(command, 30)

    monkeypatch.setattr(storage_mod.shutil, "which", lambda name: "/test/converter")
    monkeypatch.setattr(storage_mod.subprocess, "run", timeout)
    response = await upload(cfg, db_session, "u", conv.id, filename="sample.doc", data=data)
    attachment = await db_session.get(Attachment, response.id)
    workspace = temp_roots[0] / "u" / conv.id
    assert response.extract_error and safe_join(workspace, attachment.stored).read_bytes() == data
    assert response.text_length == 0
    message = await build_user_message(
        [{"type": "file", "attachment_id": attachment.id}],
        attachments={attachment.id: attachment_meta(attachment)},
        workspace_dir=workspace, text_budget=4000,
    )
    assert response.extract_error in str(message.text)
    assert all(path.is_relative_to(workspace) for path in workspace.rglob("*"))


async def test_commit_failure_only_removes_candidate(
    db_session: AsyncSession, temp_roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """提交失败回滚新记录且清理候选原件，不影响已经存在的附件。"""
    ws, mem = temp_roots
    cfg = replace(settings, chat_workspace_dir=ws, memory_dir=mem)
    conv = await repo.create_conversation(db_session, "u")
    conv_id = conv.id
    first = await upload(cfg, db_session, "u", conv_id)
    first_att = await db_session.get(Attachment, first.id)
    assert first_att is not None
    existing = safe_join(ws / "u" / conv_id, first_att.stored)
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
        await upload(cfg, db_session, "u", conv_id, data=new)
    assert existing.read_bytes() == DATA
    assert {path.name for path in existing.parent.iterdir()} == {existing.name, existing.stem + ".extracted.md"}
    assert len((await db_session.exec(select(Attachment))).all()) == 1


async def test_concurrent_first_uploads_use_unique_constraint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """独立连接并发首传由真实唯一约束收敛，冲突候选文件被清理。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'race.db'}")
    cfg = replace(settings, chat_workspace_dir=tmp_path / "chat", memory_dir=tmp_path / "memory")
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
            return await upload(cfg, session, "u", conv_id)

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
    """真实 HTTP 验证 multipart 上传、查重、复用和附件下载路径。"""
    async with make_test_client(
        agent=ScriptAgent(), workspace_root=temp_roots[0], memory_root=temp_roots[1]
    ) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        payload = {"conversation_id": conv, "sha256": SHA}
        assert (
            await client.post("/api/v1/attachments/lookup", headers=headers, json=payload)
        ).json()["data"] == {"attachment": None}
        response = await client.post(
            "/api/v1/attachments",
            headers=headers,
            data={"conversation_id": conv},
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


async def test_cancelled_upload_waits_for_disk_then_cleans_candidate(
    db_session: AsyncSession,
    temp_roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """取消上传先等待实际磁盘写入，再回滚清理，防止后台线程留下孤儿文件。"""
    import threading

    from app.services import chat as attachments_mod

    started, release = threading.Event(), threading.Event()
    write = attachments_mod.write_atomic

    def slow_write(path: Path, data: bytes, **kwargs: Any) -> None:
        """在磁盘写入前等待测试释放。"""
        started.set()
        assert release.wait(2)
        write(path, data, **kwargs)

    monkeypatch.setattr(attachments_mod, "write_atomic", slow_write)
    cfg = replace(settings, chat_workspace_dir=temp_roots[0], memory_dir=temp_roots[1])
    conv = await repo.create_conversation(db_session, "u")
    task = asyncio.create_task(upload(cfg, db_session, "u", conv.id))
    assert await asyncio.to_thread(started.wait, 2)
    task.cancel()
    await asyncio.sleep(0.01)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not list(temp_roots[0].rglob("attachments/*"))
    assert not (await db_session.exec(select(Attachment))).all()


async def test_duplicate_upload_short_circuits_without_rewriting_original(
    db_session: AsyncSession,
    temp_roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重复上传直接复用既有记录，不再触碰磁盘原件或解析缓存。"""
    cfg = replace(settings, chat_workspace_dir=temp_roots[0], memory_dir=temp_roots[1])
    conv = await repo.create_conversation(db_session, "u")
    response = await upload(cfg, db_session, "u", conv.id)
    att = await db_session.get(Attachment, response.id)
    original = safe_join(temp_roots[0] / "u" / conv.id, att.stored)
    before = original.read_bytes()
    from app.services import chat as attachments_mod

    writes = 0
    original_write = attachments_mod.write_atomic

    def counting_write(*args: Any, **kwargs: Any) -> Any:
        """记录重复上传期间是否再次写入磁盘。"""
        nonlocal writes
        writes += 1
        return original_write(*args, **kwargs)

    monkeypatch.setattr(attachments_mod, "write_atomic", counting_write)
    duplicate = await upload(cfg, db_session, "u", conv.id)
    assert duplicate.id == response.id and writes == 0
    assert original.read_bytes() == before
    assert len((await db_session.exec(select(Attachment))).all()) == 1


def test_doc_converter_keeps_exit_code_and_stderr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """DOC 转换失败保留可定位的退出码和 stderr，不暴露文档正文。"""
    import subprocess

    from app.storage import files as storage
    from app.core.logger import error_reason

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


async def test_list_and_read_sent_document_across_pages(
    db_session: AsyncSession, temp_roots: tuple[Path, Path],
) -> None:
    """列出并分页读取已发送文档：三角色无损续读长单行，未发送附件不可读。"""
    ws, memory = temp_roots
    cfg = replace(settings, chat_workspace_dir=ws, memory_dir=memory)
    conv = await repo.create_conversation(db_session, "u")
    body = "abc" + "文档📄" * 1600 + "\r\n结尾"
    sent = await upload(cfg, db_session, "u", conv.id, data=body.encode())
    unsent = await upload(cfg, db_session, "u", conv.id, data=b"unsent")
    run = await repo.create_run_turn(
        db_session, user_id="u", conversation_id=conv.id, action="send",
        attachment_refs=[{"attachment_id": sent.id, "block_index": 1}],
    )
    execution = await repo.claim_run(db_session, run.id)
    assert execution is not None and execution.latest_user_message_id is not None
    await db_session.commit()
    ctx = _tool_context(execution, workspace_dir=ws / "u" / conv.id, memory_dir=memory / "u")
    with tool_scope("tutor", ctx):
        listed = json.loads(await list_attachments.ainvoke({}))
    assert listed == [{
        "send_index": 1,
        "message_index": 1,
        "attachment_id": sent.id,
        "filename": sent.filename,
        "kind": "text",
        "path": f"/attachments/{sent.id}.extracted.md",
    }]
    assert unsent.id != sent.id
    fragments: list[str] = []
    offset: int | None = 0
    pages = 0
    roles = ("tutor", "worker", "explorer")
    total_bytes = len(body.encode())
    while offset is not None:
        role = roles[pages % len(roles)]
        with tool_scope(role, ctx):
            with pytest.raises(ToolException, match="不存在附件"):
                await read_document.ainvoke({"attachment_id": unsent.id})
            # 首次调用省略 offset，验证默认从正文开头读取。
            arguments = {"attachment_id": sent.id} if pages == 0 else {"attachment_id": sent.id, "offset": offset}
            page = await read_document.ainvoke(arguments)
        # 自定义工具结果超过 16,384 字符会被框架转存出上下文，纯文本页必须低于该阈值。
        assert len(page) < 16_384
        next_offset, reported_total, text = _parse_page(page)
        assert reported_total == total_bytes
        assert len(text.encode("utf-8")) <= READ_PAGE_BYTES
        fragments.append(text)
        assert next_offset is None or next_offset > offset
        offset = next_offset
        pages += 1
    assert pages >= 2
    assert "".join(fragments) == body
    with tool_scope("tutor", ctx):
        for invalid, reason in (
            (-1, "不能为负数"),
            (4, "字符边界"),  # 第 4 字节落在“文”字的 UTF-8 续字节上
            (total_bytes + 1, "超出正文范围"),
        ):
            with pytest.raises(ToolException, match=reason):
                await read_document.ainvoke({"attachment_id": sent.id, "offset": invalid})


async def test_list_attachments_returns_all_sends_in_order(
    db_session: AsyncSession, temp_roots: tuple[Path, Path],
) -> None:
    """列表工具按发送顺序返回全部记录（含重复与超过 10 条），排除未发送上传并给出可读路径。"""
    ws, memory = temp_roots
    cfg = replace(settings, chat_workspace_dir=ws, memory_dir=memory)
    conv = await repo.create_conversation(db_session, "u")
    image = await upload(cfg, db_session, "u", conv.id, filename="chart.png", data=b"\x89PNG\r\n\x1a\nchart")
    first_doc = await upload(cfg, db_session, "u", conv.id, filename="first.md", data=b"first doc")
    second_doc = await upload(cfg, db_session, "u", conv.id, filename="second.md", data=b"second doc")
    unsent_doc = await upload(cfg, db_session, "u", conv.id, filename="unsent.md", data=b"unsent doc")
    unsent_image = await upload(
        cfg, db_session, "u", conv.id, filename="unsent.png", data=b"\x89PNG\r\n\x1a\nunsent",
    )
    first_run = await repo.create_run_turn(
        db_session, user_id="u", conversation_id=conv.id, action="send", text="第一轮",
        attachment_refs=[
            {"attachment_id": image.id, "block_index": 1},
            {"attachment_id": first_doc.id, "block_index": 2},
        ],
    )
    first_run.active_key = None
    db_session.add(first_run)
    await db_session.commit()
    second_refs = [{"attachment_id": second_doc.id, "block_index": 1}] + [
        {"attachment_id": first_doc.id, "block_index": block}
        for block in range(2, 12)
    ]
    second_run = await repo.create_run_turn(
        db_session, user_id="u", conversation_id=conv.id, action="send", text="第二轮",
        attachment_refs=second_refs,
    )
    execution = await repo.claim_run(db_session, second_run.id)
    assert execution is not None
    await db_session.commit()
    ctx = _tool_context(execution, workspace_dir=ws / "u" / conv.id, memory_dir=memory / "u")
    with tool_scope("worker", ctx):
        items = json.loads(await list_attachments.ainvoke({}))
    assert len(items) == 13
    assert all(
        set(item) == {"send_index", "message_index", "attachment_id", "filename", "kind", "path"}
        for item in items
    )
    assert [item["send_index"] for item in items] == list(range(1, 14))
    assert items[0] == {
        "send_index": 1,
        "message_index": 1,
        "attachment_id": image.id,
        "filename": "chart.png",
        "kind": "image",
        "path": f"/attachments/{image.id}.png",
    }
    assert items[1] == {
        "send_index": 2,
        "message_index": 1,
        "attachment_id": first_doc.id,
        "filename": "first.md",
        "kind": "text",
        "path": f"/attachments/{first_doc.id}.extracted.md",
    }
    assert items[2]["message_index"] == 2 and items[2]["attachment_id"] == second_doc.id
    assert [item["attachment_id"] for item in items[3:]] == [first_doc.id] * 10
    assert all(item["message_index"] == 2 for item in items[2:])
    listed_ids = {item["attachment_id"] for item in items}
    assert unsent_doc.id not in listed_ids and unsent_image.id not in listed_ids


async def test_list_attachments_empty_conversation_returns_empty_array(
    db_session: AsyncSession, temp_roots: tuple[Path, Path],
) -> None:
    """无已发送附件的会话返回空 JSON 数组。"""
    ws, memory = temp_roots
    cfg = replace(settings, chat_workspace_dir=ws, memory_dir=memory)
    conv = await repo.create_conversation(db_session, "u")
    run = await repo.create_run_turn(
        db_session, user_id="u", conversation_id=conv.id, action="send", text="无附件提问",
    )
    execution = await repo.claim_run(db_session, run.id)
    assert execution is not None
    await db_session.commit()
    ctx = _tool_context(execution, workspace_dir=ws / "u" / conv.id, memory_dir=memory / "u")
    with tool_scope("explorer", ctx):
        assert json.loads(await list_attachments.ainvoke({})) == []


async def test_read_document_error_branches(
    db_session: AsyncSession, temp_roots: tuple[Path, Path],
) -> None:
    """图片、提取失败与缺失提取文件分别返回明确错误，不回退读取原件。"""
    ws, memory = temp_roots
    cfg = replace(settings, chat_workspace_dir=ws, memory_dir=memory)
    conv = await repo.create_conversation(db_session, "u")
    image = await upload(cfg, db_session, "u", conv.id, filename="pic.png", data=b"\x89PNG\r\n\x1a\npic")
    failed = await upload(cfg, db_session, "u", conv.id, filename="failed.md", data=b"failed source")
    missing = await upload(cfg, db_session, "u", conv.id, filename="missing.md", data=b"missing source")
    failed_row = await db_session.get(Attachment, failed.id)
    assert failed_row is not None
    failed_row.extracted_path = ""
    failed_row.extract_error = "文档提取失败（TimeoutExpired）"
    db_session.add(failed_row)
    await db_session.commit()
    (ws / "u" / conv.id / "attachments" / f"{missing.id}.extracted.md").unlink()
    run = await repo.create_run_turn(
        db_session, user_id="u", conversation_id=conv.id, action="send", text="错误分支",
        attachment_refs=[
            {"attachment_id": image.id, "block_index": 1},
            {"attachment_id": failed.id, "block_index": 2},
            {"attachment_id": missing.id, "block_index": 3},
        ],
    )
    execution = await repo.claim_run(db_session, run.id)
    assert execution is not None
    ctx = _tool_context(execution, workspace_dir=ws / "u" / conv.id, memory_dir=memory / "u")
    with tool_scope("tutor", ctx):
        with pytest.raises(ToolException, match="read_file 或 review"):
            await read_document.ainvoke({"attachment_id": image.id})
        with pytest.raises(ToolException, match="文档提取失败"):
            await read_document.ainvoke({"attachment_id": failed.id})
        with pytest.raises(ToolException, match="文档提取文件缺失"):
            await read_document.ainvoke({"attachment_id": missing.id})


async def test_verified_reads_reject_links_and_image_fallback(tmp_path: Path) -> None:
    """受验证读取拒绝符号链接与硬链接，图片原件被替换时降级为文字提示。"""
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    link = tmp_path / "link.md"
    link.symlink_to(outside)
    assert read_verified_bytes(outside) == b"secret"
    with pytest.raises(OSError):
        read_verified_bytes(link)
    hard = tmp_path / "hard.md"
    hard.hardlink_to(outside)
    with pytest.raises(UnsafePathError, match="多链接"):
        read_verified_bytes(hard)
    with pytest.raises(UnsafePathError, match="多链接"):
        read_verified_bytes(outside)

    workspace = tmp_path / "ws"
    attachments = workspace / "attachments"
    attachments.mkdir(parents=True)
    (attachments / "a.png").hardlink_to(outside)
    meta = AttachmentMeta(
        attachment_id="a", filename="a.png", kind="image", mime="image/png",
        stored="attachments/a.png", sha256="x",
    )
    message = await build_user_message(
        [{"type": "file", "attachment_id": "a"}],
        attachments={"a": meta}, workspace_dir=workspace, text_budget=2000,
    )
    assert all(block["type"] != "image" for block in message.content_blocks)
    assert "图片原件读取失败" in str(message.text)


async def test_over_budget_document_hint_uses_two_tools(tmp_path: Path) -> None:
    """超预算内联摘录与历史引用只提示现有两个附件工具，不再出现已删除的检索工具。"""
    workspace = tmp_path / "ws"
    attachments = workspace / "attachments"
    attachments.mkdir(parents=True)
    body = "互斥锁用于保护共享状态。" * 10
    (attachments / "a.extracted.md").write_text(body, encoding="utf-8")
    meta = AttachmentMeta(
        attachment_id="a", filename="a.txt", kind="text", mime="text/plain",
        stored="attachments/a.txt", sha256="x", extracted_path="attachments/a.extracted.md",
        text_length=len(body),
    )
    content = [{"type": "file", "attachment_id": "a"}]
    message = await build_user_message(
        content, attachments={"a": meta}, workspace_dir=workspace, text_budget=20,
    )
    text = str(message.text)
    assert "search_document" not in text
    assert "先调用 read_document(attachment_id)" in text
    assert "next_offset" in text and "grep" in text
    historical = await build_user_message(
        content, attachments={"a": meta}, workspace_dir=workspace,
        text_budget=20, expand_attachments=False,
    )
    assert "list_attachments" in str(historical.text) and "文档检索工具" not in str(historical.text)
