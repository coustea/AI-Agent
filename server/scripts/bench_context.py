"""阶段二：上下文治理与零 Base64 快照基准测试（使用真实配置 LLM 触发滚动摘要）。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import shutil
import sys
import tempfile
import time
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from typing import Any

import numpy as np
from deepagents.middleware.summarization import SUMMARIZATION_EVENT_KEY
from langchain.agents.middleware.types import ExtendedModelResponse, ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from PIL import Image, ImageDraw

SERVER_ROOT = Path(__file__).resolve().parents[1]
if str(SERVER_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVER_ROOT))

from app.agent.harness.context.images import CONTENT_EXCERPT, image_block  # noqa: E402
from app.agent.harness.context.messages import build_snapshot, dump_messages, validate_messages  # noqa: E402
from app.agent.harness.context.tokens import (  # noqa: E402
    TEXT_TOKEN_CACHE,
    count_context_tokens,
    estimate_message_tokens,
)
from app.agent.harness.middleware.context import ToolHistoryMiddleware  # noqa: E402
from app.agent.harness.middleware.summary import build_summary_middleware  # noqa: E402
from app.agent.runtime.backend import build_backend  # noqa: E402
from app.agent.runtime.contracts import ChatPrincipal  # noqa: E402
from app.agent.runtime.model import build_chat_model  # noqa: E402
from app.core.config import settings  # noqa: E402


def _generate_realistic_png(
    path: Path,
    *,
    width: int,
    height: int,
    seed: int,
    title: str,
) -> tuple[bytes, str]:
    """生成真实合法且大小处于 300KB~1MB 区间的本地 PNG 测试图片并返回字节与 SHA-256。"""
    rng = np.random.default_rng(seed)
    # 混合平滑背景与局部高频纹理，确保 PNG 压缩后体积稳定落在 350KB~850KB 区间。
    base = np.zeros((height, width, 3), dtype=np.uint8)
    grad_x = np.linspace(20, 235, width, dtype=np.uint8)
    grad_y = np.linspace(30, 220, height, dtype=np.uint8)
    base[:, :, 0] = grad_x[None, :]
    base[:, :, 1] = grad_y[:, None]
    base[:, :, 2] = 140
    noise = rng.integers(0, 48, size=(height, width, 3), dtype=np.uint8)
    pixels = np.clip(base.astype(np.int16) + noise.astype(np.int16) - 24, 0, 255).astype(np.uint8)

    img = Image.fromarray(pixels, mode="RGB")
    draw = ImageDraw.Draw(img)
    draw.rectangle([24, 24, width - 24, 96], fill=(18, 36, 64))
    draw.text((40, 48), title, fill=(255, 255, 255))
    for i in range(6):
        y = 130 + i * 70
        draw.line([(40, y), (width - 40, y)], fill=(255, 255, 255), width=2)

    buf = BytesIO()
    img.save(buf, format="PNG", compress_level=6)
    raw = buf.getvalue()
    assert 300 * 1024 <= len(raw) <= 1024 * 1024, f"测试图片体积 {len(raw)} 字节超出 300KB~1MB 要求"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return raw, hashlib.sha256(raw).hexdigest()


def _generate_long_lecture_document(path: Path) -> str:
    """生成约 2.5 万字符的高校计算机核心课程长文档提取正文并写入工作区。"""
    chapters: list[tuple[str, str]] = [
        (
            "第一章 操作系统虚拟内存与多级页表",
            (
                "在现代 64 位操作系统（如 x86-64 四级页表 PML4/PDPT/PD/PT）中，虚拟地址空间通过页表映射至物理页帧。"
                "为降低地址翻译开销，处理器内部配备多级 TLB（Translation Lookaside Buffer），典型 L1 dTLB 容量为 64~128 项，"
                "命中延迟约 1 个时钟周期；一旦发生 TLB Miss，硬件页表遍历器需执行最多 4 次内存访问，延迟上升至 20~60 周期。"
                "在大内存工作负载下，启用 2MB/1GB 透明大页（Transparent Huge Pages）可显著提高 TLB 覆盖范围（TLB Reach）。"
                "页面置换方面，理想算法 OPT 具有最低缺页率但不具可实现性；LRU 存在扫描污染问题，工程上广泛采用二次机会 Clock 算法"
                "或 Linux 的 Active/Inactive 双链表与工作集（Working Set）估计算法，防止系统进入抖动（Thrashing）状态。"
            ),
        ),
        (
            "第二章 事务隔离级别与 MVCC 并发控制",
            (
                "关系型数据库通过 ACID 属性保证并发事务正确性，其中隔离级别划分为读未提交、读已提交（RC）、可重复读（RR）与可串行化。"
                "InnoDB 采用 MVCC（Multi-Version Concurrency Control）配合 Undo Log 版本链实现非阻塞一致性快照读："
                "每条聚簇索引记录维护隐藏列 DB_TRX_ID 与 DB_ROLL_PTR，事务启动时生成 ReadView（包含活跃事务数组 m_ids、"
                "最小活跃事务 min_trx_id 与下一个待分配事务 max_trx_id）。RC 级别在每条 SELECT 语句前刷新 ReadView，"
                "而 RR 级别在事务首次快照读时固定 ReadView，从而避免不可重复读；对于当前读（SELECT ... FOR UPDATE），"
                "InnoDB 结合 Next-Key Lock（Record Lock + Gap Lock）防止幻读（Phantom Read）。"
            ),
        ),
        (
            "第三章 分布式一致性与 Raft 共识算法",
            (
                "Raft 将共识问题拆解为 Leader 选举、日志复制与安全性约束三个清晰子问题。集群节点处于 Follower、Candidate、"
                "Leader 三种角色之一，通过单调递增的任期号（Term）识别过期消息。当 Follower 在选举超时（典型 150ms~300ms）"
                "内未收到有效 AppendEntries 心跳时，递增任期并发起 RequestVote RPC，只有日志至少与多数派同样新的候选人才能当选"
                "（选举限制：比较最后一条日志的任期与索引）。Leader 接收客户端写请求后先追加本地 WAL，再并行广播 AppendEntries，"
                "一旦超过半数节点持久化该日志项即推进 commitIndex；且 Raft 严禁 Leader 直接按计数提交前任任期遗留日志，"
                "必须通过提交当前任期新日志间接提交（对应论文 Figure 8 经典反例）。"
            ),
        ),
        (
            "第四章 计算机网络拥塞控制与 QUIC 协议演进",
            (
                "传统 TCP 拥塞控制（Reno / CUBIC）依赖丢包信号调整拥塞窗口 cwnd，经历慢启动、拥塞避免、快速重传与快速恢复阶段。"
                "但在高带宽时延积（BDP）与深缓冲区网络中，基于丢包的控制容易引发缓冲膨胀（Bufferbloat）。Google 提出的 BBR 算法"
                "转而周期性测量瓶颈带宽（BtlBw）与最小往返时延（RTprop），在 ProbeBW 与 ProbeRTT 状态机中维持最优在途字节数。"
                "另一方面，HTTP/2 复用单条 TCP 连接仍受限于传输层队头阻塞（HOL Blocking）；基于 UDP 的 QUIC（HTTP/3）在用户态"
                "原生整合 TLS 1.3（支持 0-RTT/1-RTT 握手）、独立多路流与连接迁移（Connection ID），显著降低弱网首包延迟。"
            ),
        ),
        (
            "第五章 现代处理器流水线、乱序执行与缓存一致性",
            (
                "超标量乱序处理器通过取指、译码、寄存器重命名（消除 WAR/WAW 假依赖）、保留站调度、多执行单元并行发射及重排序缓冲"
                "（ROB）顺序提交提升指令级并行度（ILP）。分支预测器（如 TAGE）预测失败会触发流水线冲刷，代价通常为 14~20 周期。"
                "多核环境下，私有 L1/L2 缓存通过 MESI/MOESI 协议维护一致性；当不同核心频繁修改落在同一 64 字节缓存行内的独立变量时，"
                "会产生伪共享（False Sharing），引发大量 RFO（Read For Ownership）总线事务，工程上通过 alignas(64) 字节对齐消除。"
            ),
        ),
    ]

    sections: list[str] = ["# 高校计算机系统核心课程综合讲义（精编版）\n"]
    # 扩展至约 25,000 字符（满足 2~3 万字符要求），保留结构化章节与具体实验数值便于检索。
    for idx, (heading, body) in enumerate(chapters, start=1):
        sections.append(f"## {heading}\n")
        for sub in range(1, 10):
            sections.append(
                f"### {idx}.{sub} 核心原理与实验观测（案例 #{idx}-{sub:02d}）\n"
                f"{body}\n"
                f"实验组 #{idx}-{sub:02d} 基准测量：在 16 核服务器、64GB 内存环境下，参数配置因子 k={sub * 1.25:.2f} 时，"
                f"吞吐量提升 {12.4 + sub * 1.8:.1f}%，P99 尾延迟由 {85.0 - sub * 2.1:.1f}ms 降至 {31.5 - sub * 0.9:.1f}ms，"
                f"资源命中率稳定在 {88.0 + sub * 0.6:.1f}%。课堂习题要求结合公式推导临界阈值并对比不同边界条件。\n"
            )
    full_text = "\n".join(sections)
    assert 20_000 <= len(full_text) <= 30_000, f"长文档字符数 {len(full_text)} 不在 2~3 万区间"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(full_text, encoding="utf-8")
    return full_text


def _build_12_turn_conversation(
    *,
    img1_meta: dict[str, Any],
    img2_meta: dict[str, Any],
    doc_meta: dict[str, Any],
    doc_text: str,
    img1_b64: str,
    img2_b64: str,
) -> tuple[list[BaseMessage], list[BaseMessage]]:
    """构造 12 轮高校学习长会话：返回 (标准引用版消息流, 含内联 Base64 与原始文档片段的快照对比消息流)。"""
    # 首轮消息包含 2 张测试图片与 1 份长文档提取正文
    doc_block = {
        "type": "text",
        "text": f"[文档正文：{doc_meta['filename']}，共 {len(doc_text)} 字]\n{doc_text}",
        "extras": {**doc_meta, "content_state": CONTENT_EXCERPT},
    }

    standard_msgs: list[BaseMessage] = []
    inline_b64_msgs: list[BaseMessage] = []

    turn1_std = HumanMessage(
        id="turn-01-user",
        content=[
            {"type": "text", "text": "老师你好，我上传了系统架构图、实验性能曲线图以及《计算机系统核心讲义》，请帮我按章节制定期末深度学习与复习计划。"},
            image_block(img1_meta),
            image_block(img2_meta),
            doc_block,
        ],
    )
    turn1_b64 = HumanMessage(
        id="turn-01-user",
        content=[
            {"type": "text", "text": "老师你好，我上传了系统架构图、实验性能曲线图以及《计算机系统核心讲义》，请帮我按章节制定期末深度学习与复习计划。"},
            {"type": "image", "base64": img1_b64, "mime_type": "image/png", "extras": img1_meta},
            {"type": "image", "base64": img2_b64, "mime_type": "image/png", "extras": img2_meta},
            doc_block,
        ],
    )
    standard_msgs.append(turn1_std)
    inline_b64_msgs.append(turn1_b64)

    def _append_both(msg: BaseMessage) -> None:
        """同步追加相同协议消息到两组序列，保证除首轮图片内联外完全一致。"""
        standard_msgs.append(msg)
        inline_b64_msgs.append(msg.model_copy(deep=True))

    # 构造第 1~11 轮工具调用与回答（多轮 search_document、read_file、web_search、write_file）
    turn_specs: list[tuple[int, str, str, dict[str, Any], str, str]] = [
        (
            1,
            "",
            "search_document",
            {"attachment_id": doc_meta["attachment_id"], "query": "虚拟内存 TLB 透明大页 抖动 Clock 算法" + (" 详细推导" * 80)},
            "【检索片段 - 第一章】\n" + doc_text[:3400],
            "已结合讲义第一章与系统架构图为你梳理虚拟内存与四级页表核心考点：重点掌握 TLB Reach、2MB 透明大页与 Clock/工作集置换策略。",
        ),
        (
            2,
            "请深入展开讲义第二章 InnoDB MVCC 的 ReadView 规则，并帮我检索原文核对 RC 和 RR 的差异。",
            "search_document",
            {"attachment_id": doc_meta["attachment_id"], "query": "MVCC ReadView DB_TRX_ID Undo Log Next-Key Lock 幻读"},
            "【检索片段 - 第二章】\n" + doc_text[4500:8200],
            "在 InnoDB 中，RC 每次快照读均重建 ReadView，因此能看到其他事务最新提交；RR 仅在首次快照读生成并复用 ReadView，配合 Next-Key Lock 避免当前读幻读。",
        ),
        (
            3,
            "请顺便读取我在工作区里整理的实验讲义原文片段，确认第三章 Raft Figure 8 的日志提交约束。",
            "read_file",
            {"file_path": "/attachments/cs_systems_notes.extracted.md", "offset": 40, "limit": 90},
            "【read_file 原文输出】\n" + doc_text[9200:13000],
            "Raft Figure 8 证明：新任 Leader 不能直接通过副本数量提交前任任期遗留日志，必须先提交当前任期的一条新日志，由日志匹配性质间接完成提交。",
        ),
        (
            4,
            "联网检索一下 BBR v2/v3 与 Linux 内核默认 CUBIC 在高 BDP 弱网环境下的最新对比数据。",
            "web_search",
            {"query": "TCP BBR vs CUBIC high BDP bufferbloat QUIC HTTP3 latency benchmark 2025"},
            "【web_search 聚合结果】\n" + "\n".join(
                f"[{i}] Title: High-BDP Congestion Control Benchmark #{i} | URL: https://systems-lab.edu/paper/{i}\n"
                f"Snippet: 在 100Mbps/80ms 链路与 2% 随机丢包下，BBR 吞吐量较 CUBIC 提升 {35 + i * 4}%，排队延迟下降 {52 + i * 3}%；"
                f"QUIC 消除 TCP 队头阻塞，弱网首包 P95 降低 {28 + i * 2}%。" * 6
                for i in range(1, 6)
            ),
            "结合联网基准与讲义第四章：CUBIC 在随机丢包链路下易误判拥塞并降窗，BBR 通过估计 BtlBw 与 RTprop 有效避免缓冲膨胀。",
        ),
        (
            5,
            "请把前四章的核心公式与易错对比写入 `/notes/midterm_review_part1.md`，内容要详尽。",
            "write_file",
            {
                "file_path": "/notes/midterm_review_part1.md",
                "content": "# 计算机系统核心复习笔记（上）\n\n" + (doc_text[:1800] + "\n\n") * 2,
            },
            "Successfully wrote /notes/midterm_review_part1.md (7420 bytes).",
            "已将虚拟内存、MVCC、Raft 与拥塞控制核心推导写入 `/notes/midterm_review_part1.md`。",
        ),
        (
            6,
            "继续帮我检索第五章处理器乱序执行、ROB 顺序提交与 MESI 伪共享的实验观测细节。",
            "search_document",
            {"attachment_id": doc_meta["attachment_id"], "query": "超标量 乱序执行 ROB TAGE 分支预测 MESI 伪共享 alignas(64)"},
            "【检索片段 - 第五章】\n" + doc_text[18500:22500],
            "乱序处理器通过寄存器重命名消除 WAR/WAW 假依赖，并以 ROB 保证精确异常和顺序提交；多核伪共享可通过 64 字节缓存行对齐消除。",
        ),
        (
            7,
            "请重新读取 `/notes/midterm_review_part1.md` 核对有没有遗漏 TLB Miss 延迟数据。",
            "read_file",
            {"file_path": "/notes/midterm_review_part1.md", "offset": 0, "limit": 120},
            "【read_file 笔记回读】\n" + doc_text[:3200],
            "核对完成，笔记中已完整包含 L1 dTLB（1 周期）与四级页表 Miss（20~60 周期）的关键延迟数据。",
        ),
        (
            8,
            "再帮我联网查一下 Linux 6.x 中 MGLRU（Multi-Gen LRU）相比传统 Active/Inactive 链表的设计改进。",
            "web_search",
            {"query": "Linux kernel MGLRU multi-generational LRU page reclamation thrashing reduction"},
            "【web_search 聚合结果】\n" + "\n".join(
                f"[{i}] Title: Linux MGLRU Architecture Deep Dive #{i} | URL: https://kernel-docs.edu/mglru/{i}\n"
                f"Snippet: MGLRU 将页面划分为多个代际（Generations）并结合 PID 控制器与页表访问位扫描，"
                f"在内存压力场景下将 kswapd CPU 占用降低约 40%，OOM 触发率显著下降。" * 6
                for i in range(1, 6)
            ),
            "MGLRU 通过多代际划分与高效的页表扫描替代传统双链表扫描，显著减少扫描污染与高负载下的抖动。",
        ),
        (
            9,
            "请检索讲义中所有关于实验组吞吐量与 P99 尾延迟的量化观测案例，帮我汇总成对比表。",
            "search_document",
            {"attachment_id": doc_meta["attachment_id"], "query": "实验组 基准测量 吞吐量提升 P99 尾延迟 资源命中率"},
            "【检索片段 - 量化观测汇总】\n" + doc_text[13000:17000],
            "已汇总各章节实验组的吞吐量、P99 延迟与命中率变化趋势，参数因子 k 递增时尾延迟呈现稳定收敛。",
        ),
        (
            10,
            "把第五章与 MGLRU、实验对比表补充写入 `/notes/midterm_review_part2.md`。",
            "write_file",
            {
                "file_path": "/notes/midterm_review_part2.md",
                "content": "# 计算机系统核心复习笔记（下）\n\n" + (doc_text[18000:21200] + "\n\n"),
            },
            "Successfully wrote /notes/midterm_review_part2.md (6480 bytes).",
            "已完成下半部分复习笔记落盘，涵盖乱序执行、MESI 伪共享、MGLRU 与实验对比表。",
        ),
        (
            11,
            "帮我检查一下工作区已生成的复习笔记并再读取第二份笔记的末尾章节。",
            "read_file",
            {"file_path": "/notes/midterm_review_part2.md", "offset": 0, "limit": 120},
            "【read_file 第二份笔记】\n" + doc_text[19000:22200],
            "已确认两份复习笔记结构完整、公式与实验数据无遗漏，可以进入最终综合冲刺题演练。",
        ),
    ]

    for turn_no, user_q, tool_name, tool_args, tool_out, answer_text in turn_specs:
        if user_q:
            _append_both(HumanMessage(id=f"turn-{turn_no:02d}-user", content=user_q))
        call_id = f"call-t{turn_no:02d}"
        _append_both(
            AIMessage(
                id=f"turn-{turn_no:02d}-ai-call",
                content="",
                tool_calls=[{"id": call_id, "name": tool_name, "args": tool_args}],
                additional_kwargs={
                    "reasoning_content": f"第 {turn_no} 轮思考：需要调用 {tool_name} 获取精确原文或核对笔记后再作答。" * 12,
                },
            )
        )
        _append_both(
            ToolMessage(
                id=f"turn-{turn_no:02d}-tool",
                content=tool_out,
                tool_call_id=call_id,
                name=tool_name,
                status="success",
            )
        )
        _append_both(
            AIMessage(
                id=f"turn-{turn_no:02d}-ai-ans",
                content=answer_text,
                additional_kwargs={
                    "reasoning_content": f"第 {turn_no} 轮综合推理：已校验工具返回证据，组织清晰的教学解答。" * 10,
                },
            )
        )

    # 第 12 轮当前用户追问（保留作为当前轮输入，验证上下文治理后当前问题完整受保护）
    _append_both(
        HumanMessage(
            id="turn-12-user",
            content=(
                "基于我们前面 11 轮讨论的所有讲义内容、两张架构/曲线图以及复习笔记，"
                "请帮我出一套包含虚拟内存、MVCC、Raft、BBR 和伪共享的 5 道综合压轴大题并给出评分标准。"
            ),
        )
    )

    validate_messages(standard_msgs)
    validate_messages(inline_b64_msgs)
    return standard_msgs, inline_b64_msgs


def _benchmark_fingerprint_cache(messages: list[BaseMessage], *, rounds: int = 10, trials: int = 50) -> dict[str, Any]:
    """对比 O(1) 结构指纹缓存与无缓存全量重算在连续 10 轮增量估值中的耗时降幅。"""
    # 按 10 个连续增量轮次划分前缀切片（每轮至少新增一条完整交互消息）
    user_indices = [idx for idx, m in enumerate(messages) if isinstance(m, HumanMessage)]
    # 选取后 10 轮作为连续 10 轮增量窗口（第 3 轮到第 12 轮，前缀逐步从短历史增长到完整 12 轮）
    turn_ends: list[int] = []
    for pos in range(2, min(len(user_indices), 2 + rounds)):
        next_end = user_indices[pos + 1] if pos + 1 < len(user_indices) else len(messages)
        turn_ends.append(next_end)
    assert len(turn_ends) == rounds, f"期望 {rounds} 个增量轮次，实际 {len(turn_ends)}"

    # 预构建干净消息深拷贝用于精确测量
    cached_elapsed_list: list[float] = []
    uncached_elapsed_list: list[float] = []
    ref_totals: list[int] | None = None

    for _ in range(trials):
        # 1) 开启 O(1) 指纹缓存：跨 10 轮增量复用已有消息的 _text_token_estimate 缓存
        cached_msgs = [m.model_copy(deep=True) for m in messages]
        for m in cached_msgs:
            m.response_metadata.pop(TEXT_TOKEN_CACHE, None)
        cached_totals: list[int] = []
        t0 = time.perf_counter()
        for end_idx in turn_ends:
            cached_totals.append(sum(estimate_message_tokens(m)[0] for m in cached_msgs[:end_idx]))
        cached_elapsed_list.append((time.perf_counter() - t0) * 1000.0)

        # 2) 无缓存全量重算：每轮计时前清空缓存，仅计入实际 estimate_message_tokens 执行耗时
        uncached_msgs = [m.model_copy(deep=True) for m in messages]
        uncached_totals: list[int] = []
        uncached_ms = 0.0
        for end_idx in turn_ends:
            prefix = uncached_msgs[:end_idx]
            for m in prefix:
                m.response_metadata.pop(TEXT_TOKEN_CACHE, None)
            ts = time.perf_counter()
            uncached_totals.append(sum(estimate_message_tokens(m)[0] for m in prefix))
            uncached_ms += (time.perf_counter() - ts) * 1000.0
        uncached_elapsed_list.append(uncached_ms)

        assert cached_totals == uncached_totals, "缓存估值与无缓存估值结果不一致"
        if ref_totals is None:
            ref_totals = cached_totals

    cached_mean_ms = sum(cached_elapsed_list) / len(cached_elapsed_list)
    uncached_mean_ms = sum(uncached_elapsed_list) / len(uncached_elapsed_list)
    reduction_pct = (uncached_mean_ms - cached_mean_ms) / uncached_mean_ms * 100.0
    speedup = uncached_mean_ms / cached_mean_ms if cached_mean_ms > 0 else 0.0

    return {
        "rounds": rounds,
        "trials": trials,
        "uncached_total_ms": round(uncached_mean_ms, 4),
        "cached_total_ms": round(cached_mean_ms, 4),
        "latency_reduction_pct": round(reduction_pct, 2),
        "speedup_factor": round(speedup, 2),
        "turn_token_progression": ref_totals,
    }


async def run_benchmark() -> dict[str, Any]:
    """执行完整的阶段二上下文治理、快照体积与指纹缓存基准测试。"""
    tmp_root = Path(tempfile.mkdtemp(prefix="mentorly-bench-ctx-"))
    try:
        ws_dir = tmp_root / "workspace"
        mem_dir = tmp_root / "memory"
        skills_dir = tmp_root / "skills"
        skills_dir.mkdir(parents=True, exist_ok=True)
        principal = ChatPrincipal(
            user_id="bench-user",
            conversation_id="bench-conv",
            workspace_dir=ws_dir,
            memory_dir=mem_dir,
        )
        backend = build_backend(
            principal,
            skills_dir=skills_dir,
            shell_timeout=10,
            role="tutor",
        )

        # 1. 生成 2 张 300KB~1MB 本地测试图片 + 1 份 ~2.5 万字长文档
        img1_path = ws_dir / "attachments" / "sys_arch_diagram.png"
        img2_path = ws_dir / "attachments" / "perf_benchmark_curve.png"
        doc_path = ws_dir / "attachments" / "cs_systems_notes.extracted.md"

        img1_bytes, img1_sha = _generate_realistic_png(
            img1_path, width=720, height=540, seed=42, title="Mentorly OS & Raft Architecture"
        )
        img2_bytes, img2_sha = _generate_realistic_png(
            img2_path, width=800, height=600, seed=99, title="BBR vs CUBIC & MGLRU P99 Curves"
        )
        doc_text = _generate_long_lecture_document(doc_path)

        img1_meta = {
            "attachment_id": "att-bench-img-1",
            "filename": "sys_arch_diagram.png",
            "stored": "attachments/sys_arch_diagram.png",
            "kind": "image",
            "mime": "image/png",
            "sha256": img1_sha,
        }
        img2_meta = {
            "attachment_id": "att-bench-img-2",
            "filename": "perf_benchmark_curve.png",
            "stored": "attachments/perf_benchmark_curve.png",
            "kind": "image",
            "mime": "image/png",
            "sha256": img2_sha,
        }
        doc_meta = {
            "attachment_id": "att-bench-doc-1",
            "filename": "cs_systems_notes.pdf",
            "stored": "attachments/cs_systems_notes.pdf",
            "extracted_path": "attachments/cs_systems_notes.extracted.md",
            "kind": "pdf",
        }

        img1_b64 = base64.b64encode(img1_bytes).decode("ascii")
        img2_b64 = base64.b64encode(img2_bytes).decode("ascii")

        standard_msgs, inline_b64_msgs = _build_12_turn_conversation(
            img1_meta=img1_meta,
            img2_meta=img2_meta,
            doc_meta=doc_meta,
            doc_text=doc_text,
            img1_b64=img1_b64,
            img2_b64=img2_b64,
        )

        # 2. 指标 X：真实触发 ToolHistoryMiddleware + BudgetedSummary（使用真实 LLM 生成摘要）
        system_message = SystemMessage(
            content=(
                "你是 Mentorly 高校学习助手，擅长计算机系统、数据库、网络与分布式课程深度辅导。"
                "请结合工具检索证据与上下文历史为学生提供准确、结构化的教学解答。"
            )
        )
        raw_tokens = count_context_tokens(standard_msgs, system_message=system_message)

        # 配置贴合长会话压力的合理输入预算，确保先触发 ToolHistoryMiddleware 再触发 BudgetedSummary
        # 当前 12 轮消息约 6~7 万估算 Token，设置 input_budget 约 32,000（context_window=38000, max_output_tokens=4096）
        # -> tool_clear_ratio=0.55 (trigger≈17,602), summary_trigger_ratio=0.85 (trigger≈27,203), summary_target_ratio=0.45 (keep≈14,300)
        bench_cfg = replace(
            settings,
            skills_dir=skills_dir,
            agent=replace(
                settings.agent,
                llm=replace(settings.agent.llm, max_output_tokens=4096),
                context=replace(
                    settings.agent.context,
                    context_window=38000,
                    safety_ratio=0.05,
                    tool_results_keep=3,
                    tool_clear_ratio=0.55,
                    tool_clear_min_ratio=0.15,
                    summary_trigger_ratio=0.85,
                    summary_target_ratio=0.45,
                ),
            ),
        )
        budget = bench_cfg.agent.input_budget
        model = build_chat_model(bench_cfg)
        if model is None:
            raise RuntimeError("当前 config.yaml 未配置有效的主对话 LLM，无法运行真实摘要基准")

        tool_history_mw = ToolHistoryMiddleware(
            trigger=max(1, int(budget * bench_cfg.agent.context.tool_clear_ratio)),
            clear_at_least=max(1, int(budget * bench_cfg.agent.context.tool_clear_min_ratio)),
            keep=bench_cfg.agent.context.tool_results_keep,
        )
        summary_mw = build_summary_middleware(
            model,
            name="tutor",
            backend=backend,
            cfg=bench_cfg,
        )

        captured_after_tool: list[BaseMessage] = []
        captured_after_summary: list[BaseMessage] = []

        async def _final_handler(req: ModelRequest) -> ModelResponse:
            """捕获经过 ToolHistoryMiddleware + BudgetedSummary 后的最终有效消息。"""
            captured_after_summary.extend(req.messages)
            return ModelResponse(result=[AIMessage(content="[bench-noop]")])

        async def _summary_stage(req: ModelRequest) -> ModelResponse | ExtendedModelResponse:
            """记录 ToolHistoryMiddleware 裁剪后的消息，并交由真实 BudgetedSummary 处理。"""
            captured_after_tool.extend(req.messages)
            # BudgetedSummary 使用 req.state["messages"] 追踪状态，同步传入最新消息列表
            stage_req = req.override(state={**req.state, "messages": req.messages})
            return await summary_mw.awrap_model_call(stage_req, _final_handler)

        initial_request = ModelRequest(
            model=model,
            messages=standard_msgs,
            system_message=system_message,
            tools=[],
            state={"messages": standard_msgs},
        )
        t_comp_start = time.perf_counter()
        pipeline_response = await tool_history_mw.awrap_model_call(initial_request, _summary_stage)
        summary_elapsed_s = time.perf_counter() - t_comp_start

        after_tool_tokens = count_context_tokens(captured_after_tool, system_message=system_message)
        after_summary_tokens = count_context_tokens(captured_after_summary, system_message=system_message)

        cleared_tools = sum(
            1
            for m in captured_after_tool
            if isinstance(m, ToolMessage) and m.response_metadata.get("context_editing", {}).get("cleared")
        )
        summary_event: dict[str, Any] | None = None
        if isinstance(pipeline_response, ExtendedModelResponse) and pipeline_response.command is not None:
            summary_event = (pipeline_response.command.update or {}).get(SUMMARIZATION_EVENT_KEY)
        summary_text = ""
        if isinstance(summary_event, dict) and summary_event.get("summary_message") is not None:
            summary_text = str(summary_event["summary_message"].content)

        assert cleared_tools > 0, "ToolHistoryMiddleware 未触发工具历史清理"
        assert summary_event is not None and len(summary_text.strip()) > 0, "BudgetedSummary 未触发真实 LLM 摘要"
        assert captured_after_summary[-1].id == "turn-12-user", "当前轮用户提问未被完整保护"

        token_reduction_pct = (raw_tokens - after_summary_tokens) / raw_tokens * 100.0

        # 3. 指标 Y：持久化快照体积降幅（含内联 Base64 + 原始文档片段直接 dump vs build_snapshot 后 dump）
        raw_snapshot_json = json.dumps(dump_messages(inline_b64_msgs), ensure_ascii=False)
        raw_snapshot_bytes = len(raw_snapshot_json.encode("utf-8"))

        normalized_snapshot = build_snapshot(inline_b64_msgs)
        normalized_snapshot_json = json.dumps(dump_messages(normalized_snapshot.messages), ensure_ascii=False)
        normalized_snapshot_bytes = len(normalized_snapshot_json.encode("utf-8"))

        assert img1_b64[:64] in raw_snapshot_json and img2_b64[:64] in raw_snapshot_json
        assert img1_b64[:64] not in normalized_snapshot_json and img2_b64[:64] not in normalized_snapshot_json
        assert '"base64"' not in normalized_snapshot_json

        snapshot_reduction_pct = (
            (raw_snapshot_bytes - normalized_snapshot_bytes) / raw_snapshot_bytes * 100.0
        )

        # 4. 附加核对：O(1) 结构指纹缓存加速（连续 10 轮增量估值）
        cache_bench = _benchmark_fingerprint_cache(standard_msgs, rounds=10, trials=50)

        return {
            "model": bench_cfg.agent.llm.model,
            "provider": bench_cfg.agent.llm.provider,
            "fixtures": {
                "turns": 12,
                "total_messages": len(standard_msgs),
                "image_1_bytes": len(img1_bytes),
                "image_2_bytes": len(img2_bytes),
                "document_chars": len(doc_text),
            },
            "budget_config": {
                "context_window": bench_cfg.agent.context.context_window,
                "max_output_tokens": bench_cfg.agent.llm.max_output_tokens,
                "input_budget": budget,
                "tool_clear_trigger": tool_history_mw.trigger,
                "summary_trigger": max(1, int(budget * bench_cfg.agent.context.summary_trigger_ratio)),
            },
            "metric_x_tokens": {
                "raw_tokens": raw_tokens,
                "after_tool_history_tokens": after_tool_tokens,
                "cleared_tool_messages": cleared_tools,
                "after_summary_tokens": after_summary_tokens,
                "reduction_pct": round(token_reduction_pct, 2),
                "summary_triggered": True,
                "summary_chars": len(summary_text),
                "summary_elapsed_sec": round(summary_elapsed_s, 2),
                "summary_preview": summary_text[:240],
                "effective_message_count": len(captured_after_summary),
            },
            "metric_y_snapshot": {
                "raw_json_bytes": raw_snapshot_bytes,
                "normalized_json_bytes": normalized_snapshot_bytes,
                "reduction_pct": round(snapshot_reduction_pct, 2),
                "zero_base64_verified": True,
            },
            "fingerprint_cache": cache_bench,
        }
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


def main() -> None:
    """运行阶段二基准并输出结构化 JSON 结果。"""
    result = asyncio.run(run_benchmark())
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
