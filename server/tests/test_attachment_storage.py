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
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.agent.execution.contracts import AgentRunContext, ChatPrincipal, tool_scope
from app.agent.execution.history import build_history
from app.agent.tools.attachments import list_attachments, read_document
from app.chat_records import (
    ROLE_USER,
    AttachmentRecord,
    MessageHistory,
    MessageRow,
)
from app.repositories import conversation as conversation_repo
from app.repositories import runs as run_repo
from app.services import attachments as attachments_service
from app.services import messages as message_service
from app.storage import files as storage_mod
from app.storage.documents import READ_PAGE_BYTES
from app.storage.files import InvalidUploadError
from app.storage.workspace import UnsafePathError, read_verified_bytes, safe_join
from app.models import AgentRun, Attachment
from app.config.config import settings
from tests.conftest import make_test_client, run_to_end
from tests.test_chat_api_sse import ScriptAgent, login

DATA = b"# original notes"
SHA = hashlib.sha256(DATA).hexdigest()


async def _create_sent_run(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    content_blocks: list[dict[str, Any]],
) -> AgentRun:
    """按发送用例写入轮次、运行与用户消息，返回运行。"""
    turn, _ = await message_service.prepare_send_turn(
        session,
        user_id=user_id,
        conversation_id=conversation_id,
        content_blocks=content_blocks,
    )
    assert turn.id is not None
    run = await run_repo.create_run(
        session,
        user_id=user_id,
        conversation_id=conversation_id,
        turn_id=turn.id,
        action="send",
    )
    await message_service.append_message(
        session,
        user_id=user_id,
        conversation_id=conversation_id,
        turn_id=turn.id,
        run_id=run.id,
        role=ROLE_USER,
        content_blocks=content_blocks,
    )
    return run


async def _claim_with_history(
    session: AsyncSession, run: AgentRun,
) -> tuple[AgentRun, MessageHistory]:
    """领取运行并按本轮读取消息历史。"""
    claimed = await run_repo.claim_run(session, run.id)
    assert claimed is not None
    history = await message_service.load_history(
        session,
        user_id=claimed.user_id,
        conversation_id=claimed.conversation_id,
        max_turn_id=claimed.turn_id,
    )
    return claimed, history


def _parse_page(content: str) -> tuple[int | None, int, str]:
    """解析 read_document 的纯文本页头，返回下一页游标、总字节数与正文。"""
    header, separator, body = content.partition("\n")
    assert separator == "\n" and header.startswith("@@ ") and header.endswith(" @@")
    fields = dict(part.strip().split("=", 1) for part in header[3:-3].split("|"))
    assert set(fields) == {"next_offset", "total_bytes"}
    next_offset = None if fields["next_offset"] == "null" else int(fields["next_offset"])
    return next_offset, int(fields["total_bytes"]), body


def _tool_context(
    history: MessageHistory,
    *,
    user_id: str,
    conversation_id: str,
    workspace_dir: Path,
    memory_dir: Path,
) -> AgentRunContext:
    """构造绑定已加载历史的测试运行上下文。"""
    return AgentRunContext(
        principal=ChatPrincipal(user_id, conversation_id, workspace_dir, memory_dir),
        cfg=settings,
        history=history,
    )


def attachment_record(attachment: Attachment) -> AttachmentRecord:
    """把测试中的 ORM 附件转换为消息组装只读记录。"""
    return AttachmentRecord(
        id=attachment.id,
        filename=attachment.filename,
        kind=attachment.kind,
        mime=attachment.mime,
        size=attachment.size,
        stored=attachment.stored_path,
        extracted_path=attachment.extracted_path or None,
        text_length=attachment.text_length,
        extract_error=attachment.extract_error or None,
    )


