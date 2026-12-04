---
name: modern-diagram
description: 全领域教学与工程图解说明指南。指导 Agent 根据概念结构选择原生 SVG（主力）、Mermaid 轻量拓扑或独立交互式 HTML/SVG 产物，覆盖系统架构、流程闭环、时序泳道、协议帧、内存与指针数据结构、概念对比、象限层级、时间线路线图、AI 与数理原理示意。不用于统计数据图表（交由 antv_chart MCP）、可编辑白板（excalidraw-diagram）或商业信息长图（antv-infographic）。
---

# Modern Diagram：全领域图解说明技能

本技能用于将抽象知识、工程架构、数据流转、协议格式、对比关系与学科原理解构为**高清晰度、可直接渲染、构图即语义**的教学与工程图解。

> **渐进加载约束**：本技能挂载在虚拟路径 `/skills/modern-diagram/`。根据下表决策后，仅用 `read_file` 按需读取本次制图所需的 **1~2 个参考文件**，切勿预读全部参考文档。

---

## 1. 系统内绘图工具分工边界

在开始画图前，先确认是否属于本技能职责：

| 工具 / 技能 | 核心定位 | 何时选用 | 触发路径 / 方式 |
| :--- | :--- | :--- | :--- |
| **`modern-diagram`（本技能）** | **知识图解与原理可视化** | 架构、流程、时序、状态、协议、内存、数据结构、概念对比、象限权衡、层级模型、路线图、AI/数理示意图 | 内联 ` ```svg ` / ` ```mermaid `，或导出 `/output/*.svg`、`/output/*.html` |
| **`antv_chart` MCP 工具** | **统计数据图表** | 柱状图、折线图、饼图、散点图、雷达图、漏斗图、面积图、热力图、词云、数值仪表盘 | 直接调用 MCP 工具（若 Tutor 未直连则委派 Worker 调用） |
| **`excalidraw-diagram`** | **手绘/可编辑白板源文件** | 用户明确要求生成可拖拽二次编辑的 `.excalidraw` 文件 | 读取 `/skills/excalidraw-diagram/SKILL.md` |
| **`antv-infographic`** | **信息长图与榜单海报** | 用户明确要求生成宣传/汇报式 Infographic HTML 长图 | 读取 `/skills/antv-infographic/SKILL.md` |

---

## 2. 全类型图解 × 最佳载体决策矩阵

打破“只用 Mermaid 源码画框连线”的限制——当需要精密对齐、分层容器、曲线指针、物理/数学标注或高审美信息密度时，**优先使用原生 ` ```svg `**；仅当结构规整且节点精简时用 ` ```mermaid ` 快绘。

