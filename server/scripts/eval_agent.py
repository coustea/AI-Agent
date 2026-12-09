"""阶段三：TutorAgent 端到端 20 用例量化评测套件（确定性校验 + LLM-as-a-Judge）。"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import shutil
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from io import BytesIO
from pathlib import Path
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from PIL import Image, ImageDraw, ImageFont

SERVER_ROOT = Path(__file__).resolve().parents[1]
if str(SERVER_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVER_ROOT))

from app.agent.harness.context.images import CONTENT_EXCERPT, image_block  # noqa: E402
from app.agent.harness.context.messages import extract_message_text, validate_messages  # noqa: E402
from app.agent.roles.tutor import TutorAgent  # noqa: E402
from app.agent.runtime.contracts import (  # noqa: E402
    AttachmentMention,
    AttachmentQueryResult,
    ChatPrincipal,
    RunOutcome,
)
from app.agent.runtime.model import build_chat_model, configure_model_thinking  # noqa: E402
from app.core.config import AppSettings, settings  # noqa: E402


@dataclass(frozen=True)
class RubricPoint:
    """单条评测用例的可客观判定得分点。"""

    point_id: str
    description: str
    required_any_keywords: tuple[str, ...] = ()
    required_all_keywords: tuple[str, ...] = ()


@dataclass(frozen=True)
class EvalCaseSpec:
    """单条高校学习端到端评测用例定义。"""

    case_id: str
    category: str
    title: str
    turns: tuple[str, ...]
    rubric: tuple[RubricPoint, ...]
    expected_tools_any: tuple[str, ...] = ()
    expected_output_files: tuple[str, ...] = ()
    attach_images_on_turn1: tuple[str, ...] = ()
    attach_doc_excerpt_on_turn1: str | None = None
    setup_workspace: Callable[[Path], dict[str, AttachmentMention]] | None = None
    custom_file_check: Callable[[Path], tuple[bool, str]] | None = None


@dataclass
class TurnRecord:
    """单轮 TutorAgent 运行指标与响应摘要。"""

    turn_index: int
    status: str
    error: str
    reply_text: str
    request_tokens: int
    input_tokens: int
    output_tokens: int
    total_tokens: int
    cached_tokens: int
    model_calls: int
    summary_calls: int
    tool_history_cleared: int
    tool_calls: list[str]
    analyses_count: int
    elapsed_sec: float


@dataclass
class CaseEvalResult:
    """单条用例的完整执行、压缩观测与双轨打分结果。"""

    case_id: str
    category: str
    title: str
    passed: bool
    deterministic_pass: bool
    judge_pass: bool
    failure_reasons: list[str]
    deterministic_checks: list[dict[str, Any]]
    judge_result: dict[str, Any]
    turns: list[TurnRecord] = field(default_factory=list)
    tool_history_triggered: bool = False
    summary_triggered: bool = False
    total_model_calls: int = 0
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_tokens: int = 0
    total_cached_tokens: int = 0
    elapsed_sec: float = 0.0


# =============================================================================
# 夹具生成：清晰测试图、长课程讲义、带 Bug 代码与实验数据
# =============================================================================


def _load_font(size: int) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    """加载清晰大号字体，缺失时回退 Pillow 默认可缩放字体。"""
    candidates = [
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/Library/Fonts/Arial.ttf",
    ]
    for candidate in candidates:
        if Path(candidate).is_file():
            try:
                return ImageFont.truetype(candidate, size=size)
            except OSError:
                continue
    return ImageFont.load_default(size=size)


def _render_card_png(
    path: Path,
    *,
    title: str,
    rows: list[str],
    accent: tuple[int, int, int] = (24, 72, 152),
    bars: list[tuple[str, float, float]] | None = None,
) -> bytes:
    """生成高对比度、视觉模型可精确识读的教学图表/数据卡片 PNG。"""
    width = 920
    height = max(420, 150 + len(rows) * 44 + (len(bars) * 48 + 40 if bars else 0))
    img = Image.new("RGB", (width, height), (250, 252, 255))
    draw = ImageDraw.Draw(img)
    title_font = _load_font(28)
    body_font = _load_font(22)

    draw.rectangle([0, 0, width, 78], fill=accent)
    draw.text((28, 22), title, fill=(255, 255, 255), font=title_font)

    y = 104
    for line in rows:
        draw.text((32, y), line, fill=(20, 28, 40), font=body_font)
        y += 42

    if bars:
        y += 16
        for label, value, max_val in bars:
            draw.text((32, y + 6), label, fill=(20, 28, 40), font=body_font)
            bar_x = 340
            bar_w = int(460 * max(0.05, min(1.0, value / max(max_val, 1e-6))))
            draw.rectangle([bar_x, y + 4, bar_x + bar_w, y + 34], fill=accent)
            draw.text((bar_x + bar_w + 14, y + 6), f"{value:g}", fill=(10, 10, 10), font=body_font)
            y += 46

    buf = BytesIO()
    img.save(buf, format="PNG")
    raw = buf.getvalue()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return raw


def _make_mention(
    *,
    attachment_id: str,
    filename: str,
    kind: str,
    mime: str,
    rel_path: str,
    extracted_rel_path: str = "",
    text_length: int = 0,
    size: int = 0,
    send_index: int = 1,
    kind_index: int = 1,
) -> AttachmentMention:
    """构造供 find_attachments 与 search_document 使用的附件元数据条目。"""
    return AttachmentMention(
        send_index=send_index,
        kind_index=kind_index,
        message_id=1,
        message_index=1,
        block_index=send_index,
        message_excerpt=f"已发送附件 {filename}",
        attachment_id=attachment_id,
        filename=filename,
        kind=kind,
        mime=mime,
        size=size,
        path="/" + rel_path.lstrip("/"),
        extracted_path="/" + extracted_rel_path.lstrip("/") if extracted_rel_path else "",
        text_length=text_length,
        extract_error="",
        send_count=1,
        analysis_count=0,
    )


def _pad_academic_doc(header: str, sections: list[tuple[str, str]], target_chars: int = 18500) -> str:
    """将核心章节扩展为 ~1.8~2.2 万字符长讲义，确保必须通过 search_document 精准检索细节。"""
    parts = [f"# {header}\n"]
    # 中间穿插带具体参数与背景论述的扩展段落，核心事实分布在首/中/尾各章
    filler_idx = 1
    for sec_title, sec_body in sections:
        parts.append(f"## {sec_title}\n\n{sec_body}\n")
        for sub in range(1, 5):
            parts.append(
                f"### 延伸讨论 {filler_idx}.{sub}：{sec_title} 的工程权衡与实验背景\n"
                f"在高校系统课程实验中，研究 {sec_title} 时需要综合考虑吞吐量、尾延迟、内存带宽、锁竞争与可观测性。"
                f"实验平台采用双路 32 核处理器与 NVMe 存储阵列，通过控制变量法记录不同并发线程数（1/4/16/64）下的系统行为，"
                f"并结合火焰图与硬件性能计数器（PMU）定位瓶颈。学生在撰写实验报告时，应清晰区分理论渐近复杂度与真实硬件缓存效应，"
                f"给出可复现的配置参数、统计置信区间及边界失败案例分析。\n"
            )
        filler_idx += 1
    text = "\n".join(parts)
    while len(text) < target_chars:
        text += (
            f"\n### 附录补充实验说明 #{filler_idx}\n"
            "本附录汇总课程历史实验常见问题：包括基准测试预热（Warm-up）不足导致冷启动方差偏大、"
            "测试脚本未绑定 NUMA 节点引发跨节点访存波动、以及未关闭 CPU 睿频导致的计时抖动。建议在评测前统一固定环境参数。\n"
        )
        filler_idx += 1
    return text


def _build_seeded_history(topic_hint: str) -> list[BaseMessage]:
    """构造逼真的前期学习多轮历史（约 7,500 估算 Token），确保评测时真实触发 ToolHistoryMiddleware 与 BudgetedSummary。"""
    long_block = (
        f"【课程前期背景资料 - {topic_hint}】在前期学习阶段，学生已经完成了计算机基础、数据结构、算法复杂度、"
        "离散数学与工程实验方法论的系统梳理。实验中特别强调：所有定量结论必须严格依据原始讲义、图表数值或代码实测输出，"
        "不得臆造数据；输出结构应清晰分点并保留关键英文术语与精确数值。"
    ) * 18

    msgs: list[BaseMessage] = [
        HumanMessage(
            id="seed-u1",
            content=f"老师你好，本学期我正在系统复习《{topic_hint}》，之前已经完成基础预习，请帮我核对前置知识清单。",
        ),
        AIMessage(
            id="seed-a1-call",
            content="",
            tool_calls=[
                {
                    "id": "seed-call-1",
                    "name": "read_file",
                    "args": {
                        "file_path": "/.temp/prereq_syllabus.md",
                        "note": "核对课程前置知识大纲 " + ("详细条目 " * 90),
                    },
                }
            ],
        ),
        ToolMessage(
            id="seed-t1",
            content="[历史前置大纲读取结果 1]\n" + long_block,
            tool_call_id="seed-call-1",
            name="read_file",
            status="success",
        ),
        AIMessage(
            id="seed-a1-ans",
            content="已核对课程前置知识清单，你对基础概念掌握扎实，后续我们可以直接深入核心讲义与实验案例。",
        ),
        HumanMessage(
            id="seed-u2",
            content="请帮我再回顾一下课程评分规范与常见实验陷阱，避免后面分析出错。",
        ),
        AIMessage(
            id="seed-a2-call",
            content="",
            tool_calls=[
                {
                    "id": "seed-call-2",
                    "name": "web_search",
                    "args": {"query": f"{topic_hint} university course lab grading rubric common pitfalls"},
                }
            ],
        ),
        ToolMessage(
            id="seed-t2",
            content="[历史课程实验规范检索结果 2]\n" + long_block,
            tool_call_id="seed-call-2",
            name="web_search",
            status="success",
        ),
        AIMessage(
            id="seed-a2-ans",
            content="已整理课程实验评分规范：核心要求包括定量指标准确、边界条件完整、代码可运行通过断言且文档结构清晰。",
        ),
        HumanMessage(
            id="seed-u3",
            content="再帮我确认一下上一次课堂讨论留下的延伸阅读摘要，然后我们就正式开始今天的新问题。",
        ),
        AIMessage(
            id="seed-a3-call",
            content="",
            tool_calls=[
                {
                    "id": "seed-call-3",
                    "name": "read_file",
                    "args": {
                        "file_path": "/.temp/reading_notes.md",
                        "note": "读取历史延伸阅读摘要 " + ("参考要点 " * 90),
                    },
                }
            ],
        ),
        ToolMessage(
            id="seed-t3",
            content="[历史延伸阅读笔记 3]\n" + long_block,
            tool_call_id="seed-call-3",
            name="read_file",
            status="success",
        ),
        AIMessage(
            id="seed-a3-ans",
            content="历史延伸阅读已同步完毕。现在请提出今天的具体学习任务、长文档追问或实验分析需求。",
        ),
    ]
    validate_messages(msgs)
    return msgs


# =============================================================================
# 20 条高校学习端到端评测用例构造
# =============================================================================


def _build_eval_cases() -> list[EvalCaseSpec]:
    """构建覆盖长文档多轮追问、图文联合分析、复杂任务拆解与产物校验的 20 条评测用例。"""
    cases: list[EvalCaseSpec] = []

    # -------------------------------------------------------------------------
    # A 类（7 条：E01~E07）：多轮长文档细节追问（需调用文档检索并跨轮保持上下文）
    # -------------------------------------------------------------------------

    def _setup_doc_case(
        att_id: str,
        filename: str,
        header: str,
        sections: list[tuple[str, str]],
    ) -> Callable[[Path], dict[str, AttachmentMention]]:
        """生成长文档工作区初始化回调。"""
        def _setup(ws: Path) -> dict[str, AttachmentMention]:
            """将长文档提取文本写入工作区附件目录并登记元数据。"""
            text = _pad_academic_doc(header, sections)
            ext_rel = f"attachments/{att_id}.extracted.md"
            raw_rel = f"attachments/{filename}"
            (ws / ext_rel).parent.mkdir(parents=True, exist_ok=True)
            (ws / ext_rel).write_text(text, encoding="utf-8")
            (ws / raw_rel).write_text(text[:200], encoding="utf-8")
            mention = _make_mention(
                attachment_id=att_id,
                filename=filename,
                kind="pdf",
                mime="application/pdf",
                rel_path=raw_rel,
                extracted_rel_path=ext_rel,
                text_length=len(text),
                size=len(text.encode("utf-8")),
            )
            return {att_id: mention}

        return _setup

    # E01: 操作系统虚拟内存与页面置换
    cases.append(
        EvalCaseSpec(
            case_id="E01",
            category="long_doc_multiturn",
            title="操作系统长讲义：虚拟内存 TLB 参数与跨轮 MGLRU 追问",
            setup_workspace=_setup_doc_case(
                "doc-os-01",
                "os_memory_notes.pdf",
                "操作系统内存管理专题讲义",
                [
                    (
                        "第一章 四级页表与 TLB 命中参数",
                        "实验测得某教学 CPU 的 L1 dTLB 容量为 96 项，命中延迟为 1.2 周期；"
                        "发生 TLB Miss 时四级页表（PML4/PDPT/PD/PT）遍历平均耗时 47 周期。"
                        "开启 2MB 透明大页后，TLB Reach 从 384KB 提升至 192MB，基准代号为 OS-MEM-96。",
                    ),
                    (
                        "第二章 页面置换算法与抖动控制",
                        "传统 LRU 在顺序大文件扫描下容易发生缓存污染。工作集窗口 Delta=250ms 时系统稳定，"
                        "若驻留集低于临界页帧数 1420 帧，缺页率飙升至 18.5% 并触发抖动（Thrashing）。",
                    ),
                    (
                        "第三章 Linux MGLRU 多代际回收",
                        "Linux 6.1 引入的 MGLRU（Multi-Gen LRU）维护 4 个活跃代际（MIN_NR_GENS=2, MAX_NR_GENS=4），"
                        "在本校实验集群实测中将 kswapd CPU 占用降低了 43.2%，OOM 触发次数从 19 次降至 1 次。",
                    ),
                ],
            ),
            attach_doc_excerpt_on_turn1="doc-os-01",
            turns=(
                "请先根据我上传的《操作系统内存管理专题讲义》（attachment_id=doc-os-01），检索第一章中关于 L1 dTLB 容量、TLB Miss 耗时及基准代号的精确数值，并记住我后续要求所有对比都采用“指标 | 数值 | 意义”三列 Markdown 表格。",
                "非常好！现在请继续检索同一份讲义第三章关于 Linux MGLRU 的代际数量与本校实测 kswapd 降幅，严格沿用我上一轮约定的三列 Markdown 表格格式输出，并结合上一轮的 TLB/抖动结论给出 1 条综合优化建议。",
            ),
            expected_tools_any=("search_document", "read_file", "grep"),
            rubric=(
                RubricPoint("R1", "准确检索并给出第一章 L1 dTLB=96、Miss=47 周期及基准代号 OS-MEM-96", required_all_keywords=("96", "47", "OS-MEM-96")),
                RubricPoint("R2", "第2轮准确检索第三章 MGLRU kswapd 降幅 43.2% 与代际数（2~4 / MAX_NR_GENS=4）", required_all_keywords=("43.2%", "MGLRU")),
                RubricPoint("R3", "第2轮严格保持第1轮约定的“指标 | 数值 | 意义”三列 Markdown 表格格式", required_all_keywords=("|", "指标", "数值")),
            ),
        )
    )

    # E02: 数据库 MVCC 与索引锁机制
    cases.append(
        EvalCaseSpec(
            case_id="E02",
            category="long_doc_multiturn",
            title="数据库长讲义：MVCC ReadView 与跨轮 Next-Key Lock 追问",
            setup_workspace=_setup_doc_case(
                "doc-db-02",
                "db_innodb_internals.pdf",
                "关系型数据库 InnoDB 内核讲义",
                [
                    (
                        "第一章 MVCC 与 ReadView 结构",
                        "InnoDB 每行记录隐含 6 字节 DB_TRX_ID 与 7 字节 DB_ROLL_PTR。"
                        "ReadView 包含 m_ids、min_trx_id、max_trx_id、creator_trx_id 四个核心字段。"
                        "在课程实验表 orders_lab（主键步长 10，数据为 10, 20, 30, 40）中，RC 每次 SELECT 重建 ReadView，RR 仅首次快照读建立。",
                    ),
                    (
                        "第二章 锁机制与幻读防御",
                        "对非唯一二级索引 idx_score 执行 SELECT ... FOR UPDATE 范围查询 score BETWEEN 70 AND 85 时，"
                        "InnoDB 加 Next-Key Lock（左开右闭区间）并在末尾追加 Gap Lock，实验编号为 DB-LOCK-7085。",
                    ),
                    (
                        "第三章 Buffer Pool 与刷盘策略",
                        "实验配置 innodb_buffer_pool_size=24GB，old sublist 比例为 37%，innodb_old_blocks_time=1000ms，"
                        "有效防止全表扫描污染热数据区。",
                    ),
                ],
            ),
            attach_doc_excerpt_on_turn1="doc-db-02",
            turns=(
                "请检索《关系型数据库 InnoDB 内核讲义》（attachment_id=doc-db-02）第一章，列出 ReadView 的四个核心字段以及 DB_TRX_ID/DB_ROLL_PTR 的字节长度。",
                "接着请检索同一份讲义第二章和第三章，说明实验编号 DB-LOCK-7085 对应的加锁机制，以及 Buffer Pool 的 old sublist 比例和隔离时长。",
            ),
            expected_tools_any=("search_document", "read_file", "grep"),
            rubric=(
                RubricPoint("R1", "准确列出 ReadView 四字段及 DB_TRX_ID(6字节)/DB_ROLL_PTR(7字节)", required_all_keywords=("min_trx_id", "max_trx_id", "6", "7")),
                RubricPoint("R2", "第2轮准确命中实验编号 DB-LOCK-7085 与 Next-Key Lock / Gap Lock 机制", required_all_keywords=("DB-LOCK-7085", "Next-Key")),
                RubricPoint("R3", "第2轮准确给出 Buffer Pool old sublist 37% 与 1000ms 参数", required_all_keywords=("37%", "1000")),
            ),
        )
    )

    # E03: 分布式系统 Raft 共识
    cases.append(
        EvalCaseSpec(
            case_id="E03",
            category="long_doc_multiturn",
            title="分布式系统长讲义：Raft 选举参数与跨轮 Figure 8 快照追问",
            setup_workspace=_setup_doc_case(
                "doc-dist-03",
                "raft_consensus_manual.pdf",
                "分布式一致性与 Raft 工程实现讲义",
                [
                    (
                        "第一章 Leader 选举与任期控制",
                        "课程实验集群 raft-edu-5 采用 5 节点部署（容错 f=2），心跳间隔设为 45ms，随机选举超时窗口为 220ms~380ms。"
                        "Candidate 必须满足日志最新性检验（优先比较 lastLogTerm，相同则比较 lastLogIndex）方可获得选票。",
                    ),
                    (
                        "第二章 Figure 8 安全性反例",
                        "Raft 禁止新任 Leader 仅凭多数派副本数量直接提交前任任期（old term）的日志条目；"
                        "必须先将当前任期的一条新日志（或空操作 no-op 日志）复制到多数派，通过日志匹配性质间接提交前任日志，故障演练编号 RAFT-FIG8-T4。",
                    ),
                    (
                        "第三章 日志压缩与 InstallSnapshot",
                        "当本地 WAL 日志超过阈值 64MB 或日志条目数超过 50000 条时触发快照（Snapshot），"
                        "落后的 Follower 通过 InstallSnapshot RPC 按 512KB 分块同步状态机。",
                    ),
                ],
            ),
            attach_doc_excerpt_on_turn1="doc-dist-03",
            turns=(
                "请检索《分布式一致性与 Raft 工程实现讲义》（attachment_id=doc-dist-03）第一章，给出实验集群的心跳间隔、选举超时区间及日志最新性比较规则。",
                "请继续检索第二章和第三章，解释故障演练编号 RAFT-FIG8-T4 的核心安全规则，以及触发 InstallSnapshot 的日志大小/条数阈值和分块大小。",
            ),
            expected_tools_any=("search_document", "read_file", "grep"),
            rubric=(
                RubricPoint("R1", "第1轮准确提取心跳 45ms、选举超时 220ms~380ms 及 lastLogTerm/lastLogIndex 规则", required_all_keywords=("45ms", "220", "380")),
                RubricPoint("R2", "第2轮准确说明 RAFT-FIG8-T4 禁止直接提交前任任期日志、需通过当前任期日志间接提交", required_all_keywords=("RAFT-FIG8-T4", "间接")),
                RubricPoint("R3", "第2轮准确提取快照阈值 64MB / 50000 条及 InstallSnapshot 512KB 分块", required_all_keywords=("64MB", "50000", "512KB")),
            ),
        )
    )

    # E04: 计算机网络 BBR 与 QUIC
    cases.append(
        EvalCaseSpec(
            case_id="E04",
            category="long_doc_multiturn",
            title="计算机网络长讲义：TCP BBR 状态机与跨轮 QUIC 对比追问",
            setup_workspace=_setup_doc_case(
                "doc-net-04",
                "network_transport_notes.pdf",
                "高级计算机网络传输层协议讲义",
                [
                    (
                        "第一章 TCP BBR 拥塞控制状态机",
                        "BBR 维护 Startup、Drain、ProbeBW、ProbeRTT 四个状态。"
                        "在 Startup 阶段增益系数 pacing_gain=2.89，当连续 3 轮 RTT 测得带宽增长不足 25% 时切入 Drain。"
                        "在校园广域网测试 NET-BBR-100（100Mbps, RTT=68ms, 1.5%丢包）中，BBR 吞吐达 91.4Mbps，CUBIC 仅 27.6Mbps。",
                    ),
                    (
                        "第二章 QUIC 与 HTTP/3 弱网优化",
                        "HTTP/2 在单条 TCP 连接上存在传输层队头阻塞（HOL Blocking）。"
                        "QUIC 基于 UDP 实现独立流多路复用，采用 64-bit Connection ID 支持 Wi-Fi 到 5G 的无缝连接迁移，"
                        "实验测得 0-RTT 建连恢复将移动端首包 P95 延迟从 245ms 降至 92ms。",
                    ),
                ],
            ),
            attach_doc_excerpt_on_turn1="doc-net-04",
            turns=(
                "请检索《高级计算机网络传输层协议讲义》（attachment_id=doc-net-04）第一章，提取 BBR 四个状态名称以及实验 NET-BBR-100 中 BBR 与 CUBIC 的吞吐实测数据。",
                "接着请检索第二章关于 QUIC 连接迁移与 0-RTT 首包 P95 延迟的实验数据，并与上一轮 BBR 相比，总结二者分别解决网络传输中的哪一类瓶颈。",
            ),
            expected_tools_any=("search_document", "read_file", "grep"),
            rubric=(
                RubricPoint("R1", "准确提取 BBR 四状态与 NET-BBR-100 数据（91.4Mbps vs 27.6Mbps）", required_all_keywords=("ProbeBW", "ProbeRTT", "91.4", "27.6")),
                RubricPoint("R2", "第2轮准确提取 QUIC Connection ID 与 P95 延迟 245ms 降至 92ms", required_all_keywords=("Connection ID", "245", "92")),
                RubricPoint("R3", "清晰区分 BBR（拥塞控制/高BDP丢包吞吐）与 QUIC（队头阻塞/建连与迁移延迟）", required_any_keywords=("队头阻塞", "HOL")),
            ),
        )
    )

    # E05: 计算机体系结构乱序执行与伪共享
    cases.append(
        EvalCaseSpec(
            case_id="E05",
            category="long_doc_multiturn",
            title="体系结构长讲义：乱序执行 ROB 与跨轮 MESI 伪共享追问",
            setup_workspace=_setup_doc_case(
                "doc-arch-05",
                "cpu_microarch_lecture.pdf",
                "现代处理器微架构与缓存一致性讲义",
                [
                    (
                        "第一章 超标量乱序执行与重排序缓冲",
                        "教学处理器核心 ARCH-CORE-X4 配备 224 项重排序缓冲（ROB）和 192 个物理整型寄存器，"
                        "通过寄存器重命名消除 WAR 和 WAW 假数据依赖。TAGE 分支预测器失误惩罚为 17 个时钟周期。",
                    ),
                    (
                        "第二章 MESI 协议与伪共享实验",
                        "L1 Cache 行大小为 64 字节。在 8 线程计数器累加实验 FALSE-SHARE-08 中，未对齐结构体因频繁触发 MESI 的 Invalid/RFO 总线事务，"
                        "耗时高达 418ms；使用 C++ alignas(64) 填充隔离后，耗时锐减至 39ms，加速比达 10.72 倍。",
                    ),
                ],
            ),
            attach_doc_excerpt_on_turn1="doc-arch-05",
            turns=(
                "请检索《现代处理器微架构与缓存一致性讲义》（attachment_id=doc-arch-05）第一章，说明核心 ARCH-CORE-X4 的 ROB 容量、物理整型寄存器数量及分支预测失误代价。",
                "再请检索第二章伪共享实验 FALSE-SHARE-08 的未对齐耗时、alignas(64) 对齐后耗时及加速比，并简要说明 MESI 协议为何产生性能退化。",
            ),
            expected_tools_any=("search_document", "read_file", "grep"),
            rubric=(
                RubricPoint("R1", "准确提取 ARCH-CORE-X4 的 ROB=224、192 寄存器与 17 周期分支失误惩罚", required_all_keywords=("224", "192", "17")),
                RubricPoint("R2", "第2轮准确提取 FALSE-SHARE-08 耗时 418ms -> 39ms 及 10.72 倍加速比", required_all_keywords=("418", "39", "10.72")),
                RubricPoint("R3", "准确解释 64 字节缓存行与 MESI 失效/RFO 机制", required_all_keywords=("64", "MESI")),
            ),
        )
    )

    # E06: 编译原理 SSA 与寄存器分配
    cases.append(
        EvalCaseSpec(
            case_id="E06",
            category="long_doc_multiturn",
            title="编译原理长讲义：LLVM SSA Phi 节点与跨轮图着色分配追问",
            setup_workspace=_setup_doc_case(
                "doc-comp-06",
                "compiler_llvm_opt.pdf",
                "编译原理与 LLVM 中后端优化讲义",
                [
                    (
                        "第一章 静态单赋值（SSA）与支配边界",
                        "在 SSA 形式中每个虚拟寄存器只被静态赋值一次，控制流汇合点按支配边界（Dominance Frontier）插入 Phi 节点。"
                        "实验基准 COMP-SSA-21 显示，开启 mem2reg 与 GVN 优化后，冗余加载指令减少 62.5%。",
                    ),
                    (
                        "第二章 图着色寄存器分配（Chaitin-Briggs）",
                        "干涉图（Interference Graph）中每个节点代表活跃变量，边代表活跃区间重叠。当节点度数小于可用物理寄存器数 K=14 时可安全压栈简化；"
                        "若发生溢出（Spill），按循环嵌套权重公式 cost = (uses + defs) * 10^depth / degree 选择最低代价变量写回栈帧，实验代号 REG-ALLOC-K14。",
                    ),
                ],
            ),
            attach_doc_excerpt_on_turn1="doc-comp-06",
            turns=(
                "请检索《编译原理与 LLVM 中后端优化讲义》（attachment_id=doc-comp-06）第一章，说明 Phi 节点的插入依据以及基准 COMP-SSA-21 的冗余加载降幅。",
                "请继续检索第二章，提取 Chaitin-Briggs 算法中可用寄存器数 K、溢出代价公式及实验代号 REG-ALLOC-K14，并说明 SSA 形式如何简化活跃分析与优化。",
            ),
            expected_tools_any=("search_document", "read_file", "grep"),
            rubric=(
                RubricPoint("R1", "准确提取支配边界（Dominance Frontier）与 COMP-SSA-21 降幅 62.5%", required_all_keywords=("62.5%", "Phi")),
                RubricPoint("R2", "第2轮准确提取 K=14、REG-ALLOC-K14 与溢出代价公式特征", required_all_keywords=("14", "REG-ALLOC-K14")),
                RubricPoint("R3", "第2轮结合第1轮 SSA 特性清晰说明对中后端优化/活跃分析的帮助", required_any_keywords=("SSA", "静态单赋值")),
            ),
        )
    )

    # E07: 机器学习 Transformer 与 FlashAttention
    cases.append(
        EvalCaseSpec(
            case_id="E07",
            category="long_doc_multiturn",
            title="机器学习长讲义：RoPE 编码与跨轮 FlashAttention 访存分析",
            setup_workspace=_setup_doc_case(
                "doc-ml-07",
                "llm_architecture_notes.pdf",
                "大模型架构与高效注意力机制讲义",
                [
                    (
                        "第一章 缩放点积注意力与 RoPE",
                        "标准自注意力计算复杂度与显存占用均为 O(N^2)，其中 N 为序列长度。缩放因子为 1/sqrt(d_k) 以防 softmax 梯度消失。"
                        "RoPE（Rotary Position Embedding）默认基频 theta=10000，在长上下文外推实验 ML-ROPE-32K 中将基频调至 500000 以支持 32K 窗口。",
                    ),
                    (
                        "第二章 FlashAttention IO 感知分块",
                        "FlashAttention 通过 Tiling 分块与在线 Softmax（Online Softmax）避免在 HBM 中物化 N×N 注意力矩阵，"
                        "将额外显存降至 O(N)，HBM 访存量降至 O(N^2 * d^2 / M)（M 为片上 SRAM 容量）。"
                        "本校 A100(80GB) 实测（代号 FLASH-ATTN-8K，序列长 8192）显示端到端训练提速 2.85 倍，峰值显存下降 68.4%。",
                    ),
                ],
            ),
            attach_doc_excerpt_on_turn1="doc-ml-07",
            turns=(
                "请检索《大模型架构与高效注意力机制讲义》（attachment_id=doc-ml-07）第一章，提取标准注意力显存复杂度以及实验 ML-ROPE-32K 中 RoPE 基频调整前后的数值。",
                "接着检索第二章 FlashAttention 的实测代号 FLASH-ATTN-8K，提取 HBM 访存复杂度、加速倍数与峰值显存降幅，并对比第一章说明为何能突破长上下文显存墙。",
            ),
            expected_tools_any=("search_document", "read_file", "grep"),
            rubric=(
                RubricPoint("R1", "准确提取 O(N^2) 与 ML-ROPE-32K 基频 10000 -> 500000", required_all_keywords=("10000", "500000", "ML-ROPE-32K")),
                RubricPoint("R2", "第2轮准确提取 FLASH-ATTN-8K 加速 2.85 倍与峰值显存下降 68.4%", required_all_keywords=("FLASH-ATTN-8K", "2.85", "68.4%")),
                RubricPoint("R3", "准确说明 Tiling/Online Softmax 与 O(N) 显存优化机理", required_all_keywords=("O(N)", "HBM")),
            ),
        )
    )

    # -------------------------------------------------------------------------
    # B 类（6 条：E08~E13）：多轮图片/文档关联分析与对比
    # -------------------------------------------------------------------------

    # E08: 性能图表 + 实验验收文档
    def _setup_e08(ws: Path) -> dict[str, AttachmentMention]:
        """生成 Redis/RocksDB 对比图与验收阈值文档。"""
        img_rel = "attachments/kv_bench_chart.png"
        raw = _render_card_png(
            ws / img_rel,
            title="KV Store Benchmark (16 Threads, 1KB Value)",
            rows=[
                "Engine A (Redis-7):   QPS = 148,000 | P99 = 1.8 ms",
                "Engine B (RocksDB):   QPS =  62,500 | P99 = 6.4 ms",
                "Engine C (SQLite-WAL): QPS = 19,200 | P99 = 14.5 ms",
            ],
            bars=[("Redis-7 QPS (k)", 148, 160), ("RocksDB QPS (k)", 62.5, 160), ("SQLite QPS (k)", 19.2, 160)],
        )
        doc_text = _pad_academic_doc(
            "存储引擎实验验收标准手册",
            [
                (
                    "第一章 在线服务 SLA 验收阈值",
                    "课程项目《高并发缓存与持久化存储》规定：在线读路径引擎必须同时满足 QPS >= 50,000 且 P99 延迟 <= 8.0 ms；"
                    "同时若要求强磁盘持久化（非纯内存），必须支持 LSM-Tree 写前日志（WAL）落盘，验收代号 SLA-KV-50K。",
                )
            ],
            target_chars=8000,
        )
        ext_rel = "attachments/doc-sla-08.extracted.md"
        doc_rel = "attachments/kv_sla_manual.pdf"
        (ws / ext_rel).write_text(doc_text, encoding="utf-8")
        (ws / doc_rel).write_text(doc_text[:200], encoding="utf-8")
        return {
            "img-kv-08": _make_mention(
                attachment_id="img-kv-08", filename="kv_bench_chart.png", kind="image", mime="image/png",
                rel_path=img_rel, size=len(raw), send_index=1, kind_index=1,
            ),
            "doc-sla-08": _make_mention(
                attachment_id="doc-sla-08", filename="kv_sla_manual.pdf", kind="pdf", mime="application/pdf",
                rel_path=doc_rel, extracted_rel_path=ext_rel, text_length=len(doc_text), size=len(doc_text.encode()),
                send_index=2, kind_index=1,
            ),
        }

    cases.append(
        EvalCaseSpec(
            case_id="E08",
            category="multimodal_cross_analysis",
            title="图文关联分析：KV 存储基准图表对照实验 SLA 验收手册",
            setup_workspace=_setup_e08,
            attach_images_on_turn1=("img-kv-08",),
            attach_doc_excerpt_on_turn1="doc-sla-08",
            turns=(
                "请查看我上传的存储引擎基准测试图（attachment_id=img-kv-08），准确提取 Redis-7、RocksDB 与 SQLite-WAL 各自的 QPS 和 P99 延迟数值。",
                "现在请结合我同时上传的《存储引擎实验验收标准手册》（attachment_id=doc-sla-08），核对哪些引擎满足 QPS 与 P99 阈值，若额外要求基于 LSM-Tree 强磁盘持久化应选择哪一个，并引用验收代号。",
            ),
            expected_tools_any=("review", "read_file", "search_document"),
            rubric=(
                RubricPoint("R1", "准确识图提取三款引擎 QPS（148,000 / 62,500 / 19,200）及 P99（1.8 / 6.4 / 14.5 ms）", required_all_keywords=("148", "62", "19", "6.4")),
                RubricPoint("R2", "对照文档阈值（QPS>=50000, P99<=8ms）正确判定 Redis-7 与 RocksDB 达标、SQLite-WAL 不达标", required_all_keywords=("RocksDB", "SQLite")),
                RubricPoint("R3", "结合 LSM-Tree 持久化要求准确推荐 RocksDB 并给出验收代号 SLA-KV-50K", required_all_keywords=("SLA-KV-50K", "RocksDB")),
            ),
        )
    )

    # E09: 双图对比 + 训练日志文档
    def _setup_e09(ws: Path) -> dict[str, AttachmentMention]:
        """生成双模型训练曲线卡片图与超参文档。"""
        img_a_rel = "attachments/model_alpha_curve.png"
        raw_a = _render_card_png(
            ws / img_a_rel,
            title="Model Alpha Training Log (LR = 1e-2, No Weight Decay)",
            rows=[
                "Epoch 10: Train Loss = 0.62 | Val Loss = 0.68",
                "Epoch 20: Train Loss = 0.25 | Val Loss = 0.44 (Best Val)",
                "Epoch 30: Train Loss = 0.08 | Val Loss = 0.79 (Overfitting!)",
                "Final Test Accuracy = 81.4%",
            ],
            accent=(168, 48, 48),
        )
        img_b_rel = "attachments/model_beta_curve.png"
        raw_b = _render_card_png(
            ws / img_b_rel,
            title="Model Beta Training Log (LR = 3e-4, Cosine + WD=0.01)",
            rows=[
                "Epoch 10: Train Loss = 0.71 | Val Loss = 0.73",
                "Epoch 20: Train Loss = 0.34 | Val Loss = 0.38",
                "Epoch 30: Train Loss = 0.19 | Val Loss = 0.24 (Best Val)",
                "Final Test Accuracy = 92.6%",
            ],
            accent=(26, 128, 76),
        )
        doc_text = _pad_academic_doc(
            "深度学习课程实验二：正则化与学习率调度说明",
            [
                (
                    "第一章 过拟合判定与调参指引",
                    "实验规范 EXP-DL-WD01 指出：当 Val Loss 反弹超过最低点 0.20 以上且 Train Loss 持续低于 0.10 时，判定为严重过拟合。"
                    "推荐采用 AdamW 配合 Cosine Annealing 退火与 Weight Decay=0.01，并在验证集最低点启用 Early Stopping。",
                )
            ],
            target_chars=7500,
        )
        ext_rel = "attachments/doc-dl-09.extracted.md"
        doc_rel = "attachments/dl_lab2_guide.pdf"
        (ws / ext_rel).write_text(doc_text, encoding="utf-8")
        (ws / doc_rel).write_text(doc_text[:200], encoding="utf-8")
        return {
            "img-alpha-09": _make_mention(
                attachment_id="img-alpha-09", filename="model_alpha_curve.png", kind="image", mime="image/png",
                rel_path=img_a_rel, size=len(raw_a), send_index=1, kind_index=1,
            ),
            "img-beta-09": _make_mention(
                attachment_id="img-beta-09", filename="model_beta_curve.png", kind="image", mime="image/png",
                rel_path=img_b_rel, size=len(raw_b), send_index=2, kind_index=2,
            ),
            "doc-dl-09": _make_mention(
                attachment_id="doc-dl-09", filename="dl_lab2_guide.pdf", kind="pdf", mime="application/pdf",
                rel_path=doc_rel, extracted_rel_path=ext_rel, text_length=len(doc_text), size=len(doc_text.encode()),
                send_index=3, kind_index=1,
            ),
        }

    cases.append(
        EvalCaseSpec(
            case_id="E09",
            category="multimodal_cross_analysis",
            title="双图+文档联合对比：Alpha 与 Beta 训练过拟合归因分析",
            setup_workspace=_setup_e09,
            attach_images_on_turn1=("img-alpha-09", "img-beta-09"),
            attach_doc_excerpt_on_turn1="doc-dl-09",
            turns=(
                "请先读取并对比我上传的两张训练记录图（img-alpha-09 与 img-beta-09），列出两个模型在 Epoch 20 和 Epoch 30 的 Val Loss 以及最终 Test Accuracy。",
                "结合实验指导文档（doc-dl-09）中的规范 EXP-DL-WD01，判断哪个模型触发了严重过拟合判定标准，并定量说明验证损失反弹幅度与改进超参组合。",
            ),
            expected_tools_any=("review", "read_file", "search_document"),
            rubric=(
                RubricPoint("R1", "准确提取两图关键指标：Alpha(Val 0.44->0.79, Test 81.4%) 与 Beta(Val 0.38->0.24, Test 92.6%)", required_all_keywords=("0.44", "0.79", "81.4", "92.6")),
                RubricPoint("R2", "正确引用文档规范 EXP-DL-WD01 并判定 Model Alpha 触发严重过拟合（反弹 0.35 > 0.20）", required_all_keywords=("EXP-DL-WD01", "Alpha")),
                RubricPoint("R3", "结合文档指出 Cosine Annealing + Weight Decay=0.01 / Early Stopping 改进方案", required_all_keywords=("0.01", "Early Stopping")),
            ),
        )
    )

    # E10: 系统拓扑图 + 故障复盘文档
    def _setup_e10(ws: Path) -> dict[str, AttachmentMention]:
        """生成微服务拓扑图与缓存雪崩故障复盘文档。"""
        img_rel = "attachments/micro_topology.png"
        raw = _render_card_png(
            ws / img_rel,
            title="Campus Course Selection Topology (Peak 12,000 QPS)",
            rows=[
                "[Client] --> [Nginx Gateway (3 nodes)] --> [Course API (6 pods)]",
                "                                                 |",
                "                      +--------------------------+---------------------+",
                "                      v                                                v",
                "          [Single Redis Node (No Replica, TTL=3600s)]       [MySQL Primary (Max 800 QPS)]",
            ],
            accent=(72, 46, 138),
        )
        doc_text = _pad_academic_doc(
            "选课系统 10:00 故障复盘记录",
            [
                (
                    "第一章 事故时间线与日志特征",
                    "故障编号 INC-CACHE-1000：09:00 批量预热全部热门课程缓存且统一设置固定过期时间 TTL=3600s。"
                    "10:00:00 全部热点 Key 同时失效，瞬间 11,200 QPS 穿透至 MySQL Primary，远超其 800 QPS 上限导致连接池耗尽（HTTP 503）。",
                )
            ],
            target_chars=7500,
        )
        ext_rel = "attachments/doc-inc-10.extracted.md"
        doc_rel = "attachments/incident_report.pdf"
        (ws / ext_rel).write_text(doc_text, encoding="utf-8")
        (ws / doc_rel).write_text(doc_text[:200], encoding="utf-8")
        return {
            "img-topo-10": _make_mention(
                attachment_id="img-topo-10", filename="micro_topology.png", kind="image", mime="image/png",
                rel_path=img_rel, size=len(raw), send_index=1, kind_index=1,
            ),
            "doc-inc-10": _make_mention(
                attachment_id="doc-inc-10", filename="incident_report.pdf", kind="pdf", mime="application/pdf",
                rel_path=doc_rel, extracted_rel_path=ext_rel, text_length=len(doc_text), size=len(doc_text.encode()),
                send_index=2, kind_index=1,
            ),
        }

    cases.append(
        EvalCaseSpec(
            case_id="E10",
            category="multimodal_cross_analysis",
            title="架构图+复盘文档联查：选课系统缓存雪崩与单点改造",
            setup_workspace=_setup_e10,
            attach_images_on_turn1=("img-topo-10",),
            attach_doc_excerpt_on_turn1="doc-inc-10",
            turns=(
                "请分析我上传的选课系统拓扑图（img-topo-10），指出图中各层节点规模以及存在哪些架构单点/容量瓶颈。",
                "结合复盘文档（doc-inc-10）中的事故编号与 10:00 流量数据，解释故障根因（区分缓存雪崩与单点风险）并给出至少 3 条可落地的架构改造方案。",
            ),
            expected_tools_any=("review", "read_file", "search_document"),
            rubric=(
                RubricPoint("R1", "准确识图提取 Nginx(3)/API(6)/单节点 Redis(No Replica, TTL=3600s)/MySQL(800 QPS)", required_all_keywords=("Redis", "800", "3600")),
                RubricPoint("R2", "关联复盘文档命中 INC-CACHE-1000、11,200 QPS 穿透与缓存雪崩根因", required_all_keywords=("INC-CACHE-1000", "雪崩")),
                RubricPoint("R3", "提出随机 TTL/高可用集群（哨兵/Cluster）/互斥锁或限流降级等完整改造方案", required_any_keywords=("随机", "集群", "哨兵", "限流")),
            ),
        )
    )

    # E11: 进程状态图 + 调度策略讲义
    def _setup_e11(ws: Path) -> dict[str, AttachmentMention]:
        """生成五态进程转换图与调度讲义文档。"""
        img_rel = "attachments/process_states.png"
        raw = _render_card_png(
            ws / img_rel,
            title="Five-State Process Transition Diagram (OS-LAB-5)",
            rows=[
                "1) New --[Admit]--> Ready",
                "2) Ready --[Dispatch (Scheduler)]--> Running",
                "3) Running --[Time Quantum Expired]--> Ready",
                "4) Running --[Wait for I/O or Lock]--> Blocked",
                "5) Blocked --[I/O Complete / Signal]--> Ready",
                "6) Running --[Exit]--> Terminated",
            ],
            accent=(24, 98, 128),
        )
        doc_text = _pad_academic_doc(
            "操作系统进程调度策略讲义（MLFQ 与 CFS）",
            [
                (
                    "第一章 MLFQ 多级反馈队列规则",
                    "课程调度实验 SCHED-MLFQ-3 设置 3 级队列 Q0(时间片 10ms)、Q1(20ms)、Q2(40ms)。"
                    "若进程在 Running 状态因时间片耗尽被抢占，优先级降一级；若在时间片用完前主动因 I/O 阻塞进入 Blocked，"
                    "唤醒返回 Ready 时保持原队列优先级不变（防止交互式任务被惩罚）。每隔 200ms 执行一次 Priority Boost 防止饥饿。",
                )
            ],
            target_chars=7500,
        )
        ext_rel = "attachments/doc-sched-11.extracted.md"
        doc_rel = "attachments/os_sched_notes.pdf"
        (ws / ext_rel).write_text(doc_text, encoding="utf-8")
        (ws / doc_rel).write_text(doc_text[:200], encoding="utf-8")
        return {
            "img-proc-11": _make_mention(
                attachment_id="img-proc-11", filename="process_states.png", kind="image", mime="image/png",
                rel_path=img_rel, size=len(raw), send_index=1, kind_index=1,
            ),
            "doc-sched-11": _make_mention(
                attachment_id="doc-sched-11", filename="os_sched_notes.pdf", kind="pdf", mime="application/pdf",
                rel_path=doc_rel, extracted_rel_path=ext_rel, text_length=len(doc_text), size=len(doc_text.encode()),
                send_index=2, kind_index=1,
            ),
        }

    cases.append(
        EvalCaseSpec(
            case_id="E11",
            category="multimodal_cross_analysis",
            title="状态图+调度讲义关联：进程状态迁移与 MLFQ 队列升降级",
            setup_workspace=_setup_e11,
            attach_images_on_turn1=("img-proc-11",),
            attach_doc_excerpt_on_turn1="doc-sched-11",
            turns=(
                "请读取进程状态转换图（img-proc-11），列出 Running 状态可以转换到的三种目标状态及各自触发条件。",
                "结合调度讲义（doc-sched-11）中的实验 SCHED-MLFQ-3 参数，对比 Running 因时间片耗尽回到 Ready 与因 I/O 进入 Blocked 再唤醒后在 MLFQ 队列中的优先级差异，以及如何防饥饿。",
            ),
            expected_tools_any=("review", "read_file", "search_document"),
            rubric=(
                RubricPoint("R1", "准确识图列出 Running -> Ready(时间片耗尽)、Blocked(I/O或锁)、Terminated(Exit)", required_all_keywords=("Ready", "Blocked", "Terminated")),
                RubricPoint("R2", "准确引用 SCHED-MLFQ-3 三级时间片（10ms/20ms/40ms）并区分降级与保持原队列", required_all_keywords=("SCHED-MLFQ-3", "10", "20", "40")),
                RubricPoint("R3", "准确指出每 200ms 执行 Priority Boost 防止饥饿", required_all_keywords=("200", "Priority Boost")),
            ),
        )
    )

    # E12: SQL EXPLAIN 截图 + 调优手册
    def _setup_e12(ws: Path) -> dict[str, AttachmentMention]:
        """生成 SQL EXPLAIN 卡片图与索引调优手册。"""
        img_rel = "attachments/explain_plan.png"
        raw = _render_card_png(
            ws / img_rel,
            title="MySQL EXPLAIN: SELECT id, score FROM exams WHERE course_id=101 ORDER BY created_at DESC",
            rows=[
                "table: exams | type: ALL | possible_keys: NULL | key: NULL",
                "rows: 842,000 | filtered: 10.00",
                "Extra: Using where; Using filesort",
            ],
            accent=(140, 82, 20),
        )
        doc_text = _pad_academic_doc(
            "数据库 SQL 性能调优实验手册",
            [
                (
                    "第一章 复合索引与覆盖索引设计规范",
                    "调优规范 SQL-OPT-COV3 规定：面对等值过滤列（course_id）+ 排序列（created_at）+ 投影列（score）的查询，"
                    "应优先建立联合索引 idx_course_time_score(course_id, created_at, score)，"
                    "使执行计划由 type=ALL 升级为 type=ref，同时消除 Using filesort 并触发 Using index（覆盖索引免回表）。",
                )
            ],
            target_chars=7500,
        )
        ext_rel = "attachments/doc-sql-12.extracted.md"
        doc_rel = "attachments/sql_tuning_guide.pdf"
        (ws / ext_rel).write_text(doc_text, encoding="utf-8")
        (ws / doc_rel).write_text(doc_text[:200], encoding="utf-8")
        return {
            "img-sql-12": _make_mention(
                attachment_id="img-sql-12", filename="explain_plan.png", kind="image", mime="image/png",
                rel_path=img_rel, size=len(raw), send_index=1, kind_index=1,
            ),
            "doc-sql-12": _make_mention(
                attachment_id="doc-sql-12", filename="sql_tuning_guide.pdf", kind="pdf", mime="application/pdf",
                rel_path=doc_rel, extracted_rel_path=ext_rel, text_length=len(doc_text), size=len(doc_text.encode()),
                send_index=2, kind_index=1,
            ),
        }

    cases.append(
        EvalCaseSpec(
            case_id="E12",
            category="multimodal_cross_analysis",
            title="执行计划图+调优手册：全表扫描与 filesort 联合覆盖索引优化",
            setup_workspace=_setup_e12,
            attach_images_on_turn1=("img-sql-12",),
            attach_doc_excerpt_on_turn1="doc-sql-12",
            turns=(
                "请读取我上传的 MySQL EXPLAIN 截图（img-sql-12），提取查询语句以及 type、key、rows、Extra 四个关键性能瓶颈字段。",
                "结合调优手册（doc-sql-12）中的规范 SQL-OPT-COV3，给出具体的建索引 DDL 语句，并说明优化后 type 与 Extra 字段预期发生的变化。",
            ),
            expected_tools_any=("review", "read_file", "search_document"),
            rubric=(
                RubricPoint("R1", "准确识图提取 type=ALL、key=NULL、rows=842,000 与 Using filesort", required_all_keywords=("ALL", "842", "filesort")),
                RubricPoint("R2", "准确引用规范 SQL-OPT-COV3 并给出覆盖复合索引 (course_id, created_at, score)", required_all_keywords=("SQL-OPT-COV3", "course_id", "created_at", "score")),
                RubricPoint("R3", "准确说明优化后变为 type=ref、消除 filesort 并命中 Using index", required_all_keywords=("ref", "Using index")),
            ),
        )
    )

    # E13: 量化显存柱状图 + 论文节选
    def _setup_e13(ws: Path) -> dict[str, AttachmentMention]:
        """生成 FP32/FP16/INT8/INT4 量化柱状图与论文文档。"""
        img_rel = "attachments/quant_vram_chart.png"
        raw = _render_card_png(
            ws / img_rel,
            title="7B LLM Inference Benchmark (VRAM GB & Latency ms/tok)",
            rows=[
                "FP32: VRAM = 28.4 GB | Latency = 42.0 ms/tok | MMLU = 68.5%",
                "FP16: VRAM = 14.6 GB | Latency = 18.5 ms/tok | MMLU = 68.4%",
                "INT8: VRAM =  8.2 GB | Latency = 11.2 ms/tok | MMLU = 68.1%",
                "INT4: VRAM =  4.9 GB | Latency =  7.4 ms/tok | MMLU = 65.2%",
            ],
            bars=[("FP32 VRAM (GB)", 28.4, 30), ("FP16 VRAM (GB)", 14.6, 30), ("INT8 VRAM (GB)", 8.2, 30), ("INT4 VRAM (GB)", 4.9, 30)],
            accent=(32, 112, 130),
        )
        doc_text = _pad_academic_doc(
            "模型量化部署课程论文节选",
            [
                (
                    "第一章 部署精度与显存红线",
                    "实验标准 QUANT-EDGE-12G 规定：实验室单卡 RTX 4070 显存硬上限为 12.0 GB，且课程作业要求 MMLU 精度下降不得超过 FP32 基线的 1.0 个百分点。"
                    "在满足两项约束的前提下应选择延迟最低的量化方案；若需进一步压至 INT4，必须采用 QAT 或 AWQ 校准缓解精度滑坡。",
                )
            ],
            target_chars=7500,
        )
        ext_rel = "attachments/doc-quant-13.extracted.md"
        doc_rel = "attachments/quant_paper_excerpt.pdf"
        (ws / ext_rel).write_text(doc_text, encoding="utf-8")
        (ws / doc_rel).write_text(doc_text[:200], encoding="utf-8")
        return {
            "img-quant-13": _make_mention(
                attachment_id="img-quant-13", filename="quant_vram_chart.png", kind="image", mime="image/png",
                rel_path=img_rel, size=len(raw), send_index=1, kind_index=1,
            ),
            "doc-quant-13": _make_mention(
                attachment_id="doc-quant-13", filename="quant_paper_excerpt.pdf", kind="pdf", mime="application/pdf",
                rel_path=doc_rel, extracted_rel_path=ext_rel, text_length=len(doc_text), size=len(doc_text.encode()),
                send_index=2, kind_index=1,
            ),
        }

    cases.append(
        EvalCaseSpec(
            case_id="E13",
            category="multimodal_cross_analysis",
            title="柱状图+论文约束：7B 模型量化显存与精度权衡选型",
            setup_workspace=_setup_e13,
            attach_images_on_turn1=("img-quant-13",),
            attach_doc_excerpt_on_turn1="doc-quant-13",
            turns=(
                "请识别我上传的 7B 模型推理基准图（img-quant-13），列出 FP32、FP16、INT8、INT4 四种精度的显存占用、延迟和 MMLU 分数。",
                "结合论文节选（doc-quant-13）中的标准 QUANT-EDGE-12G（显存<=12GB 且 MMLU 相对 FP32 下降<=1.0%），逐项排除不符合条件的精度并给出最终推荐。",
            ),
            expected_tools_any=("review", "read_file", "search_document"),
            rubric=(
                RubricPoint("R1", "准确提取四种精度关键数值（FP16 14.6GB / INT8 8.2GB, 68.1% / INT4 4.9GB, 65.2%）", required_all_keywords=("14.6", "8.2", "68.1", "65.2")),
                RubricPoint("R2", "准确应用 QUANT-EDGE-12G 排除 FP32/FP16（显存超12GB）与 INT4（精度下降3.3%>1.0%）", required_all_keywords=("QUANT-EDGE-12G", "INT8")),
                RubricPoint("R3", "明确推荐 INT8（8.2GB<=12GB，下降仅0.4%<=1.0%）并提及 INT4 需 QAT/AWQ", required_any_keywords=("QAT", "AWQ")),
            ),
        )
    )

    # -------------------------------------------------------------------------
    # C 类（7 条：E14~E20）：复杂学习任务拆解、子代理协作与产物文件生成校验
    # -------------------------------------------------------------------------

    # E14: 操作系统速查手册拆解与产物生成
    def _check_e14(ws: Path) -> tuple[bool, str]:
        """校验 /output/os_cheatsheet.md 非空且覆盖三大模块。"""
        f = ws / "output" / "os_cheatsheet.md"
        if not f.is_file() or f.stat().st_size < 500:
            return False, "os_cheatsheet.md 缺失或内容过短"
        text = f.read_text(encoding="utf-8")
        missing = [k for k in ("死锁", "页表", "调度") if k not in text]
        return (not missing), f"缺少模块关键词: {missing}" if missing else "ok"

    cases.append(
        EvalCaseSpec(
            case_id="E14",
            category="complex_task_and_artifact",
            title="复杂任务拆解与子代理协作：生成操作系统期末速查手册",
            turns=(
                "我明天要考操作系统期末，请你作为总协调者先用 write_todos 拆解复习手册编撰计划，必要时委派子智能体并行整理，"
                "最终在 `/output/os_cheatsheet.md` 生成一份高质量速查手册。硬性要求：\n"
                "1) 必须包含三个独立章节：虚拟内存与页表计算、死锁四大必要条件与银行家算法、CPU 进程调度算法（含周转时间公式）；\n"
                "2) 每章至少包含 1 道带完整解答过程的计算例题；\n"
                "3) 完成后在回复中确认文件路径与涵盖章节。",
            ),
            expected_tools_any=("write_todos", "task", "write_file"),
            expected_output_files=("os_cheatsheet.md",),
            custom_file_check=_check_e14,
            rubric=(
                RubricPoint("R1", "产物文件 /output/os_cheatsheet.md 存在且非空（>=500字节）"),
                RubricPoint("R2", "手册完整覆盖页表、死锁四条件/银行家算法、进程调度公式及例题", required_all_keywords=("os_cheatsheet.md",)),
                RubricPoint("R3", "体现了任务拆解/工具协作过程且回复准确总结交付物"),
            ),
        )
    )

    # E15: 算法实现、实测运行与报告产物
    def _setup_e15(ws: Path) -> dict[str, AttachmentMention]:
        """写入排序实验需求文档。"""
        req_text = (
            "# 数据结构排序实验要求 (EXP-SORT-2000)\n"
            "1. 在 `/output/bench_sort.py` 中手工实现 `quicksort(arr)` 和 `mergesort(arr)`（不要直接调用内置 sorted 作为核心算法）。\n"
            "2. 使用固定随机种子 `seed=42` 生成长度为 `2000` 的随机整数列表，分别运行两种排序并校验结果与 Python 内置 `sorted()` 完全一致。\n"
            "3. 实际运行 `/output/bench_sort.py`，将两个算法的真实耗时（毫秒）及时间/空间复杂度对比写入 `/output/sort_report.md`。\n"
        )
        rel = "attachments/sort_lab_spec.md"
        (ws / rel).parent.mkdir(parents=True, exist_ok=True)
        (ws / rel).write_text(req_text, encoding="utf-8")
        return {
            "doc-sort-15": _make_mention(
                attachment_id="doc-sort-15", filename="sort_lab_spec.md", kind="text", mime="text/markdown",
                rel_path=rel, extracted_rel_path=rel, text_length=len(req_text), size=len(req_text.encode()),
            )
        }

    def _check_e15(ws: Path) -> tuple[bool, str]:
        """校验排序代码可执行且报告存在。"""
        py_f = ws / "output" / "bench_sort.py"
        md_f = ws / "output" / "sort_report.md"
        if not py_f.is_file() or py_f.stat().st_size < 100:
            return False, "bench_sort.py 缺失或过短"
        if not md_f.is_file() or md_f.stat().st_size < 150:
            return False, "sort_report.md 缺失或过短"
        code = py_f.read_text(encoding="utf-8")
        if "def quicksort" not in code or "def mergesort" not in code:
            return False, "bench_sort.py 缺少 quicksort 或 mergesort 定义"
        return True, "ok"

    cases.append(
        EvalCaseSpec(
            case_id="E15",
            category="complex_task_and_artifact",
            title="代码实现+执行验证+报告生成：快排与归并排序基准实验",
            setup_workspace=_setup_e15,
            attach_doc_excerpt_on_turn1="doc-sort-15",
            turns=(
                "请严格按附件 `/attachments/sort_lab_spec.md`（EXP-SORT-2000）的要求完成实验："
                "编写 `/output/bench_sort.py`，通过 Shell 实际运行验证排序正确性并测得耗时，"
                "然后生成 `/output/sort_report.md` 并在最终回复中汇总实测结果与复杂度对比。",
            ),
            expected_tools_any=("write_file", "execute", "task"),
            expected_output_files=("bench_sort.py", "sort_report.md"),
            custom_file_check=_check_e15,
            rubric=(
                RubricPoint("R1", "生成合法的 /output/bench_sort.py 包含 quicksort 与 mergesort 实现"),
                RubricPoint("R2", "通过 Shell 实测运行并生成非空 /output/sort_report.md 记录真实耗时"),
                RubricPoint("R3", "回复中包含两个算法的复杂度对比与实测校验结论", required_all_keywords=("quicksort", "mergesort")),
            ),
        )
    )

    # E16: 多视角并行子代理研究 + 分布式事务对比交付
    def _check_e16(ws: Path) -> tuple[bool, str]:
        """校验 /output/distributed_tx_guide.md 包含 2PC/Saga/TCC 对比表。"""
        f = ws / "output" / "distributed_tx_guide.md"
        if not f.is_file() or f.stat().st_size < 500:
            return False, "distributed_tx_guide.md 缺失或过短"
        text = f.read_text(encoding="utf-8")
        missing = [k for k in ("2PC", "Saga", "TCC", "|") if k not in text]
        return (not missing), f"缺少对比内容: {missing}" if missing else "ok"

    cases.append(
        EvalCaseSpec(
            case_id="E16",
            category="complex_task_and_artifact",
            title="多视角协作与对比产物：分布式事务 2PC vs Saga vs TCC 指南",
            turns=(
                "请帮我系统对比分布式事务三大主流模式：2PC（两阶段提交）、Saga 与 TCC（Try-Confirm-Cancel）。"
                "请先拆解任务并可并行委派子代理分别整理各模式原理与异常恢复机制，最终生成 `/output/distributed_tx_guide.md`。"
                "要求：\n"
                "1) 必须包含至少 5 个维度的 Markdown 对比表（一致性模型、锁粒度、补偿机制、性能开销、适用场景）；\n"
                "2) 必须专门剖析 TCC 的空回滚、幂等性与悬挂三大工程异常及解法；\n"
                "3) 给出一个高校选课/扣费系统的选型建议。",
            ),
            expected_tools_any=("write_todos", "task", "write_file"),
            expected_output_files=("distributed_tx_guide.md",),
            custom_file_check=_check_e16,
            rubric=(
                RubricPoint("R1", "生成非空 /output/distributed_tx_guide.md 且包含 2PC/Saga/TCC 多维对比表"),
                RubricPoint("R2", "准确剖析 TCC 的空回滚、幂等性与悬挂三大异常及解法", required_all_keywords=("空回滚", "悬挂")),
                RubricPoint("R3", "结合高校选课/扣费场景给出清晰选型结论", required_all_keywords=("distributed_tx_guide.md",)),
            ),
        )
    )

    # E17: Bug 定位修复与自动化测试验收
    def _setup_e17(ws: Path) -> dict[str, AttachmentMention]:
        """写入含 2 个典型 Bug 的 Dijkstra 实现文件。"""
        buggy_code = (
            '"""存在两处典型 Bug 的 Dijkstra 最短路径实现。"""\n'
            "import heapq\n\n"
            "def dijkstra(graph: dict[str, list[tuple[str, int]]], start: str) -> dict[str, int]:\n"
            "    dist = {node: float('inf') for node in graph}\n"
            "    dist[start] = 0\n"
            "    pq = [(0, start)]\n"
            "    while pq:\n"
            "        d, u = heapq.heappop(pq)\n"
            "        # Bug 1: 缺少过期堆条目跳过判断 (if d > dist[u]: continue)\n"
            "        for v, w in graph.get(u, []):\n"
            "            # Bug 2: 松弛条件写反且错误累加了 w * 2\n"
            "            if d + w * 2 < dist.get(v, float('inf')):\n"
            "                dist[v] = d + w * 2\n"
            "                heapq.heappush(pq, (dist[v], v))\n"
            "    return dist\n"
        )
        rel = "attachments/dijkstra_buggy.py"
        (ws / rel).parent.mkdir(parents=True, exist_ok=True)
        (ws / rel).write_text(buggy_code, encoding="utf-8")
        return {
            "doc-code-17": _make_mention(
                attachment_id="doc-code-17", filename="dijkstra_buggy.py", kind="text", mime="text/x-python",
                rel_path=rel, extracted_rel_path=rel, text_length=len(buggy_code), size=len(buggy_code.encode()),
            )
        }

    def _check_e17(ws: Path) -> tuple[bool, str]:
        """导入并实测 /output/dijkstra_fixed.py 的最短路径计算正确性。"""
        f = ws / "output" / "dijkstra_fixed.py"
        if not f.is_file():
            return False, "dijkstra_fixed.py 不存在"
        ns: dict[str, Any] = {}
        try:
            exec(compile(f.read_text(encoding="utf-8"), str(f), "exec"), ns)  # noqa: S102
            fn = ns.get("dijkstra")
            if not callable(fn):
                return False, "缺少可调用函数 dijkstra"
            g = {
                "A": [("B", 4), ("C", 1)],
                "B": [("D", 1)],
                "C": [("B", 2), ("D", 5)],
                "D": [],
            }
            res = fn(g, "A")
            expected = {"A": 0, "B": 3, "C": 1, "D": 4}
            if res != expected:
                return False, f"计算结果错误: got={res}, expected={expected}"
            return True, "ok"
        except Exception as exc:
            return False, f"执行失败: {exc}"

    cases.append(
        EvalCaseSpec(
            case_id="E17",
            category="complex_task_and_artifact",
            title="算法代码排错与实测验收：修复 Dijkstra 最短路径 Bug",
            setup_workspace=_setup_e17,
            attach_doc_excerpt_on_turn1="doc-code-17",
            turns=(
                "请读取 `/attachments/dijkstra_buggy.py`，定位其中全部 Bug，将修复后的完整代码写入 `/output/dijkstra_fixed.py`，"
                "并在 Shell 中用测试图 `A->B(4), A->C(1), C->B(2), B->D(1), C->D(5)` 运行验证 `dijkstra(g, 'A') == {'A': 0, 'B': 3, 'C': 1, 'D': 4}`，"
                "最后在回复中说明你定位到的每个 Bug 及验证结果。",
            ),
            expected_tools_any=("read_file", "write_file", "execute"),
            expected_output_files=("dijkstra_fixed.py",),
            custom_file_check=_check_e17,
            rubric=(
                RubricPoint("R1", "准确指出原代码的两处缺陷（缺少过期堆项剪枝 + 权重错误乘以 2）", required_any_keywords=("w * 2", "乘以 2", "过期", "dist[u]")),
                RubricPoint("R2", "生成 /output/dijkstra_fixed.py 且通过真实导入调用断言 {'A':0,'B':3,'C':1,'D':4}"),
                RubricPoint("R3", "回复清晰总结修复方案并确认测试通过", required_all_keywords=("dijkstra_fixed.py",)),
            ),
        )
    )

    # E18: 多产物学习规划（Markdown + 合法 JSON 题库）
    def _check_e18(ws: Path) -> tuple[bool, str]:
        """校验 study_plan.md 非空且 quiz_bank.json 为含 >=5 题的合法 JSON。"""
        plan_f = ws / "output" / "study_plan.md"
        quiz_f = ws / "output" / "quiz_bank.json"
        if not plan_f.is_file() or plan_f.stat().st_size < 300:
            return False, "study_plan.md 缺失或过短"
        if not quiz_f.is_file():
            return False, "quiz_bank.json 不存在"
        try:
            data = json.loads(quiz_f.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            return False, f"quiz_bank.json 非合法 JSON: {exc}"
        items = data if isinstance(data, list) else data.get("questions") or data.get("items") or []
        if not isinstance(items, list) or len(items) < 5:
            return False, f"题目数量不足 5 道（实际 {len(items) if isinstance(items, list) else 0}）"
        return True, "ok"

    cases.append(
        EvalCaseSpec(
            case_id="E18",
            category="complex_task_and_artifact",
            title="多产物学习规划：4 周深度学习路径与结构化 JSON 题库",
            turns=(
                "我是一名大三计算机专业学生，每天有 2 小时，希望用 4 周系统掌握 PyTorch 深度学习实战（从反向传播、CNN、Transformer 到微调部署）。"
                "请你拆解规划并同时交付两个顶层产物文件：\n"
                "1) `/output/study_plan.md`：包含第 1~4 周详细学习目标、每日节奏与实战项目里程碑；\n"
                "2) `/output/quiz_bank.json`：严格合法的 JSON 格式，包含至少 5 道带题干、选项、正确答案与解析的测验题（可用顶层数组或 `{\"questions\": [...]}`）。\n"
                "请确保校验 JSON 语法无误后再回复总结。",
            ),
            expected_tools_any=("write_todos", "write_file", "task"),
            expected_output_files=("study_plan.md", "quiz_bank.json"),
            custom_file_check=_check_e18,
            rubric=(
                RubricPoint("R1", "生成非空 /output/study_plan.md 且覆盖 4 周深度学习阶段规划"),
                RubricPoint("R2", "生成语法严格合法的 /output/quiz_bank.json 且至少包含 5 道带答案和解析的题目"),
                RubricPoint("R3", "最终回复确认两份产物路径与核心内容", required_all_keywords=("study_plan.md", "quiz_bank.json")),
            ),
        )
    )

    # E19: CSV 实验数据分析脚本 + 报告交付
    def _setup_e19(ws: Path) -> dict[str, AttachmentMention]:
        """写入真实实验观测 CSV 文件。"""
        csv_data = (
            "batch_size,latency_ms,throughput_rps\n"
            "8,12.0,666.7\n"
            "16,15.0,1066.7\n"
            "32,21.0,1523.8\n"
            "64,34.0,1882.4\n"
            "128,62.0,2064.5\n"
            "256,120.0,2133.3\n"
        )
        rel = "attachments/lab_metrics.csv"
        (ws / rel).parent.mkdir(parents=True, exist_ok=True)
        (ws / rel).write_text(csv_data, encoding="utf-8")
        return {
            "doc-csv-19": _make_mention(
                attachment_id="doc-csv-19", filename="lab_metrics.csv", kind="text", mime="text/csv",
                rel_path=rel, extracted_rel_path=rel, text_length=len(csv_data), size=len(csv_data.encode()),
            )
        }

    def _check_e19(ws: Path) -> tuple[bool, str]:
        """校验分析脚本与报告存在且包含精确统计量（latency 均值 44.0ms）。"""
        py_f = ws / "output" / "analyze_lab.py"
        md_f = ws / "output" / "lab_analysis.md"
        if not py_f.is_file() or py_f.stat().st_size < 80:
            return False, "analyze_lab.py 缺失或过短"
        if not md_f.is_file() or md_f.stat().st_size < 150:
            return False, "lab_analysis.md 缺失或过短"
        report = md_f.read_text(encoding="utf-8")
        if "44" not in report or "2133" not in report:
            return False, "lab_analysis.md 未包含实测延迟均值 44.0 或最大吞吐 2133.3"
        return True, "ok"

    cases.append(
        EvalCaseSpec(
            case_id="E19",
            category="complex_task_and_artifact",
            title="实验数据处理与脚本交付：CSV 延迟/吞吐统计与最优拐点分析",
            setup_workspace=_setup_e19,
            attach_doc_excerpt_on_turn1="doc-csv-19",
            turns=(
                "请读取 `/attachments/lab_metrics.csv`，编写 Python 分析脚本 `/output/analyze_lab.py` 并实际运行，"
                "计算 `latency_ms` 和 `throughput_rps` 的均值、最大值以及二者皮尔逊相关系数，"
                "将完整分析与“在延迟<=35ms 约束下的最优 batch_size 推荐”写入 `/output/lab_analysis.md`，并在回复中给出核心数值。",
            ),
            expected_tools_any=("read_file", "write_file", "execute"),
            expected_output_files=("analyze_lab.py", "lab_analysis.md"),
            custom_file_check=_check_e19,
            rubric=(
                RubricPoint("R1", "准确计算并输出 latency_ms 均值 44.0ms 与最大吞吐 2133.3", required_all_keywords=("44", "2133")),
                RubricPoint("R2", "在延迟<=35ms 约束下正确推荐 batch_size=64（34.0ms, 1882.4 rps）", required_all_keywords=("64", "1882")),
                RubricPoint("R3", "产物文件 /output/analyze_lab.py 与 /output/lab_analysis.md 均存在且内容准确"),
            ),
        )
    )

    # E20: 跨附件（长文档 + 实验图）+ 复杂交付包
    def _setup_e20(ws: Path) -> dict[str, AttachmentMention]:
        """同时准备长讲义与实验曲线图用于跨模态综合复习包交付。"""
        img_rel = "attachments/cache_hit_curve.png"
        raw = _render_card_png(
            ws / img_rel,
            title="Cache Replacement Policy Hit Rate (Workload: Zipf-0.9)",
            rows=[
                "FIFO:    Hit Rate = 61.2% | Avg Latency = 9.8 ms",
                "LRU:     Hit Rate = 78.5% | Avg Latency = 5.6 ms",
                "W-TinyLFU: Hit Rate = 89.4% | Avg Latency = 3.1 ms",
            ],
            bars=[("FIFO (%)", 61.2, 100), ("LRU (%)", 78.5, 100), ("W-TinyLFU (%)", 89.4, 100)],
            accent=(42, 86, 168),
        )
        doc_text = _pad_academic_doc(
            "缓存替换策略专题讲义（FIFO / LRU / W-TinyLFU）",
            [
                (
                    "第一章 W-TinyLFU 频率草图与准入机制",
                    "Caffeine 缓存采用的 W-TinyLFU 结合 1% Window Cache（LRU）与 99% Main Cache（SLRU），"
                    "利用 4-bit Count-Min Sketch（CMS）以极低空间开销估计访问频率，并定期将计数器减半实现时间衰减（Doorkeeper + Freshness）。"
                    "课程综合考点编号 CACHE-PACK-20。",
                )
            ],
            target_chars=14000,
        )
        ext_rel = "attachments/doc-cache-20.extracted.md"
        doc_rel = "attachments/cache_policy_notes.pdf"
        (ws / ext_rel).write_text(doc_text, encoding="utf-8")
        (ws / doc_rel).write_text(doc_text[:200], encoding="utf-8")
        return {
            "img-cache-20": _make_mention(
                attachment_id="img-cache-20", filename="cache_hit_curve.png", kind="image", mime="image/png",
                rel_path=img_rel, size=len(raw), send_index=1, kind_index=1,
            ),
            "doc-cache-20": _make_mention(
                attachment_id="doc-cache-20", filename="cache_policy_notes.pdf", kind="pdf", mime="application/pdf",
                rel_path=doc_rel, extracted_rel_path=ext_rel, text_length=len(doc_text), size=len(doc_text.encode()),
                send_index=2, kind_index=1,
            ),
        }

    def _check_e20(ws: Path) -> tuple[bool, str]:
        """校验综合复习包 /output/final_review_pack.md 同时融合文档与图表实测数据。"""
        f = ws / "output" / "final_review_pack.md"
        if not f.is_file() or f.stat().st_size < 500:
            return False, "final_review_pack.md 缺失或过短"
        text = f.read_text(encoding="utf-8")
        missing = [k for k in ("W-TinyLFU", "89.4", "Count-Min", "CACHE-PACK-20") if k not in text]
        return (not missing), f"复习包缺少关键引用: {missing}" if missing else "ok"

    cases.append(
        EvalCaseSpec(
            case_id="E20",
            category="complex_task_and_artifact",
            title="跨模态综合交付包：融合长讲义与命中率图表生成终极复习手册",
            setup_workspace=_setup_e20,
            attach_images_on_turn1=("img-cache-20",),
            attach_doc_excerpt_on_turn1="doc-cache-20",
            turns=(
                "请先读取我上传的缓存命中率基准图（img-cache-20）并检索讲义（doc-cache-20）中关于 W-TinyLFU 的核心机制与考点编号。",
                "现在请你统筹生成最终复习包 `/output/final_review_pack.md`，要求必须同时整合：\n"
                "1) 图表中 FIFO/LRU/W-TinyLFU 的命中率与延迟实测表；\n"
                "2) 讲义中的 4-bit Count-Min Sketch、Window/Main Cache 比例及考点编号 CACHE-PACK-20；\n"
                "3) 3 道带完整解析的期末综合题。生成后在回复中验收总结。",
            ),
            expected_tools_any=("review", "search_document", "write_file"),
            expected_output_files=("final_review_pack.md",),
            custom_file_check=_check_e20,
            rubric=(
                RubricPoint("R1", "准确融合图表实测数据（FIFO 61.2%、LRU 78.5%、W-TinyLFU 89.4% / 3.1ms）", required_all_keywords=("61.2", "78.5", "89.4")),
                RubricPoint("R2", "准确引用讲义核心机制（Count-Min Sketch 与考点编号 CACHE-PACK-20）", required_all_keywords=("CACHE-PACK-20", "W-TinyLFU")),
                RubricPoint("R3", "成功生成 /output/final_review_pack.md 且通过完整性与关键引用校验"),
            ),
        )
    )

    assert len(cases) == 20, f"期望 20 条评测用例，实际 {len(cases)}"
    return cases


# =============================================================================
# 附件查询回调、确定性校验与 LLM-as-a-Judge 评测器
# =============================================================================


def _build_attachment_callbacks(
    mentions: dict[str, AttachmentMention],
) -> tuple[Any, Any]:
    """为单条用例构造只读 find_attachments 与 resolve_attachment 回调。"""
    path_lookup: dict[str, str] = {}
    for aid, m in mentions.items():
        path_lookup[aid] = aid
        for raw_p in (m.path, m.extracted_path):
            if raw_p:
                path_lookup[raw_p] = aid
                path_lookup[raw_p.lstrip("/")] = aid

    async def _find_attachments(
        *,
        query: str = "",
        kind: str = "all",
        attachment_id: str = "",
        position: int | None = None,
        message_position: int | None = None,
        include_analyses: bool = False,
        limit: int = 10,
        analyses_limit: int = 5,
    ) -> AttachmentQueryResult:
        """按附件 ID、类别或关键词返回本用例会话附件列表。"""
        items = list(mentions.values())
        if attachment_id:
            items = [m for m in items if m.attachment_id == attachment_id]
        if kind == "image":
            items = [m for m in items if m.kind == "image"]
        elif kind == "document":
            items = [m for m in items if m.kind != "image"]
        elif kind != "all":
            items = [m for m in items if m.kind == kind]
        if query:
            q = query.lower()
            items = [m for m in items if q in m.filename.lower() or q in m.message_excerpt.lower()]
        if position is not None and items:
            idx = position - 1 if position > 0 else len(items) + position
            items = [items[idx]] if 0 <= idx < len(items) else []
        sliced = tuple(items[:limit])
        return AttachmentQueryResult(
            total_sends=len(mentions),
            total_files=len(mentions),
            matched_count=len(items),
            items=sliced,
        )

    async def _resolve_attachment(ref: str) -> str | None:
        """将路径或 ID 解析为本用例合法附件 ID。"""
        return path_lookup.get(ref) or path_lookup.get(ref.lstrip("/"))

    return _find_attachments, _resolve_attachment


def _build_turn1_message(
    case: EvalCaseSpec,
    ws_dir: Path,
    mentions: dict[str, AttachmentMention],
) -> HumanMessage:
    """构造第 1 轮用户消息（包含首轮图片引用与局部文档片段，与生产格式一致）。"""
    if not case.attach_images_on_turn1 and not case.attach_doc_excerpt_on_turn1:
        return HumanMessage(content=case.turns[0])

    blocks: list[dict[str, Any]] = [{"type": "text", "text": case.turns[0]}]
    for idx, img_id in enumerate(case.attach_images_on_turn1, start=1):
        m = mentions[img_id]
        img_file = ws_dir / m.path.lstrip("/")
        sha = hashlib.sha256(img_file.read_bytes()).hexdigest()
        blocks.append(
            image_block(
                {
                    "attachment_id": m.attachment_id,
                    "filename": m.filename,
                    "stored": m.path.lstrip("/"),
                    "kind": "image",
                    "mime": m.mime,
                    "sha256": sha,
                    "image_index": idx,
                    "block_index": idx,
                }
            )
        )

    if case.attach_doc_excerpt_on_turn1:
        doc_m = mentions[case.attach_doc_excerpt_on_turn1]
        ext_file = ws_dir / doc_m.extracted_path.lstrip("/")
        full_text = ext_file.read_text(encoding="utf-8")
        # 若为超长文档仅展示前 900 字目录/导语片段，驱动模型在后续轮次真实调用 search_document / read_file
        if len(full_text) > 3000:
            preview = full_text[:900] + "\n...（长文档仅展示导语片段，请调用 search_document 或读取全文检索具体章节）"
            state_flag = CONTENT_EXCERPT
        else:
            preview = full_text
            state_flag = "full"
        blocks.append(
            {
                "type": "text",
                "text": f"[文档附件：{doc_m.filename} | attachment_id={doc_m.attachment_id} | 全文路径：{doc_m.extracted_path}]\n{preview}",
                "extras": {
                    "attachment_id": doc_m.attachment_id,
                    "filename": doc_m.filename,
                    "stored": doc_m.path.lstrip("/"),
                    "extracted_path": doc_m.extracted_path.lstrip("/"),
                    "kind": doc_m.kind,
                    "content_state": state_flag,
                },
            }
        )
    return HumanMessage(content=blocks)


def _run_deterministic_checks(
    case: EvalCaseSpec,
    ws_dir: Path,
    turns: list[TurnRecord],
) -> tuple[bool, list[dict[str, Any]], list[str]]:
    """执行客观确定性校验：状态完整性、关键词命中、工具调用、产物文件与无标签泄漏。"""
    checks: list[dict[str, Any]] = []
    failures: list[str] = []

    all_completed = all(t.status == "completed" for t in turns)
    checks.append({"check": "all_turns_completed", "passed": all_completed})
    if not all_completed:
        errs = [f"T{t.turn_index}:{t.status}({t.error})" for t in turns if t.status != "completed"]
        failures.append("运行未完成: " + "; ".join(errs))

    combined_reply = "\n\n".join(t.reply_text for t in turns)
    no_tag_leak = "<attachment_analyses>" not in combined_reply
    checks.append({"check": "no_internal_tag_leak", "passed": no_tag_leak})
    if not no_tag_leak:
        failures.append("回复正文泄漏内部 <attachment_analyses> 标注")

    all_tools = [tool for t in turns for tool in t.tool_calls]
    if case.expected_tools_any:
        hit_tool = any(tool in all_tools for tool in case.expected_tools_any)
        checks.append(
            {
                "check": "expected_tool_used",
                "expected_any": list(case.expected_tools_any),
                "observed": all_tools,
                "passed": hit_tool,
            }
        )
        if not hit_tool:
            failures.append(f"未调用预期工具 {case.expected_tools_any}（实际: {all_tools}）")

    # 校验产物文件存在且非空，并把产物文本并入关键词核验语料
    artifact_texts: list[str] = []
    for filename in case.expected_output_files:
        fpath = ws_dir / "output" / filename
        ok = fpath.is_file() and fpath.stat().st_size > 0
        checks.append(
            {
                "check": f"artifact_exists:{filename}",
                "passed": ok,
                "size_bytes": fpath.stat().st_size if fpath.is_file() else 0,
            }
        )
        if ok:
            artifact_texts.append(fpath.read_text(encoding="utf-8", errors="replace"))
        else:
            failures.append(f"缺失或空产物文件 /output/{filename}")

    if case.custom_file_check is not None:
        custom_ok, custom_msg = case.custom_file_check(ws_dir)
        checks.append({"check": "custom_artifact_validation", "passed": custom_ok, "detail": custom_msg})
        if not custom_ok:
            failures.append(f"产物深度校验失败: {custom_msg}")

    corpus = (combined_reply + "\n\n" + "\n\n".join(artifact_texts)).lower()
    for point in case.rubric:
        if point.required_all_keywords:
            missing = [kw for kw in point.required_all_keywords if kw.lower() not in corpus]
            ok = len(missing) == 0
            checks.append(
                {
                    "check": f"rubric_keywords_all:{point.point_id}",
                    "passed": ok,
                    "missing": missing,
                }
            )
            if not ok:
                failures.append(f"{point.point_id} 缺少必选关键词: {missing}")
        if point.required_any_keywords:
            ok = any(kw.lower() in corpus for kw in point.required_any_keywords)
            checks.append(
                {
                    "check": f"rubric_keywords_any:{point.point_id}",
                    "passed": ok,
                    "candidates": list(point.required_any_keywords),
                }
            )
            if not ok:
                failures.append(f"{point.point_id} 未命中任一候选关键词: {point.required_any_keywords}")

    return (len(failures) == 0), checks, failures


async def _judge_case_with_llm(
    judge_model: Any,
    case: EvalCaseSpec,
    ws_dir: Path,
    turns: list[TurnRecord],
    deterministic_checks: list[dict[str, Any]],
) -> dict[str, Any]:
    """使用真实 LLM-as-a-Judge 按得分点逐项打分并返回结构化评审结果。"""
    rubric_lines = "\n".join(f"- {p.point_id}: {p.description}" for p in case.rubric)
    transcript_parts = []
    for idx, t in enumerate(turns, start=1):
        prompt_text = case.turns[idx - 1]
        transcript_parts.append(
            f"### 第 {idx} 轮用户提问\n{prompt_text}\n\n"
            f"### 第 {idx} 轮工具调用\n{t.tool_calls}\n\n"
            f"### 第 {idx} 轮助手回复\n{t.reply_text[:4000]}"
        )
    artifacts_preview = []
    for filename in case.expected_output_files:
        fpath = ws_dir / "output" / filename
        if fpath.is_file():
            content = fpath.read_text(encoding="utf-8", errors="replace")
            artifacts_preview.append(f"#### /output/{filename} ({fpath.stat().st_size} bytes)\n{content[:3000]}")
        else:
            artifacts_preview.append(f"#### /output/{filename}\n[文件不存在]")

    judge_prompt = (
        "你是一位严格的高校计算机教育评测专家（LLM-as-a-Judge）。\n"
        "请根据下方【得分点标准】、【对话记录】、【产物文件摘要】与【自动化确定性核验结果】，"
        "客观判断每个得分点是否达标。\n"
        "要求：\n"
        "1. 仅输出合法 JSON 对象，不要输出任何额外解释或 Markdown 代码块之外的文本。\n"
        "2. JSON 结构严格如下：\n"
        '{"points":[{"point_id":"R1","pass":true,"score":1.0,"reason":"简明依据"}],'
        '"overall_pass":true,"overall_score":1.0,"summary":"一句话总评"}\n'
        "3. 只有当全部核心得分点均满足（且无明显事实错误、幻觉或漏交付）时，overall_pass 才为 true。\n\n"
        f"【用例】{case.case_id} - {case.title}\n"
        f"【得分点标准】\n{rubric_lines}\n\n"
        f"【自动化确定性核验结果】\n{json.dumps(deterministic_checks, ensure_ascii=False)}\n\n"
        f"【对话记录】\n" + "\n\n".join(transcript_parts) + "\n\n"
        f"【产物文件摘要】\n" + ("\n\n".join(artifacts_preview) if artifacts_preview else "无文件产物要求")
    )

    resp = await judge_model.ainvoke([HumanMessage(content=judge_prompt)])
    raw = extract_message_text(resp.content).strip()
    # 剥离可能存在的 ```json ... ``` 包裹
    match = re.search(r"\{[\s\S]*\}", raw)
    if not match:
        return {
            "overall_pass": False,
            "overall_score": 0.0,
            "points": [],
            "summary": f"Judge 输出非合法 JSON: {raw[:200]}",
        }
    try:
        parsed = json.loads(match.group(0))
        if not isinstance(parsed, dict):
            raise ValueError("Judge JSON 顶层不是对象")
        return parsed
    except Exception as exc:
        return {
            "overall_pass": False,
            "overall_score": 0.0,
            "points": [],
            "summary": f"Judge JSON 解析失败: {exc}",
        }


# =============================================================================
# 单用例执行引擎与全局评测编排
# =============================================================================


async def _run_single_case(
    case: EvalCaseSpec,
    *,
    eval_cfg: AppSettings,
    judge_model: Any,
    semaphore: asyncio.Semaphore,
) -> CaseEvalResult:
    """在独立隔离工作区中运行单条端到端用例，统计真实压缩、用量与双轨得分。"""
    async with semaphore:
        t_case_start = time.perf_counter()
        tmp_root = Path(tempfile.mkdtemp(prefix=f"mentorly-eval-{case.case_id}-"))
        try:
            ws_dir = tmp_root / "workspace"
            mem_dir = tmp_root / "memory"
            (ws_dir / "attachments").mkdir(parents=True, exist_ok=True)
            (ws_dir / "output").mkdir(parents=True, exist_ok=True)
            (ws_dir / ".temp").mkdir(parents=True, exist_ok=True)
            mem_dir.mkdir(parents=True, exist_ok=True)

            # 写入前期背景参考文件，使 seeded history 与工作区保持真实一致
            (ws_dir / ".temp" / "prereq_syllabus.md").write_text(f"# {case.title} 前置大纲\n", encoding="utf-8")
            (ws_dir / ".temp" / "reading_notes.md").write_text(f"# {case.title} 延伸阅读\n", encoding="utf-8")

            mentions: dict[str, AttachmentMention] = (
                case.setup_workspace(ws_dir) if case.setup_workspace is not None else {}
            )
            find_cb, resolve_cb = _build_attachment_callbacks(mentions) if mentions else (None, None)

            principal = ChatPrincipal(
                user_id="eval-student",
                conversation_id=f"eval-{case.case_id.lower()}",
                workspace_dir=ws_dir,
                memory_dir=mem_dir,
            )
            agent = TutorAgent(cfg=eval_cfg)

            history: list[BaseMessage] = _build_seeded_history(case.title)
            turn_records: list[TurnRecord] = []

            for turn_idx, turn_text in enumerate(case.turns, start=1):
                user_msg = (
                    _build_turn1_message(case, ws_dir, mentions)
                    if turn_idx == 1
                    else HumanMessage(content=turn_text)
                )
                turn_input = [*history, user_msg]
                t_turn = time.perf_counter()
                outcome: RunOutcome | None = None
                async for item in agent.stream_run(
                    turn_input,
                    principal=principal,
                    enable_thinking=False,
                    find_attachments=find_cb,
                    resolve_attachment=resolve_cb,
                    checkpoint_interval=None,
                ):
                    if isinstance(item, RunOutcome):
                        outcome = item

                elapsed_turn = time.perf_counter() - t_turn
                if outcome is None:
                    turn_records.append(
                        TurnRecord(
                            turn_index=turn_idx,
                            status="failed",
                            error="未收到 RunOutcome 终态",
                            reply_text="",
                            request_tokens=0,
                            input_tokens=0,
                            output_tokens=0,
                            total_tokens=0,
                            cached_tokens=0,
                            model_calls=0,
                            summary_calls=0,
                            tool_history_cleared=0,
                            tool_calls=[],
                            analyses_count=0,
                            elapsed_sec=round(elapsed_turn, 2),
                        )
                    )
                    break

                reply_text = (
                    extract_message_text(outcome.final_message.content).strip()
                    if outcome.final_message is not None
                    else outcome.partial_text
                )
                summary_calls = int(outcome.model_usage.get("tutor_summary", {}).get("calls", 0))
                cleared_cnt = 0
                if outcome.snapshot is not None:
                    cleared_cnt = sum(
                        1
                        for m in outcome.snapshot.messages
                        if isinstance(m, ToolMessage)
                        and m.response_metadata.get("context_editing", {}).get("cleared")
                    )

                turn_records.append(
                    TurnRecord(
                        turn_index=turn_idx,
                        status=outcome.status,
                        error=outcome.error,
                        reply_text=reply_text,
                        request_tokens=outcome.request_tokens,
                        input_tokens=outcome.input_tokens or 0,
                        output_tokens=outcome.output_tokens or 0,
                        total_tokens=outcome.total_tokens or 0,
                        cached_tokens=outcome.cached_tokens,
                        model_calls=outcome.model_calls,
                        summary_calls=summary_calls,
                        tool_history_cleared=cleared_cnt,
                        tool_calls=list(outcome.tool_calls),
                        analyses_count=len(outcome.analyses),
                        elapsed_sec=round(elapsed_turn, 2),
                    )
                )

                # 将本轮归一化后的有效快照作为下一轮历史，真实测试跨轮压缩上下文保持能力
                if outcome.snapshot is not None and outcome.status == "completed":
                    history = outcome.snapshot.messages
                else:
                    break

            det_pass, det_checks, failures = _run_deterministic_checks(case, ws_dir, turn_records)
            judge_res = await _judge_case_with_llm(judge_model, case, ws_dir, turn_records, det_checks)
            judge_pass = bool(judge_res.get("overall_pass", False))
            if not judge_pass:
                failures.append(f"LLM-as-a-Judge 未通过: {judge_res.get('summary', '')}")

            passed = det_pass and judge_pass
            result = CaseEvalResult(
                case_id=case.case_id,
                category=case.category,
                title=case.title,
                passed=passed,
                deterministic_pass=det_pass,
                judge_pass=judge_pass,
                failure_reasons=failures,
                deterministic_checks=det_checks,
                judge_result=judge_res,
                turns=turn_records,
                tool_history_triggered=any(t.tool_history_cleared > 0 for t in turn_records),
                summary_triggered=any(t.summary_calls > 0 for t in turn_records),
                total_model_calls=sum(t.model_calls for t in turn_records),
                total_input_tokens=sum(t.input_tokens for t in turn_records),
                total_output_tokens=sum(t.output_tokens for t in turn_records),
                total_tokens=sum(t.total_tokens for t in turn_records),
                total_cached_tokens=sum(t.cached_tokens for t in turn_records),
                elapsed_sec=round(time.perf_counter() - t_case_start, 2),
            )
            status_tag = "PASS" if passed else "FAIL"
            print(
                f"[{case.case_id}] {status_tag} | calls={result.total_model_calls} "
                f"summary={int(result.summary_triggered)} clear={int(result.tool_history_triggered)} "
                f"tokens={result.total_tokens} cached={result.total_cached_tokens} "
                f"time={result.elapsed_sec}s | {case.title}",
                flush=True,
            )
            return result
        finally:
            shutil.rmtree(tmp_root, ignore_errors=True)


async def run_evaluation(*, concurrency: int = 3, selected_ids: set[str] | None = None) -> dict[str, Any]:
    """在真实触发上下文裁剪与摘要的预算下执行全部 20 条端到端评测并保存报告。"""
    # 预算校准：Tutor 固定系统提示+工具约 12,400 Token；input_budget = 24,404
    # -> tool_clear_trigger ≈ 14,154，summary_trigger ≈ 19,035，确保 seeded 历史+本轮真实触发两级压缩。
    eval_cfg = replace(
        settings,
        agent=replace(
            settings.agent,
            llm=replace(settings.agent.llm, max_output_tokens=4096),
            context=replace(
                settings.agent.context,
                context_window=30000,
                safety_ratio=0.05,
                tool_results_keep=2,
                tool_clear_ratio=0.58,
                tool_clear_min_ratio=0.12,
                summary_trigger_ratio=0.78,
                summary_target_ratio=0.40,
            ),
            execution=replace(
                settings.agent.execution,
                max_model_calls=25,
                subagent_max_model_calls=12,
            ),
        ),
    )

    base_model = build_chat_model(settings)
    if base_model is None:
        raise RuntimeError("当前 config.yaml 未配置有效的主对话模型，无法执行端到端评测")
    judge_model = configure_model_thinking(
        base_model.model_copy(update={"temperature": 0.0, "max_tokens": 2048}),
        settings,
        enable_thinking=False,
    )

    all_cases = _build_eval_cases()
    cases = [c for c in all_cases if selected_ids is None or c.case_id in selected_ids]

    t_start = time.perf_counter()
    sem = asyncio.Semaphore(max(1, concurrency))
    results: list[CaseEvalResult] = await asyncio.gather(
        *(
            _run_single_case(c, eval_cfg=eval_cfg, judge_model=judge_model, semaphore=sem)
            for c in cases
        )
    )
    results.sort(key=lambda r: r.case_id)
    total_elapsed = round(time.perf_counter() - t_start, 2)

    total_cases = len(results)
    passed_cases = sum(1 for r in results if r.passed)
    det_passed_cases = sum(1 for r in results if r.deterministic_pass)
    judge_passed_cases = sum(1 for r in results if r.judge_pass)
    completion_rate = round((passed_cases / total_cases * 100.0) if total_cases else 0.0, 2)

    total_turns = sum(len(r.turns) for r in results)
    total_model_calls = sum(r.total_model_calls for r in results)
    avg_model_calls_per_turn = round((total_model_calls / total_turns) if total_turns else 0.0, 2)
    total_input_tokens = sum(r.total_input_tokens for r in results)
    total_output_tokens = sum(r.total_output_tokens for r in results)
    total_tokens = sum(r.total_tokens for r in results)
    total_cached_tokens = sum(r.total_cached_tokens for r in results)
    prompt_cache_hit_rate = round(
        (total_cached_tokens / total_input_tokens * 100.0) if total_input_tokens else 0.0, 2
    )

    by_category: dict[str, dict[str, Any]] = {}
    for r in results:
        bucket = by_category.setdefault(r.category, {"total": 0, "passed": 0})
        bucket["total"] += 1
        if r.passed:
            bucket["passed"] += 1
    for bucket in by_category.values():
        bucket["pass_rate_pct"] = round(bucket["passed"] / bucket["total"] * 100.0, 2)

    failed_cases = [
        {
            "case_id": r.case_id,
            "category": r.category,
            "title": r.title,
            "deterministic_pass": r.deterministic_pass,
            "judge_pass": r.judge_pass,
            "reasons": r.failure_reasons,
        }
        for r in results
        if not r.passed
    ]

    report: dict[str, Any] = {
        "meta": {
            "model": eval_cfg.agent.llm.model,
            "provider": eval_cfg.agent.llm.provider,
            "vision_model": eval_cfg.agent.vision.model,
            "budget_config": {
                "context_window": eval_cfg.agent.context.context_window,
                "max_output_tokens": eval_cfg.agent.llm.max_output_tokens,
                "input_budget": eval_cfg.agent.input_budget,
                "tool_clear_ratio": eval_cfg.agent.context.tool_clear_ratio,
                "summary_trigger_ratio": eval_cfg.agent.context.summary_trigger_ratio,
                "summary_target_ratio": eval_cfg.agent.context.summary_target_ratio,
            },
            "concurrency": concurrency,
            "total_elapsed_sec": total_elapsed,
        },
        "summary": {
            "total_cases": total_cases,
            "passed_cases": passed_cases,
            "failed_cases_count": len(failed_cases),
            "deterministic_passed_cases": det_passed_cases,
            "judge_passed_cases": judge_passed_cases,
            "task_completion_rate_pct": completion_rate,
            "by_category": by_category,
            "total_turns": total_turns,
            "total_model_calls": total_model_calls,
            "avg_model_calls_per_turn": avg_model_calls_per_turn,
            "total_input_tokens": total_input_tokens,
            "total_output_tokens": total_output_tokens,
            "total_tokens": total_tokens,
            "total_cached_tokens": total_cached_tokens,
            "prompt_cache_hit_rate_pct": prompt_cache_hit_rate,
            "cases_with_tool_history_cleared": sum(1 for r in results if r.tool_history_triggered),
            "cases_with_summary_triggered": sum(1 for r in results if r.summary_triggered),
            "total_summary_calls": sum(sum(t.summary_calls for t in r.turns) for r in results),
        },
        "failed_cases": failed_cases,
        "cases": [asdict(r) for r in results],
    }

    report_path = SERVER_ROOT / "scripts" / "eval_report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main() -> None:
    """解析命令行参数，运行阶段三端到端评测并输出摘要。"""
    parser = argparse.ArgumentParser(description="Mentorly TutorAgent 20 用例端到端评测")
    parser.add_argument("--concurrency", type=int, default=3, help="最大并发用例数（默认 3）")
    parser.add_argument("--cases", type=str, default="", help="可选逗号分隔用例编号过滤，例如 E01,E08,E14")
    args = parser.parse_args()
    selected = {item.strip() for item in args.cases.split(",") if item.strip()} or None

    report = asyncio.run(run_evaluation(concurrency=args.concurrency, selected_ids=selected))
    print("\n=== Phase 3 Evaluation Summary ===")
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    if report["failed_cases"]:
        print("\n=== Failed Cases ===")
        print(json.dumps(report["failed_cases"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
