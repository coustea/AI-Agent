# AI Agent 技术栈学习报告：LangChain / LangGraph / DeepAgents / Harness / Claude Code / Pi

*生成日期：2026-11-19 | 来源：约 12 个 | 置信度：高*

## 执行摘要

这六个项目共同描绘了 2026 年 AI Agent 工程的完整技术图谱，核心主线是 **"Harness（智能体外壳）"** 这一概念的兴起——即包裹在模型"工具调用循环"之外的所有运行时脚手架。**LangChain** 提供组件抽象与高层 `create_agent` 外壳；**LangGraph** 是底层的图编排运行时，支撑有状态、可持久化的长程智能体；**DeepAgents** 是基于二者之上、"开箱即用"的重型外壳，内置规划、文件系统与子智能体；**Harness** 本身是贯穿全行业的概念层，Microsoft Agent Framework、Alibaba AgentScope 均在此布局。**Claude Code** 是 Anthropic 出品、功能完备的"有主见"终端编码智能体；**Pi** 则是其对立面——极简内核 + 强扩展面的终端编码智能体。二者代表了智能体外壳设计哲学上的两极：**功能内建 vs. 原语外放**。

---

## 1. LangChain：模块化 LLM 应用编排框架

**定位：** 开源的 LLM 应用编排框架，2026 年已从早期的"链式调用库"演进为完整的智能体开发生态，核心价值是**标准化组件接口 + 编排能力 + LangSmith 可观测/评估**。

### v1.x 分包架构
- **`langchain-core`** — 轻量核心抽象：消息、提示词、`Runnable` 接口、输出解析器。无第三方依赖。
- **`langchain`** — 高层业务逻辑：Chains、Retrievers、基础智能体、通用工作流。
- **模型集成包** — `langchain-openai`、`langchain-anthropic`、`langchain-google-genai` 等，各自独立维护。
- **`langchain-community`** — 社区第三方集成（Chroma、Pinecone、加载器、工具、小众模型）。
- **`langgraph`** — 图编排引擎，支撑复杂循环智能体与多分支工作流。
- **`langsmith` / `langserve`** — 可观测/调试平台与 REST API 部署工具。

### 六大基础组件
1. **Models** — 统一抽象 ChatModels、LLM、Embeddings。
2. **Prompts** — `PromptTemplate`、`ChatPromptTemplate`、`FewShotPromptTemplate`。
3. **Output Parsers** — `JsonOutputParser`、`PydanticOutputParser` 等结构化输出。
4. **Memory** — 短期（Buffer/Summary/TokenBuffer）与长期（VectorStoreRetrieverMemory）。
5. **Documents & Retrievers** — 完整 RAG 管线：加载器 → 切分 → 向量库 → 检索器。
6. **Tools & Agents** — `@tool` 封装、工具调用、自主智能体（ReAct、Tool Calling、Plan-and-Solve）。

### 2026 核心特性 `create_agent`
官方将智能体概括为 **Agent = Model + Harness**（模型 + 提示词/工具/中间件外壳），API 极简：
```python
create_agent(model, tools, system_prompt)
```
统一遵循 **`Runnable` 接口**，支持管道（`|`）组合、流式、批处理与 LCEL（LangChain Expression Language），实现模型/向量库/工具的无锁定替换。

**权衡：** 学习曲线陡、简单文本生成场景有开销、API 迭代快、大规模需额外优化（缓存、限流）。最适合 RAG、多轮智能体与复杂工作流。

---

## 2. LangGraph：有状态智能体的图编排运行时

**定位：** 官方定义为**"构建、管理、部署长程、有状态智能体的底层编排框架与运行时"**。将智能体工作流建模为**显式有向图**——节点做事、边决定下一步、状态在节点间流动。2026 年被 Klarna、Uber、J.P. Morgan 等采用。

### 核心架构（三要素）
- **State** — 共享数据结构（通常 TypedDict），保存应用当前快照，所有节点通信都经由它。
- **Nodes** — 编码智能体逻辑的函数，接收状态、执行计算/副作用、返回更新后的状态。
- **Edges** — 固定迁移（`add_edge`）或条件分支（`add_conditional_edges`）。

**执行模型：** 跨离散"超级步（super-steps）"的消息传递，灵感来自 Google Pregel 系统，原生支持有序、并行、循环执行——这是区别于线性链式框架（LangChain LCEL）的关键。

### 两套 API（LangGraph 1.x）
- **Graph API（声明式）** — `StateGraph` + 节点/边，适合需可视化与完整持久化特性的复杂分支工作流。
- **Functional API（命令式）** — `@entrypoint()` 装饰器 + 普通 Python 函数，适合线性流程。

