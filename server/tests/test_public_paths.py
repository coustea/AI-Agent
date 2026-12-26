"""用户可见路径脱敏：真实工作区/虚拟挂载/流式分片与历史工具参数统一不暴露内部路径。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk
from sqlmodel.ext.asyncio.session import AsyncSession

from app.agent.execution.stream import _StreamAccumulator
from app.models import Conversation, Message
from app.storage.workspace import PublicPathFilter, PublicPathStream
from tests.conftest import make_test_client
from tests.test_chat_api_sse import ScriptAgent, login


def test_public_path_filter_replaces_internal_paths_only(tmp_path: Path) -> None:
    """真实授权根、虚拟挂载和 shell 变量路径都改写为标签，外部 URL 与普通相对路径不变。"""
    workspace = tmp_path / "chat" / "u1" / "c1"
    memory = tmp_path / "memory" / "u1"
    skills = tmp_path / "skills"
    paths = PublicPathFilter(
        workspace_dir=workspace,
        memory_dir=memory,
        skills_dir=skills,
    )
    text = (
        f"脚本 {workspace}/.temp/build_http2.cjs，产物 {workspace}/output/工程/报告.pdf，"
        f"画像 {memory}/AGENTS.md，技能 {skills}/xlsx/scripts/recalc.py，"
        "附件 /attachments/a.pdf，外部 https://example.com/output/a 与 src/app.ts 保持不变。"
    )
    cleaned = paths.text(text)
    assert "临时文件" in cleaned and "build_http2.cjs" not in cleaned
    assert "报告.pdf" in cleaned and "工程/" not in cleaned
    assert "学习画像" in cleaned and "技能资料" in cleaned and "附件" in cleaned
    assert "https://example.com/output/a" in cleaned
    assert "src/app.ts" in cleaned
    assert str(tmp_path) not in cleaned
    fenced = "说明 /output/a.md\n```python\nopen('output/result.csv', 'w')\n```\n后续 /output/b.md"
    fenced_cleaned = paths.text(fenced)
    assert "说明 a.md" in fenced_cleaned and "后续 b.md" in fenced_cleaned
    assert "open('output/result.csv', 'w')" in fenced_cleaned
    assert paths.path_label("/output/sub/a.pdf") == "a.pdf"
    assert paths.path_label("/output/最终 报告.pdf") == "最终 报告.pdf"
    assert paths.path_label("/.temp/a.py") == "临时文件"
    assert paths.path_label("/") == "当前会话"


def test_public_path_stream_matches_full_filter_across_chunks(tmp_path: Path) -> None:
    """任意分片边界下流式脱敏结果与完整文本一致，外部 URL 跨分片不被误改。"""
    paths = PublicPathFilter(workspace_dir=tmp_path / "ws", memory_dir=tmp_path / "m")
    text = "脚本 .temp/build_http2.cjs，产物 /output/工程/报告.pdf，链接 https://a.test/output/x 不变。"
    expected = paths.text(text)
    for step in (1, 2, 3, 7):
        stream = PublicPathStream(paths)
        output = "".join(
            stream.feed(text[index:index + step])
            for index in range(0, len(text), step)
        ) + stream.finish()
        assert output == expected, step
    stream = PublicPathStream(paths)
    assert stream.feed("链接 https://a.test") == "链接 https://a.test"
    assert stream.feed("/output/x 保留") + stream.finish() == "/output/x 保留"
    assert paths.text("产物 /output/a.md.") == "产物 a.md."
    fenced = "说明 /output/a.md\n```python\nopen('output/result.csv', 'w')\n```\n后续 /output/b.md"
    expected_fenced = paths.text(fenced)
    for step in (1, 2, 5):
        fenced_stream = PublicPathStream(paths)
        output = "".join(
            fenced_stream.feed(fenced[index:index + step])
            for index in range(0, len(fenced), step)
        ) + fenced_stream.finish()
        assert output == expected_fenced, step
        assert "open('output/result.csv', 'w')" in output
        assert "/output/" not in output.split("```")[0]


def test_stream_accumulator_filters_message_chunks_and_flushes_tail(tmp_path: Path) -> None:
    """主模型正文分片在事件边界逐片脱敏，结束时冲刷暂存路径并保持累计文本一致。"""
    paths = PublicPathFilter(workspace_dir=tmp_path / "ws")
    acc = _StreamAccumulator(initial_messages=[], paths=paths)
    metadata = {"langgraph_node": "model"}
    events = []
    events.extend(acc.handle_message_chunk((), (
        AIMessageChunk(content="保存到 .temp/", id="m1"), metadata,
    )))
    events.extend(acc.handle_message_chunk((), (
        AIMessageChunk(content="build_http2.cjs 备查", id="m1"), metadata,
    )))
    events.extend(acc.flush_text_streams())
    assert "".join(event.data["text"] for event in events) == "保存到 临时文件 备查"

    # 未闭合的路径尾部由 handle_updates 在 PersistMessage 前冲刷，不能丢失或回写原路径。
    pending = acc.handle_message_chunk((), (
        AIMessageChunk(content="见 /output/报告.pdf", id="m2"), metadata,
    ))
    assert "".join(event.data["text"] for event in pending) == "见 "
    persisted = acc.handle_updates((), {
        "model": {"messages": [AIMessage(content="完成", id="m2")]},
    })
    assert persisted[0].data["text"] == "报告.pdf"
    assert any(getattr(item, "message", None) for item in persisted[1:])


@pytest.mark.asyncio
async def test_message_history_api_hides_internal_paths(
    test_engine: Any,
    temp_roots: tuple[Path, Path],
) -> None:
    """历史消息只清洗助手与工具记录，用户原文与写入文件内容不被改写。"""
    async with make_test_client(
        agent=ScriptAgent(), workspace_root=temp_roots[0], memory_root=temp_roots[1],
    ) as client:
        headers = await login(client)
        conversation_id = (
            await client.post("/api/v1/conversations", headers=headers)
        ).json()["data"]["id"]
        async with AsyncSession(test_engine, expire_on_commit=False) as session:
            conversation = await session.get(Conversation, conversation_id)
            assert conversation is not None
            session.add_all([
                Message(
                    conversation_id=conversation_id,
                    run_id="r1",
                    role="user",
                    content="请参考 /output/用户原文.md",
                ),
                Message(
                    conversation_id=conversation_id,
                    run_id="r1",
                    role="assistant",
                    content="生成脚本留在 .temp/build_http2.cjs 备查。",
                    thinking="读取 /output/工程/报告.pdf 后整理。",
                    tool_calls=[{
                        "id": "c1",
                        "name": "write_file",
                        "args": {
                            "file_path": "/output/工程/报告.pdf",
                            "content": "原文保留 /output/raw.txt",
                        },
                        "type": "tool_call",
                    }],
                    status="completed",
                ),
                Message(
                    conversation_id=conversation_id,
                    run_id="r1",
                    role="tool",
                    content="已写入 /output/工程/报告.pdf",
                    tool_call_id="c1",
                    tool_name="write_file",
                    status="completed",
                ),
            ])
            await session.commit()

        rows = (await client.get(
            f"/api/v1/conversations/{conversation_id}/messages", headers=headers,
        )).json()["data"]
        user, assistant, tool = rows
        assert user["content"] == "请参考 /output/用户原文.md"
        assert ".temp" not in assistant["content"] and "临时文件" in assistant["content"]
        assert "/output/" not in assistant["thinking"] and "报告.pdf" in assistant["thinking"]
        args = assistant["tool_calls"][0]["args"]
        assert args["file_path"] == "报告.pdf"
        assert args["content"] == "原文保留 /output/raw.txt"
        assert "/output/" not in tool["content"] and "报告.pdf" in tool["content"]