async def build_user_message(
    blocks: list[dict[str, Any]],
    *,
    attachments: dict[str, AttachmentRecord],
    workspace_dir: Path,
    text_budget: int,
    vision: bool = True,
    turn_id: int = 1,
    history_turn_id: int = 1,
):
    """用单条用户消息行驱动真实历史构建。"""
    row = MessageRow(id=1, turn_id=turn_id, role=ROLE_USER, content_blocks=tuple(blocks))
    messages = await build_history(
        MessageHistory(messages=(row,), attachments=attachments, turn_id=history_turn_id),
        workspace_dir=workspace_dir,
        text_budget=text_budget,
        vision=vision,
    )
    return messages[0]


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
        ".xlsx": "xlsx",
        ".pptx": "pptx",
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
    conv = await conversation_repo.create_conversation(db_session, "u")
    conv_id = conv.id
    first = await upload(cfg, db_session, "u", conv_id)
    att = await db_session.get(Attachment, first.id)
    original = safe_join(ws / "u" / conv_id, att.stored_path)
    assert original.relative_to(ws).as_posix() == f"u/{conv_id}/attachments/{SHA[:2]}/{SHA}.md"
    extracted = ws / "u" / conv_id / att.extracted_path
    extracted.write_text("已解析缓存", encoding="utf-8")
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
        workspace_dir=ws / "u" / conv_id, attachments={att.id: attachment_record(att)},
        text_budget=4000,
    )
    assert att.stored_path in str(message.text)
    assert "已解析缓存" in str(message.text)
    assert len((await db_session.exec(select(Attachment))).all()) == 1