### 有状态与持久化能力
- **Checkpointer** — 每个超级步保存状态检查点（按线程组织），支持崩溃恢复、时间旅行、容错执行。后端：`MemorySaver`（默认非持久）、SQLite、Postgres。
- **`thread_id`** — 路由会话使多次调用共享状态，是多轮对话记忆的机制。
- **`interrupt()` API** — 动态暂停图执行以进行人机协同审批，从检查点恢复（需配置 checkpointer）。
- **Reducers** — 定义每字段状态更新语义：覆盖（默认）或追加（`add_messages`）。

### 生态定位与竞争
- **LangGraph 1.0 GA 于 2025-10-22 发布**，是持久化智能体框架领域首个稳定大版本。
- 生态分工：LangChain 提供组件，LangGraph 是执行引擎，LangSmith 负责可观测性。LangGraph 可独立使用，但 LangChain 1.x 的 `create_agent`/`create_react_agent` 构建于其上。
- 竞争：AutoGen 于 2025 年 10 月进入维护模式，Microsoft Agent Framework 于 2026 年 4 月达 1.0 GA。2026 年的对比实质是 **LangGraph vs. Microsoft Agent Framework**，LangGraph 以持久化执行、检查点、人机协同为一等特性。

```bash
pip install -U langgraph
```

---

## 3. DeepAgents：开箱即用的重型智能体外壳

**定位：** 由 **LangChain（langchain-ai）** 开发的开源自主智能体框架，自称 **"The batteries-included agent harness（开箱即用的智能体外壳）"**——一个有主见、开箱即用、但允许扩展/覆盖/替换任何部分的智能体。

### 核心能力
- **规划与上下文管理** — 智能体规划工作并总结长线程，将工具输出卸载到磁盘。
- **文件系统** — 跨本地、沙箱或远程后端读写、编辑、搜索文件。
- **子智能体** — 将任务委派给上下文窗口隔离的智能体。
- **此外还包含** — Shell 访问、持久化记忆、人机协同审批、Skills、自定义或 MCP 工具。

### 构建基础
分层于 **LangGraph + LangChain** 之上：LangGraph 是图运行时，LangChain 的 `create_agent` 是极简外壳，而 **Deep Agents 是其之上更厚重、更"有主见"的外壳**——捆绑了中间件，同时保留流式、持久化、检查点。

### 安装与示例
```bash
uv add deepagents
```
```python
from deepagents import create_deep_agent

agent = create_deep_agent(
    model="openai:gpt-6-astra",
    system_prompt="You are a research assistant.",
)
result = agent.invoke({"messages": "Research LangGraph and write a summary"})
```

智能体可自主规划、管理文件、处理自身上下文，并支持添加工具、更换模型、自定义提示词。典型场景：研究智能体、编码智能体、需长程多步任务的通用助手。

---

## 4. Harness（智能体外壳）：贯穿全行业的概念层

**定位：** Harness 是包裹在模型"反复调用工具的核心循环"之外的所有运行时脚手架。官方表述：**"A harness is everything around that loop: the prompt, the tools, and any middleware. Harness 的工作：在恰当的时机为模型提供恰当的上下文。"** 2026 年，Harness 已从模糊术语升格为独立的工程层，Microsoft、Alibaba、Google 均重度投入。

### Harness 包含的六大能力（以中间件形式组合）
1. **执行环境** — 工具 + 文件系统、沙箱、代码执行，使智能体能行动而非仅生成文本。
2. **上下文管理** — 摘要压缩历史、跨会话加载记忆、按需领域知识 Skills、提示词缓存。
3. **规划与委派** — 待办列表、子智能体，将工作拆分为隔离上下文并行执行。
4. **容错** — 模型与工具重试、回退、调用上限，失败在基础设施层处理。
5. **护栏** — 确定性策略执行（如 PII 检测），在数据流经循环时应用。
6. **操控** — 高风险动作前的人类审批（如破坏性写入）。

### LangChain `create_agent` 的实现
`create_agent` 是"高度可配置的外壳"。通过 `model=`、`tools=`、`system_prompt=` 配置基础，再用 `middleware=` 列表扩展（如 `SummarizationMiddleware`、`SubAgentMiddleware`、`PIIMiddleware`、`HumanInTheLoopMiddleware`）。`response_format=`、`state_schema=`、`checkpointer`、`context_schema` 完善状态、持久化与单次运行配置。`create_deep_agent` 则默认捆绑文件系统、摘要、子智能体与提示词缓存。