| 图解场景 | 推荐载体 | 必读参考文件（`read_file` 虚拟路径） |
| :--- | :--- | :--- |
| **系统架构 / 微服务 / 多 Agent 编排 / 流水线与反馈闭环 / 复杂时序泳道** | ` ```svg ` | `/skills/modern-diagram/references/architecture_and_flow.md` |
| **网络协议报文（位标尺）/ 内存地址空间 / 栈帧 / 链表・树・哈希・图指针** | ` ```svg ` | `/skills/modern-diagram/references/structures_and_protocols.md` |
| **A vs B 对比 / 2×2 概念象限与权衡 / 金字塔与同心圆层级 / 时间线路线图 / 知识树** | ` ```svg ` | `/skills/modern-diagram/references/concepts_and_comparison.md` |
| **AI 神经网络（Attention / RAG）/ 数学几何与函数定性示意 / 物理受力光路电路 / 生化机制** | ` ```svg ` | `/skills/modern-diagram/references/science_and_interactive.md` |
| **标准拓扑快绘（≤ 8~10 节点的流程图、状态机、简明时序、ER 图、类图、Git 分支）** | ` ```mermaid ` | `/skills/modern-diagram/references/architecture_and_flow.md`（第 4 节） |
| **用户要求导出文件，或需要滑块调参 / 单步推演 / 交互演示** | `/output/*.svg` 或 `/output/*.html` | `/skills/modern-diagram/references/science_and_interactive.md`（第 3 节） |

> **目录隔离**：导出成品文件统一写入 `/output/` 顶层；绘制过程中的草稿、转换脚本或中间文件放入 `/.temp/diagrams/`，不要放入 `/output/`。

通用设计规范按需查阅：
- **配色系统、`<defs>` 阴影箭头模板、中文防截断公式**：`/skills/modern-diagram/references/visual_system.md`
- **20 个纯 SVG 24×24 微图标库（架构/通用/学科）**：`/skills/modern-diagram/references/icon_library.md`

---

## 3. 核心设计原则与 SVG 渲染安全红线

### ① 构图即语义（Visual Isomorphism）
- **结构服从概念**：对比用左右双栏、演进用时间主干轴、循环用闭环回流、层级用嵌套或金字塔、指针用三次贝塞尔曲线。
- **拒绝“万物皆方框”**：标题、标注、协议名、树枝文本优先自由排版；只对独立实体、分组边界或箭头端点加容器，留白本身就是视觉层级。

### ② 暖白陶土协调审美与无外框原则
- **透明画布与无全画布外框（重要）**：直接排布主体模块与区域背景，画布底色保持透明，**严禁在最外层绘制包裹整张画布的大矩形描边边框（如 `<rect x="0" y="0" width="W" height="H" stroke=...>`）**，避免与聊天消息气泡/暗色模式暖白底板产生“边框套边框”。
- **克制低饱和配色**：以暖灰（`#1A1917` / `#66635C` / `#E5E3DC`）为骨架，赤陶（`#B54B2A` / `#FBF0EC`）、静谧蓝（`#244F7A` / `#F1F6FA`）、鼠尾草绿（`#2D6A4F` / `#EEF7F2`）、暖琥珀（`#8A5309` / `#FBF6EA`）与柔靛紫（`#5B4B8A` / `#F4F1FA`）做语义区分；禁止 `#ff0000` / `#00ff00` / `#0000ff` 等高饱和刺眼纯色。

### ③ 前端 `SvgDiagramBlock` 渲染安全红线（极易踩坑）
本平台前端将 ` ```svg ` 代码块转为 Blob URL 后通过 `<img src="blob:...">` 独立文档隔离渲染，因此 **任何 XML 语法或外部依赖错误都会导致整张图完全白屏**：
1. **根标签必须声明完整**：`<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 W H" width="100%">`（勿写死像素 `width` 导致溢出，且 `viewBox` 四周留白 ≥ `20px` 防止 `feDropShadow` 被裁切）。
2. **严格 XML 转义**：`<text>` 正文与属性值中的 `&` 必须写成 `&amp;`，`<` / `>` 必须写成 `&lt;` / `&gt;`；所有属性必须使用双引号；空元素必须标准自闭合 `/>`。
3. **绝对纯净无外链**：严禁在 SVG 内使用 `var(--...)` CSS 变量、`<script>`、外链字体/图片（`<image href="http...">`）或复杂 `<foreignObject>` HTML 嵌套。
4. **中文防溢出与防压线**：中文单字宽约 `fontSize × 1.0`，英文/数字约 `fontSize × 0.6`，卡片宽度至少比最长单行文本多出 `32px`；长文本用 `<tspan x="..." dy="16">` 显式换行；连线上的文字标签务必垫白底/浅底胶囊矩形遮挡穿过的线段。

---

## 4. 交付前质量自检清单

输出图解前逐项核对：
- [ ] **载体匹配**：未用静态图强行替代统计图表（统计数据交 `antv_chart`），也未把复杂布局硬塞进受限的 Mermaid 语法。
- [ ] **XML 与根属性完整**：含 `xmlns="http://www.w3.org/2000/svg"` 与 `viewBox`，无未转义 `&`/`<`/`>`、无 `var(--...)`、无 `<script>` 与外链资源。
- [ ] **无全画布外框**：最外层无整图边框矩形，四周留有 `20px` 以上呼吸空间与阴影安全边距。
- [ ] **排版清晰不重叠**：文字未超出矩形框，连线标签带底色遮罩，关键组件卡片配有微图标或语义形状。
- [ ] **图文互补**：图解下方用 **1~2 句精炼文字**点明核心因果、数据流向或结论，不复述图内全部文字。