async def test_dedup_scope_and_ownership(
    db_session: AsyncSession, temp_roots: tuple[Path, Path]
) -> None:
    """相同字节不能跨用户、跨会话复用，查询前严格验证会话归属。"""
    cfg = replace(settings, chat_workspace_dir=temp_roots[0], memory_dir=temp_roots[1])
    ids = []
    for user in ("u", "u", "other"):
        conv = await conversation_repo.create_conversation(db_session, user)
        ids.append((await upload(cfg, db_session, user, conv.id)).id)
    assert len(set(ids)) == 3
    with pytest.raises(conversation_repo.ConversationNotFoundError):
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
        assert [
            block["attachment"]["id"]
            for block in history[0]["content_blocks"]
            if block["type"] == "file"
        ] == [second, first]
        prompt = str(agent.inputs[0][-1].content)
        assert prompt.index('second.md') < prompt.index('first.md')

        async with AsyncSession(test_engine, expire_on_commit=False) as session:
            user_id = agent.principals[0].user_id
            other_conv = await conversation_repo.create_conversation(session, user_id)
            other_user_conv = await conversation_repo.create_conversation(session, "another-user")
            cfg = replace(settings, chat_workspace_dir=temp_roots[0], memory_dir=temp_roots[1])
            cross_session = await upload(cfg, session, user_id, other_conv.id)
            cross_user = await upload(cfg, session, "another-user", other_user_conv.id)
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
    conv = await conversation_repo.create_conversation(db_session, "u")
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
    conv = await conversation_repo.create_conversation(db_session, "u")
    data = bytes.fromhex("D0CF11E0A1B11AE1") + DATA

    def timeout(command: list[str], **kwargs: Any) -> Any:
        """在外部转换器边界模拟超时。"""
        raise subprocess.TimeoutExpired(command, 30)

    monkeypatch.setattr(storage_mod.shutil, "which", lambda name: "/test/converter")
    monkeypatch.setattr(storage_mod.subprocess, "run", timeout)
    response = await upload(cfg, db_session, "u", conv.id, filename="sample.doc", data=data)
    attachment = await db_session.get(Attachment, response.id)
    workspace = temp_roots[0] / "u" / conv.id
    assert response.extract_error and safe_join(workspace, attachment.stored_path).read_bytes() == data
    assert response.text_length == 0
    message = await build_user_message(
        [{"type": "file", "attachment_id": attachment.id}],
        attachments={attachment.id: attachment_record(attachment)},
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
    conv = await conversation_repo.create_conversation(db_session, "u")
    conv_id = conv.id
    first = await upload(cfg, db_session, "u", conv_id)
    first_att = await db_session.get(Attachment, first.id)
    assert first_att is not None
    existing = safe_join(ws / "u" / conv_id, first_att.stored_path)
    commit = db_session.commit
    calls = 0

    async def fail_second_commit() -> None:
        """模拟新附件元数据提交失败，授权查询仍成功。"""
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("commit failed")
        await commit()

    monkeypatch.setattr(db_session, "commit", fail_second_commit)
    new = b"other content"
    with pytest.raises(RuntimeError, match="commit failed"):
        await upload(cfg, db_session, "u", conv_id, data=new)
    assert existing.read_bytes() == DATA
    assert {path.name for path in existing.parent.iterdir()} == {existing.name, existing.name + ".md"}
    assert len((await db_session.exec(select(Attachment))).all()) == 1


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

    from app.services import attachments as attachments_mod

    started, release = threading.Event(), threading.Event()
    write = attachments_mod.write_atomic

    def slow_write(path: Path, data: bytes, **kwargs: Any) -> None:
        """在磁盘写入前等待测试释放。"""
        started.set()
        assert release.wait(2)
        write(path, data, **kwargs)

    monkeypatch.setattr(attachments_mod, "write_atomic", slow_write)
    cfg = replace(settings, chat_workspace_dir=temp_roots[0], memory_dir=temp_roots[1])
    conv = await conversation_repo.create_conversation(db_session, "u")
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
    conv = await conversation_repo.create_conversation(db_session, "u")
    response = await upload(cfg, db_session, "u", conv.id)
    att = await db_session.get(Attachment, response.id)
    original = safe_join(temp_roots[0] / "u" / conv.id, att.stored_path)
    before = original.read_bytes()
    from app.services import attachments as attachments_mod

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
    """列出并分页读取已发送文档：主 Agent 无损续读长单行，未发送附件不可读。"""
    ws, memory = temp_roots
    cfg = replace(settings, chat_workspace_dir=ws, memory_dir=memory)
    conv = await conversation_repo.create_conversation(db_session, "u")
    body = "abc" + "文档📄" * 1600 + "\r\n结尾"
    sent = await upload(cfg, db_session, "u", conv.id, data=body.encode())
    unsent = await upload(cfg, db_session, "u", conv.id, data=b"unsent")
    sent_row = await db_session.get(Attachment, sent.id)
    assert sent_row is not None
    run = await _create_sent_run(
        db_session, user_id="u", conversation_id=conv.id,
        content_blocks=[
            {"type": "text", "text": "读取"},
            {"type": "file", "attachment_id": sent.id},
        ],
    )
    claimed, history = await _claim_with_history(db_session, run)
    await db_session.commit()
    ctx = _tool_context(
        history, user_id="u", conversation_id=conv.id,
        workspace_dir=ws / "u" / conv.id, memory_dir=memory / "u",
    )
    with tool_scope(ctx):
        listed = json.loads(await list_attachments.ainvoke({}))
    assert listed == [{
        "send_index": 1,
        "message_index": 1,
        "attachment_id": sent.id,
        "filename": sent.filename,
        "kind": "text",
        "path": sent_row.extracted_path,
    }]
    assert unsent.id != sent.id
    fragments: list[str] = []
    offset: int | None = 0
    pages = 0
    total_bytes = len(body.encode())
    while offset is not None:
        with tool_scope(ctx):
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
    with tool_scope(ctx):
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
    conv = await conversation_repo.create_conversation(db_session, "u")
    image = await upload(cfg, db_session, "u", conv.id, filename="chart.png", data=b"\x89PNG\r\n\x1a\nchart")
    first_doc = await upload(cfg, db_session, "u", conv.id, filename="first.md", data=b"first doc")
    second_doc = await upload(cfg, db_session, "u", conv.id, filename="second.md", data=b"second doc")
    unsent_doc = await upload(cfg, db_session, "u", conv.id, filename="unsent.md", data=b"unsent doc")
    unsent_image = await upload(
        cfg, db_session, "u", conv.id, filename="unsent.png", data=b"\x89PNG\r\n\x1a\nunsent",
    )
    first_run = await _create_sent_run(
        db_session, user_id="u", conversation_id=conv.id,
        content_blocks=[
            {"type": "text", "text": "第一轮"},
            {"type": "image", "attachment_id": image.id},
            {"type": "file", "attachment_id": first_doc.id},
        ],
    )
    first_run.status = "completed"
    db_session.add(first_run)
    await db_session.commit()
    second_blocks = [
        {"type": "text", "text": "第二轮"},
        {"type": "file", "attachment_id": second_doc.id},
        *[{"type": "file", "attachment_id": first_doc.id} for _ in range(10)],
    ]
    second_run = await _create_sent_run(
        db_session, user_id="u", conversation_id=conv.id, content_blocks=second_blocks,
    )
    claimed, history = await _claim_with_history(db_session, second_run)
    await db_session.commit()
    ctx = _tool_context(
        history, user_id="u", conversation_id=conv.id,
        workspace_dir=ws / "u" / conv.id, memory_dir=memory / "u",
    )
    image_row = await db_session.get(Attachment, image.id)
    first_row = await db_session.get(Attachment, first_doc.id)
    assert image_row is not None and first_row is not None
    with tool_scope(ctx):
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
        "path": image_row.stored_path,
    }
    assert items[1] == {
        "send_index": 2,
        "message_index": 1,
        "attachment_id": first_doc.id,
        "filename": "first.md",
        "kind": "text",
        "path": first_row.extracted_path,
    }
    assert items[2]["message_index"] == 2 and items[2]["attachment_id"] == second_doc.id
    assert [item["filename"] for item in items[3:]] == ["first.md"] * 10
    assert all(item["filename"] == "first.md" for item in items[3:])
    assert all(item["message_index"] == 2 for item in items[2:])
    listed_ids = {item["attachment_id"] for item in items}
    assert unsent_doc.id not in listed_ids and unsent_image.id not in listed_ids


