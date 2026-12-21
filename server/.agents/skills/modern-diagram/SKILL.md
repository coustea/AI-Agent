---
name: modern-diagram
description: 全领域教学与工程图解说明指南。指导 Agent 根据结构与交互需求选择内联 HTML 图解（主力，支持 CSS Grid/Flex 自动排版、内嵌 SVG 与交互推演）、Mermaid 轻量拓扑、原生 SVG 几何矢量或独立 /output/*.html 产物，覆盖系统架构、流程闭环、时序泳道、协议帧、内存与指针数据结构、概念对比、象限层级、时间线路线图、AI 与数理原理示意，以及基于真实数据的柱状图、折线图、饼图与散点图。不用于可编辑白板（excalidraw-diagram）或商业信息长图（antv-infographic）。
---

# Modern Diagram：全领域图解说明技能

本技能用于将抽象知识、工程架构、数据流转、协议格式、对比关系与学科原理解构为**高清晰度、自动排版不重叠、支持亮/暗主题与交互探索**的教学与工程图解。

> **渐进加载约束**：本技能挂载在虚拟路径 `/skills/modern-diagram/`。根据下表决策后，仅用 `read_file` 按需读取本次制图所需的 **1~2 个参考文件**，切勿预读全部参考文档。

---

## 1. 系统内绘图技能分工边界

在开始画图前，先确认职责归属：

| 技能 | 核心定位 | 何时选用 | 触发路径 / 方式 |
| :--- | :--- | :--- | :--- |
| **`modern-diagram`（本技能）** | **知识图解、真实数据可视化与交互推演** | 架构、流程、时序、状态、协议、内存、数据结构、概念对比、象限权衡、层级模型、路线图、AI/数理示意、单步交互演示、真实数据的柱状图/折线图/饼图/散点图 | 对话内联 ` ```html `（主力）/ ` ```mermaid ` / ` ```svg `，或导出 `/output/*.html` |
| **`excalidraw-diagram`** | **手绘/可编辑白板源文件** | 用户明确要求生成可拖拽二次编辑的 `.excalidraw` 文件 | 读取 `/skills/excalidraw-diagram/SKILL.md` |
| **`antv-infographic`** | **信息长图与榜单海报** | 用户明确要求生成宣传/汇报式 Infographic HTML 长图 | 读取 `/skills/antv-infographic/SKILL.md` |

---

## 2. 全类型图解 × 最佳载体决策矩阵

前端对标准 **` ```html `**、**` ```mermaid `**、**` ```svg `** 均提供静谧编辑风卡片、`预览 | 代码` 切换、源码高亮、下载及 **右侧分屏 Canvas 画布 / 全屏查看**：
- **主力优先用内联 ` ```html `**：宿主自动注入亮/暗语义变量、`--chart-1..6`、`--font-serif`、原生控件美化与可选 `.g-*` 原子类，支持自动提取 `<h2 class="g-title">` / `<title>` 作为卡片与 Canvas 标题，彻底告别粗糙灰框与文字重叠；
- **简明拓扑快绘用 ` ```mermaid `**：≤ 8~10 节点的规整流程图、状态机、ER 图、UML 类图、Git 分支图，最省 Token；
- **纯几何/数学曲线用 ` ```svg `**：函数曲线、定积分面积、受力矢量、光路电路等纯坐标路径图，或用户明确要求 `.svg` 矢量文件。

| 图解场景 | 推荐载体 | 必读参考文件（`read_file` 虚拟路径） |
| :--- | :--- | :--- |
| **系统分层架构 / 微服务 / 多 Agent 编排 / 流水线与反馈闭环 / 时序泳道** | ` ```html `（主力） | `/skills/modern-diagram/references/html_diagrams.md` |
| **A vs B 对比 / 2×2 象限权衡 / 金字塔与同心圆层级 / 时间线路线图 / 知识卡片树** | ` ```html `（主力） | `/skills/modern-diagram/references/html_diagrams.md` 或 `concepts_and_comparison.md` |
| **网络协议 32-bit 报文标尺 / 虚拟内存与栈帧 / 链表・树・哈希结构** | ` ```html `（Grid+内嵌 SVG） | `/skills/modern-diagram/references/html_diagrams.md` 或 `structures_and_protocols.md` |
| **交互式单步推演（算法/TCP 握手/状态机）/ 滑块调参 / Tab 切换演示** | ` ```html `（内联原生 JS） | `/skills/modern-diagram/references/html_diagrams.md` |
| **真实数值图表（柱状/条形图、折线图、饼图/构成图、散点图）** | ` ```html `（CSS Grid + 内嵌 SVG） | `/skills/modern-diagram/references/html_diagrams.md`（第 5 节） |
| **标准拓扑快绘（≤ 8~10 节点流程图、状态机、简明时序、ER、类图、Git 分支）** | ` ```mermaid ` | `/skills/modern-diagram/references/architecture_and_flow.md`（第 4 节） |
| **数学几何与函数定性示意 / 物理受力光路电路 / 纯矢量 AI 框图** | ` ```svg `（或 ` ```html ` 内嵌 SVG） | `/skills/modern-diagram/references/science_and_interactive.md` |
| **用户明确要求导出独立网页文件，或体量庞大的多面板专题模拟器** | `write_file` → `/output/*.html` | `/skills/modern-diagram/references/science_and_interactive.md`（第 3 节） |

> **目录隔离**：常规随文图解直接内联输出，不落盘；仅独立导出成品写入 `/output/` 顶层，过程脚本放 `/.temp/diagrams/`。

通用视觉与图标参考按需查阅：
- **亮/暗主题 CSS 令牌、SVG 色板与渲染安全红线**：`/skills/modern-diagram/references/visual_system.md`
- **20 个纯 SVG 24×24 微图标库（HTML 中可直接 `stroke="currentColor"`）**：`/skills/modern-diagram/references/icon_library.md`

---

## 3. 核心设计原则与渲染安全红线

### ① 构图即语义（Visual Isomorphism）
- **结构服从概念**：对比用双栏、协议位宽用 32 列 CSS Grid、内存用地址轴+生长方向、演进用时间主干轴、循环用闭环回流、层级用嵌套或金字塔、指针用曲线连线。
- **拒绝“万物皆方框”与装饰噪音**：用字号、字重、留白和低饱和语义底色建立层级，不堆砌花哨霓虹渐变或无意义边框套边框。

### ② 内联 ` ```html ` 规范与安全红线（核心）
前端使用严格隔离沙箱 `<iframe sandbox="allow-scripts">` + 零外联 CSP 渲染内联 ` ```html `，并**自动注入亮/暗双主题语义变量、`@layer mentorly-ui` 原子类（`.g-*`）、`themechange` 主题同步事件与零跳动高度自适应脚本**：
1. **触发默认预览与标题提取**：代码块内包含 `<style>`（或 `<!doctype html>` / `<svg>` / `<canvas>`）即默认进入**预览**态；顶部写 `<h2 class="g-title">图解标题</h2>` 即可让卡片顶栏与右侧 Canvas 画布自动显示真实标题；无需重复写 `<!doctype html><head>` 样板。
2. **亮/暗主题与编辑质感**：优先使用宿主注入的语义变量（`var(--card)`、`var(--surface)`、`var(--fg)`、`var(--muted)`、`var(--border)`、`var(--accent)`、`var(--chart-1..6)`、`var(--tone-*)`）与可选 `.g-*` 原子类（详见 `visual_system.md`）；若使用 `<canvas>`，监听 `window.addEventListener("themechange", draw)` 保证切换主题实时重绘。
3. **绝对零外联**：严格禁止 `<script src="https://...">`、外链 CSS/Google Fonts、外部图片 URL、`fetch()` 等网络请求（会被沙箱 CSP 直接拦截）；图标直接用内联 `<svg>`，交互逻辑用轻量原生 JS。
4. **控制尺寸与容器响应式**：`body` 已开启 `container-type: inline-size`，网格使用 `.g-grid-2` / `.g-grid-3` 或 `repeat(auto-fit, minmax(...))`，兼顾聊天气泡内联、宽屏 Canvas 分屏和手机端；整体高度保持紧凑克制（建议 ≤ 640px，复杂多面板用 Tab/步进控件收拢）。
5. **不滥用 HTML 图解**：讲解基础 HTML 语法示例时只写简洁标签片段（不加 `<style>`），前端会自动默认展示高亮源码供学习，同时允许学生一键点「预览」。

### ③ 纯 ` ```svg ` 与 ` ```mermaid ` 安全红线
- **` ```svg `**：前端通过 Blob + `<img>` 静态隔离渲染——必须含 `xmlns="http://www.w3.org/2000/svg"` 与 `viewBox`；严格转义 `&amp;` / `&lt;` / `&gt;`；禁止 `var(--...)`、`<script>` 与外链；不画最外层整图边框。
- **` ```mermaid `**：流程图/拓扑图中的所有节点标签、子图标题及含符号的边标签一律用英文双引号包裹（如 `A["函数值 f(x)"] -->|"决定"| B["微元矩形高度"]`，严禁裸写 `A[函数值 f(x)]`；标签内英文双引号转义为 `&quot;`）；不硬编码大段 `style`/`classDef` 覆盖主站暗/亮主题变量。

---

## 4. 交付前质量自检清单

- [ ] **载体最优**：真实数据图表、架构/对比/协议/内存/交互推演用内联 `html`；简明拓扑用 `mermaid`；纯几何曲线用 `svg`。
- [ ] **零外联与暗亮兼容**：内联 `html` 无任何外部链接，使用 `var(--...)` 语义变量适配亮/暗双主题；带 `<style>` 确保默认即展示预览。
- [ ] **排版清爽无遮挡**：无横向爆框、无文字截断或压线，交互按钮与状态反馈清晰可达。
- [ ] **图文互补**：图解下方用 **1~2 句精炼文字**点明核心因果、关键取舍或学习要点，不机械复述图内全部文字。