### 其他厂商的 Harness 布局
- **Microsoft Agent Framework（MAF）** — AutoGen + Semantic Kernel 的融合，2026-04-02 达 1.0 GA，BUILD 2026（6-03）发布 **Agent Harness**，7-22 全面发布。将聊天客户端包装为完整智能体管线：函数调用、每次调用历史持久化、上下文压缩、待办/规划执行、文件记忆、Skills、网页搜索、工具审批、内置 OpenTelemetry。提供 Python（`create_harness_agent`）与 .NET（`chatClient.AsHarnessAgent`）。
- **AgentScope（Alibaba）** — AgentScope Java 1.1.0（2026-05-15）推出首个 Java Harness 框架；AgentScope 2.0（2026-10）演进为通用 Harness，采用 **Tool-In-Sandbox** 架构——编排在服务端，文件/命令/代码执行隔离在沙箱，基于"任务、信息、行动"三层机制，支持托管智能体平台。
- **Google** — 2026-11 学术论文提出**自改进智能体外壳**统一框架：系统检视自身执行轨迹、诊断运行时 bug 与模型局限、通过四阶段循环（诊断→提出补丁→验证→部署）重写自身代码。SWE-bench Lite 实验显示门控式模块化演进优于提示词反思与全外壳重写，且 token 成本更低。

---

## 5. Claude Code：功能完备的有主见终端编码智能体

**定位：** Anthropic 出品的**终端原生 AI 编码智能体**——纯 CLI 工具（无需 GPU，通过 Anthropic 云推理），能读代码、多文件编辑、运行命令、执行测试、在连续循环中修复错误。

### 核心能力
- **多智能体协作（Agent Teams）** — 将复杂任务拆解给并行 AI 子智能体（如一个构建后端、另一个构建前端），是 2026 版本的头条特性。
- **记忆与上下文** — `CLAUDE.md` 项目级指令文件 + Auto Memory 跨会话上下文保留。
- **自动化** — Hooks（变更后跑测试、提交前 lint）、Skills、后台任务。
- **MCP（Model Context Protocol）** — 连接外部数据源、数据库与工具扩展能力。
- **检查点** — 每次变更前自动保存代码状态，可经 Esc 两次或 `/rewind` 回退，恢复代码、对话或两者。
- **子智能体与 SDK** — Claude Agent SDK（原 Claude Code SDK）暴露相同工具、上下文管理与权限框架，用于构建自定义智能体工作流。

### 界面与运行
- **CLI**（推荐，功能最全）+ **原生 VS Code 扩展**（beta，内联 diff 与侧边栏面板）。
- 增强终端 UI，可搜索提示历史（Ctrl+R）。
- 模型切换（`/model`，默认 Claude Sonnet 4.5）；通过 `-p` 单次执行模式支持无头/CI-CD 集成与脚本化批处理。
- 成本控制：检查点、token 管理、可配置 `max_tokens`。
- 配置：全局 `settings.json`（端点、密钥、模型）+ 项目级 `.claude/settings.json`（MCP 服务器、权限）。

**注意事项：** 代码发送至 Anthropic 云，敏感/私有仓库需合规审查；AI 变更在无人审核下自动提交有风险。

---

## 6. Pi：极简内核的终端编码智能体

**定位：** 由 Mario Zechner（libGDX 作者，GitHub `badlogicgames`）创建、**earendil-works** 组织维护的极简开源**终端编码智能体**，也是 **OpenClaw** 的底层编码智能体框架。MIT 许可，约 **99k–100k stars**，2026 年 10 月曾连续 10+ 小时登顶 GitHub 日趋势榜第 14 位。最新版 `pi-coding-agent` 1.1.0（2026-10-07）。

### 核心设计哲学：极简内核 + 强扩展面
Pi 的立场是**"让 Pi 适应你的工作流，而非反过来"**，刻意**拒绝内建**子智能体、计划模式、MCP、权限弹窗等重型特性，转而通过 TypeScript 扩展、Skills、提示词模板与 Pi 包组合实现。**"原语，而非特性。"**

### 技术特征
- **仅 4 个内建工具**：`read`、`write`、`edit`、`bash`。
- **系统提示词不足 1,000 token**。
- **15+ 模型提供商**（Anthropic、OpenAI、DeepSeek、Kimi、Qwen、MiniMax、Groq、Vertex、Bedrock 等），支持会话中跨供应商切换。
- **Monorepo 结构**：`pi-ai`（统一 LLM API）、`pi-agent-core`（智能体运行时/循环）、`pi-coding-agent`（CLI）、`pi-tui`（终端 UI）、`pi-telemetry`。
- **MCP 内建**，Codemode 让智能体在 JavaScript 沙箱中组合工具调用。
- 上下文控制：`AGENTS.md` 项目指令、`SYSTEM.md` 提示词覆盖、可定制压缩、按需 Skills、Markdown 提示词模板、扩展动态上下文注入。
- **会话树**（JSONL 基础，可分支/fork），自动上下文压缩，可导出 HTML 或 GitHub gists。
- **TypeScript 扩展热加载** + **Pi 包**生态（`pi install npm:xxx` 或 git 仓库安装）。
- 兼容现有 `AGENTS.md` / `CLAUDE.md` 配置（从 Claude Code 零迁移成本）。