async def test_list_attachments_empty_conversation_returns_empty_array(
    db_session: AsyncSession, temp_roots: tuple[Path, Path],
) -> None:
    """无已发送附件的会话返回空 JSON 数组。"""
    ws, memory = temp_roots
    cfg = replace(settings, chat_workspace_dir=ws, memory_dir=memory)
    conv = await conversation_repo.create_conversation(db_session, "u")
    run = await _create_sent_run(
        db_session, user_id="u", conversation_id=conv.id,
        content_blocks=[{"type": "text", "text": "无附件提问"}],
    )
    claimed, history = await _claim_with_history(db_session, run)
    await db_session.commit()
    ctx = _tool_context(
        history, user_id="u", conversation_id=conv.id,
        workspace_dir=ws / "u" / conv.id, memory_dir=memory / "u",
    )
    with tool_scope(ctx):
        assert json.loads(await list_attachments.ainvoke({})) == []


async def test_read_document_error_branches(
    db_session: AsyncSession, temp_roots: tuple[Path, Path],
) -> None:
    """图片、提取失败与缺失提取文件分别返回明确错误，不回退读取原件。"""
    ws, memory = temp_roots
    cfg = replace(settings, chat_workspace_dir=ws, memory_dir=memory)
    conv = await conversation_repo.create_conversation(db_session, "u")
    image = await upload(cfg, db_session, "u", conv.id, filename="pic.png", data=b"\x89PNG\r\n\x1a\npic")
    failed = await upload(cfg, db_session, "u", conv.id, filename="failed.md", data=b"failed source")
    missing = await upload(cfg, db_session, "u", conv.id, filename="missing.md", data=b"missing source")
    failed_row = await db_session.get(Attachment, failed.id)
    missing_row = await db_session.get(Attachment, missing.id)
    assert failed_row is not None and missing_row is not None
    failed_row.extracted_path = ""
    failed_row.extract_error = "文档提取失败（TimeoutExpired）"
    db_session.add(failed_row)
    await db_session.commit()
    (ws / "u" / conv.id / missing_row.extracted_path).unlink()
    run = await _create_sent_run(
        db_session, user_id="u", conversation_id=conv.id,
        content_blocks=[
            {"type": "text", "text": "错误分支"},
            {"type": "image", "attachment_id": image.id},
            {"type": "file", "attachment_id": failed.id},
            {"type": "file", "attachment_id": missing.id},
        ],
    )
    claimed, history = await _claim_with_history(db_session, run)
    ctx = _tool_context(
        history, user_id="u", conversation_id=conv.id,
        workspace_dir=ws / "u" / conv.id, memory_dir=memory / "u",
    )
    with tool_scope(ctx):
        with pytest.raises(ToolException, match="请用 review 查看图片"):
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
    record = AttachmentRecord(
        id="a", filename="a.png", kind="image", mime="image/png", size=0,
        stored="attachments/a.png",
    )
    message = await build_user_message(
        [{"type": "file", "attachment_id": "a"}],
        attachments={"a": record}, workspace_dir=workspace, text_budget=2000,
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
    record = AttachmentRecord(
        id="a", filename="a.txt", kind="text", mime="text/plain", size=0,
        stored="attachments/a.txt", extracted_path="attachments/a.extracted.md",
        text_length=len(body),
    )
    content = [{"type": "file", "attachment_id": "a"}]
    message = await build_user_message(
        content, attachments={"a": record}, workspace_dir=workspace, text_budget=20,
    )
    text = str(message.text)
    assert "search_document" not in text
    assert "read_document(attachment_id)" in text
    assert "grep" in text and "next_offset" not in text
    historical = await build_user_message(
        content, attachments={"a": record}, workspace_dir=workspace,
        text_budget=20, turn_id=1, history_turn_id=2,
    )
    assert "list_attachments" in str(historical.text) and "文档检索工具" not in str(historical.text)
