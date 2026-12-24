---
name: modern-diagram
description: 仅用于对话内联 HTML/CSS/JS/SVG/Canvas 交互图解与模拟器（```html），不用于 PDF/DOCX/PPTX/XLSX 内嵌图表；严禁 Mermaid 与文字卡片墙。
---

# Modern Diagram：可操控的混合视觉图解与模拟器

> **核心原则：把抽象机制变成“看得见、能亲手操作”的图形或模拟器，而不是给文字套卡片。**
> 自由组合 **HTML + CSS + JS**（交互实体、队列/内存格槽、封包飞行轨道、甘特图、用户操控台）、**内嵌 `<svg>`**（状态环路、箭头连线、生命线、指针弯弧、树形/函数曲线）与 **`<canvas>`**（高频物理/网格动画）。

> **唯一载体铁律**：随文图解**一律使用 ` ```html ` 输出**，**严禁输出 ` ```mermaid ` 或独立 ` ```svg ` 代码块**。  
> **适用范围**：仅处理对话内联图解与导出独立网页；PDF/DOCX/PPTX/XLSX 内嵌图表、架构图和流程框图不加载本技能，使用对应文档技能方案。  
> **渐进加载**：按当前场景只读取下表中的 **1 个**参考文件（`limit=500`），不要预读其余参考；引用知识库结论时直接使用 `search_knowledge` 返回来源，不额外联网核对仓库或页面。  
> **极速交付铁律（严禁对内联图解截图）**：随文内联 ` ```html ` 图解直接输出交由前端实时渲染，**严禁**写入 `.temp/` 再启动 `agent-browser` 或调用 `review` 反复截图检查（仅磁盘产物如 PDF/DOCX/PPTX/MP4 才按需抽查）。

---

## 1. 场景路由与参考文件

| 教学场景 | 推荐实现方式 | 参考文件（虚拟路径） |
| :--- | :--- | :--- |
| **网络协议演示、数据结构操作台、OS 调度/分页内存**（TCP 握手/挥手/丢包、环形队列/栈/滑窗、LRU 置换、RR 甘特图） | **HTML + CSS + JS** 交互实体（`.g-cell` / `.g-badge` / `.g-status` / `.g-tone-*` + `上一步/下一步/自动播放/点击访问/滑块`） | `/skills/modern-diagram/references/interactive_simulators.md` |
| **结构拓扑、状态环路、时序生命线、链表指针、位域、决策树** | **内嵌 `<svg viewBox="...">`** + 轻量 JS 步进/高亮 | `/skills/modern-diagram/references/svg_diagrams.md` |
| **数学函数与滑块、物理/算法动态动画、真实数据图表** | **`<svg>` / `<canvas>`** + JS（`<canvas>` 监听 `themechange`） | `/skills/modern-diagram/references/science_and_charts.md` |
| **亮/暗语义令牌、宿主原语表与防重叠规则** | — | `/skills/modern-diagram/references/visual_system.md` |
| **用户明确要求导出可编辑 `.excalidraw` / Infographic 长图** | 写入 `/output/` 顶层 | `/skills/excalidraw-diagram/SKILL.md` / `/skills/antv-infographic/SKILL.md` |

---

## 2. 视觉优先硬红线（严禁文字墙）

1. **视觉实体 + 操控反馈占主体**：用空间位置、格槽、轨道、甘特条、箭头、运动状态与颜色编码表达机制；节点/槽位只放**核心词/符号（≤ 8 字）、状态码（`.g-badge`）或数值**，单行事件条（`.g-status`）只写 1 行实时播报。
2. **禁止文字卡片墙**：严禁在图内塞入长句解释、段落摘要框、要点清单卡片或 A vs B 双栏说明卡；详细原理与纯文字对比表一律写在图外的 Markdown 正文/表格中。
3. **优先做“用户可操控”的演示**：涉及动态过程时，提供直接控制（`上一步/下一步/自动播放/重置`、点击状态/页号/入队出队、滑块调参或异常开关），让学习者亲手验证因果。

---

## 3. 安全、主题与落盘规范

1. **零外联 CSP**：禁止外部 `<script src>`、CDN、外链字体/图片或 `fetch()`。
2. **亮/暗双主题**：全程使用 `var(--fg)`、`var(--muted)`、`var(--card)`、`var(--surface)`、`var(--accent)`、`var(--tone-*)`、`var(--chart-1..6)`，禁止写死纯白背景。
3. **首行语义标题**：写 `<div class="g-header"><h2 class="g-title">图解标题</h2>...</div>`；含 `g-root`/`<svg>`/`<canvas>`/`<style>` 即自动进入预览态。
4. **防重叠与均衡构图**：SVG 用固定整数 `viewBox`、双向弯弧控制点错开与 `.g-svg-edge-label` 光晕描边；HTML 动画用 `transform` / `left` 过渡，流动虚线用 `.g-flow-line`；面板、节点与时间线在画布内均衡分布并充分利用宽度，连线与文字保持足够对比度，不要把节点堆在一侧而留下大面积空白。
5. **默认落盘**：常规随文图解直接内联输出 ` ```html `；需导出独立网页时默认直接写入 `/output/<语义文件名>.html`（无需用户额外声明路径）。