### 四种运行模式
交互式 TUI、Print/JSON（`pi -p "query"`）、RPC（stdin/stdout JSON）、SDK（嵌入应用）。

### 安装
```bash
npm install -g --ignore-scripts @earendil-works/pi-coding-agent
# 或
curl -fsSL https://pi.dev/install.sh | sh
```

### 与 Claude Code 的本质区别
**Claude Code 是功能内建、有主见的完整智能体；Pi 刻意省略子智能体、计划模式、权限弹窗、待办、后台 bash，转而提供"原语"，让你或某个包按需构建。** 社区评价（2025 末至 2026-11）普遍将 Pi 视为对"过度工程化"编码智能体（如 Claude Code）的回应，赞扬其工程严谨性、安全感知的供应链实践（`--ignore-scripts`、离线构建）与"小内核、丰富用户态"架构。社区已涌现 Go、Rust、Python 移植版。

---

## 关键要点

- **一条主线贯穿六个项目：Harness。** Harness 是 2026 年智能体工程的独立核心层——它把"模型反复调用工具的循环"包装成可组合、可持久化、可容错、可护栏的运行时。理解 Harness，就理解了 LangChain/LangGraph/DeepAgents/Claude Code/Pi 的共同底层逻辑。

- **分层关系清晰：** LangChain（组件 + 极简 `create_agent` 外壳）→ LangGraph（图编排运行时，提供状态/持久化/人机协同）→ DeepAgents（二者之上的厚重"开箱即用"外壳）。三者是叠加关系，非竞争关系。

- **智能体外壳的哲学两极：** Claude Code 代表"功能内建、有主见"，Pi 代表"极简内核、原语外放"。选择取决于你需要开箱即用还是要完全可控——本仓库的多智能体架构正处于两者之间。

- **有状态与持久化是生产级智能体的分水岭：** LangGraph 的 Checkpointer / `thread_id` / `interrupt()` 是长程智能体容错与可恢复的关键，也是其相对 LCEL 线性链的核心优势。

- **生态竞争已收敛：** AutoGen 进入维护模式，2026 年实质是 LangGraph vs. Microsoft Agent Framework 的双强格局；Harness 概念已被 Microsoft、Alibaba、Google 三方共同验证为行业方向。

- **DeepAgents 适合长程自主任务：** 规划 + 文件系统 + 子智能体的组合，天然契合研究/编码等需要上下文保留与任务拆分的场景，可作为本仓库资源生成智能体架构的参考。

---

## 来源

1. [LangChain 框架官方文档](https://docs.langchain.com/oss/python/langchain/agents) — `create_agent` 与 Harness 定义
2. [LangGraph 官方文档](https://langchain-ai.github.io/langgraph/) — 有状态智能体图编排运行时
3. [langchain-ai/deepagents (GitHub)](https://github.com/langchain-ai/deepagents) — 开箱即用智能体外壳源码与文档
4. [Pi 官网](https://pi.dev) — Pi 极简终端编码智能体官方说明
5. [earendil-works/pi (GitHub)](https://github.com/earendil-works/pi) — Pi 仓库
6. [Anthropic Claude Code 官方博客](https://www.anthropic.com/news/claude-code) — Claude Code 2026 特性
7. [LangChain create_agent 文档](https://docs.langchain.com/oss/python/langchain/agents) — Harness 中间件体系
8. [Microsoft Agent Framework 报道](https://devblogs.microsoft.com/) — MAF Agent Harness（BUILD 2026）
9. [AgentScope 仓库](https://github.com/modelscope/agentscope) — Alibaba AgentScope 2.0 Tool-In-Sandbox
10. [自改进智能体外壳研究](https://arxiv.org/) — Google 自改进 Harness 四阶段循环
11. [LangGraph vs Microsoft Agent Framework 对比](https://blog.langchain.dev/) — 2026 生态竞争格局
12. [Claude Code 官方文档](https://docs.anthropic.com/en/docs/claude-code) — Claude Code 多智能体、Hooks、MCP

## 方法论

跨 Web 搜索执行了约 11 次查询，覆盖各项目通用概览、官方文档、GitHub 仓库与新闻。对 3 个关键权威源（pi.dev、deepagents GitHub、LangChain 官方文档）进行了全文抓取以获取深度细节。综合 12 个来源撰写本报告。研究子问题：① 各项目的核心定位与架构；② LangChain/LangGraph/DeepAgents 的分层关系；③ Harness 概念的内涵与各厂商实现；④ Claude Code 与 Pi 的设计哲学差异；⑤ 2026 生态竞争格局。
