# 统一视觉系统与安全渲染规范 (Visual System)

本规范同时覆盖 **内联 ` ```html ` 交互图解（主力，支持亮/暗双主题实时同步与右侧 Canvas 分屏画布）** 与 **静态 ` ```svg ` 矢量图解（纯 HEX 隔离渲染）**。

---

## 1. 内联 ` ```html ` 宿主注入语义令牌与编辑级设计层（推荐首选）

前端 `HtmlSandboxFrame` 会在沙箱内自动注入完整的亮/暗双主题 CSS 变量与低优先级美化层（`@layer mentorly-base` / `@layer mentorly-ui`）。当用户切换站点或画布暗黑模式时，**不重载页面即可即时同步样式**，并触发 `window.addEventListener("themechange", (e) => ...)`（`e.detail = { theme, dark }`）供 `<canvas>` 重绘。

### 语义令牌表

| 语义变量 | 亮色（暖羊皮纸与赤陶） | 暗色（暖炭夜读） | 典型用途 |
| :--- | :--- | :--- | :--- |
| `--bg` / `--background` | `#FAF9F5` | `#262624` | 独立导出页底色（内联 `body` 默认透明融入卡片） |
| `--card` / `--content` | `#FFFFFF` | `#30302E` | 主卡片表面、节点底板、Tab 激活态 |
| `--surface` / `--secondary` | `#F5F4EE` / `#F0EEE6` | `#232220` / `#363532` | 控制条、虚线子系统分区、表头、KPI 面板、说明框 |
| `--fg` / `--foreground` | `#141413` | `#FAF9F5` | 主标题、正文、关键数字与节点文字 |
| `--muted` / `--muted-foreground` | `#5E5D59` | `#A6A49B` | 副标题、职责说明、坐标轴刻度、辅助连线 |
| `--border` / `--border-strong` | `#E5E3DA` / `#D5D2C6` | `#3E3D39` / `#52504A` | 发丝级边框与控件描边 |
| `--accent` / `--accent-soft` / `--accent-border` / `--accent-fg` | `#C15F3C` / `#F9EFEA` / `#E2A993` / `#9E492B` | `#E58C6D` / `#3A2922` / `#784838` / `#F4B69F` | 核心焦点、主路径、激活态、主按钮与滑块 |
| `--tone-blue-{bg,border,fg,sub}` | 静谧蓝组 | 深蓝夜读组 | 输入输出、存储层、客户端、协议头 |
| `--tone-green-{bg,border,fg,sub}` | 鼠尾草绿组 | 深绿夜读组 | 成功/已连接状态、正向收益、堆区、收敛输出 |
| `--tone-amber-{bg,border,fg,sub}` | 暖琥珀组 | 深琥珀夜读组 | 缓冲队列、中间件、决策分支、等待态 |
| `--tone-purple-{bg,border,fg,sub}` | 柔靛紫组 | 深靛紫夜读组 | AI 模型、神经网络层、控制平面、元数据 |
| `--tone-red-{bg,border,fg,sub}` | 警示红组 | 深红夜读组 | 瓶颈、异常分支、内核边界、错误状态 |
| `--chart-1` ~ `--chart-6` | 赤陶/蓝/绿/琥珀/靛紫/青 | 高对比夜读版 | 真实数据图表多序列配色 |
| `--shadow-xs` / `--shadow-sm` / `--shadow-md` | 柔和暖阴影 | 深邃暗阴影 | 卡片微浮起与聚焦态景深 |
| `--radius-sm` / `--radius-md` / `--radius-lg` | `8px` / `12px` / `16px` | 同左 | 统一圆角体系 |
| `--font-sans` / `--font-serif` / `--font-mono` | 无衬线 / 编辑衬线 / 等宽 | 同左 | 正文、标题（`h1/h2/.g-title`）、数据与协议字段 |

### 宿主内置低优先级美化与可选 `.g-*` 原子类（零外联，可直接用）
- **原生元素自动优雅化**：`h1/h2` 默认使用编辑衬线体、`button` 具备柔和微阴影与按压回弹、`input[type="range"]` 已定制为暖赤陶圆点滑块、`table` 已带发丝分隔与 `tabular-nums` 等宽数字。
- **可选 `.g-*` 类**：`.g-root`（纵向主容器）、`.g-header` / `.g-title` / `.g-subtitle`、`.g-card`、`.g-panel`、`.g-pill`、`.g-control-bar`、`.g-btn` / `.g-btn-primary`、`.g-tabs` / `.g-tab`、`.g-kpi` / `.g-kpi-label` / `.g-kpi-value`、`.g-note`、`.g-grid-2` / `.g-grid-3`（基于 `@container` 在窄屏自动折叠单列）、`.g-animate-in`、`.g-flow-line`（SVG 虚线流动动画）。

### 生成式 UI 审美与安全红线（对标 Gemini Interactive Visuals）
1. **严格零外联**：CSP 为 `default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data: blob:; font-src data:;`，禁止外部 JS/CSS/字体/图片/API 请求。
2. **明确语义标题**：在图解顶部写清晰的 `<h2 class="g-title">...</h2>`（或 `<title>`），前端会自动提取并展示在卡片顶栏与右侧 Canvas 画布标题中。
3. **色调分层与阴影代替密集描边（严禁盒子套盒子）**：前端外层已有洁净卡片与浮层阴影，图解直接用 `.g-root` 铺开内容；分组面板、控制条、KPI 块与状态胶囊优先使用无边框色调底色（`var(--surface)` / `var(--accent-soft)` / `var(--tone-*-bg)`），需要突出的主卡片使用柔和阴影（`var(--shadow-sm)` + `inset 0 0 0 1px var(--ring-subtle)`），**不要**层层叠画 `1px solid var(--border)` 实线边框。
4. **编排与层次**：顶部「衬线主标题 + 一句副标题 + 右侧状态/步数胶囊」，中部「核心可视化画布（微弱景深、柔和语义底色、必要时配 SVG 流动连线）」，底部「清晰的状态解说 `.g-note` + 紧凑交互控件条 `.g-control-bar`」。
5. **响应与容器适配**：`body` 已启用 `container-type: inline-size`，优先使用 `.g-grid-2` / `.g-grid-3` 或 `repeat(auto-fit, minmax(...))`，确保在 700px 聊天内联、宽屏 Canvas 分屏和 360px 移动端均清爽无溢出；内联高度优先控制在 `240px ~ 640px`。
6. **Canvas 暗亮联动**：若使用 `<canvas>` 绘图，通过 `getComputedStyle(document.documentElement)` 读取 CSS 变量，并监听 `window.addEventListener("themechange", draw)`，切换主题时无缝重绘且保留当前交互参数。

---

## 2. 纯 ` ```svg ` 静态调色板与 XML 安全红线

仅当输出独立 ` ```svg ` 代码块（前端通过 Blob + `<img>` 静态隔离渲染）时使用下表**硬编码 HEX**（纯 ` ```svg ` 内不可使用 `var(--...)`）：

| 语义角色 | 浅底填充 `fill` | 描边 `stroke` | 标题文字 `title` | 副标/说明 `subtext` |
| :--- | :--- | :--- | :--- | :--- |
| **中性卡片** | `#FFFFFF` | `#D5D2C6` | `#141413` | `#5E5D59` |
| **暖灰分组区** | `#F5F4EE` | `#D5D2C6` | `#141413` | `#5E5D59` |
| **赤陶主强调** | `#F9EFEA` | `#E2A993` | `#9E492B` | `#C15F3C` |
| **静谧蓝（信息/数据）** | `#EFF5FD` | `#96B7E5` | `#1C4A8E` | `#3063AD` |
| **鼠尾草绿（成功/状态）** | `#EDF7F1` | `#82C29E` | `#22663D` | `#2C7A4B` |
| **暖琥珀（异步/缓冲）** | `#FEF6E9` | `#DFBA72` | `#8A4D07` | `#A35B14` |
| **柔靛紫（抽象/AI）** | `#F4F2FB` | `#B4AEDF` | `#4B3D9E` | `#6354B8` |
| **警示红（错误/阻断）** | `#FDF1F0` | `#E39B95` | `#9E2B22` | `#C43E32` |

### 纯 ` ```svg ` 通用 `<defs>` 与 XML 检查表
```xml
<defs>
  <marker id="arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
    <path d="M 0 1.5 L 8.5 5 L 0 8.5 z" fill="#5E5D59"/>
  </marker>
  <marker id="arrowAccent" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
    <path d="M 0 1.5 L 8.5 5 L 0 8.5 z" fill="#C15F3C"/>
  </marker>
</defs>
```

| 错误写法（纯 ` ```svg ` 中会白屏） | 正确写法 |
| :--- | :--- |
| `<svg viewBox="0 0 800 400">`（缺 `xmlns`） | `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 800 400" width="100%">` |
| `<text>Auth & Rate Limit</text>` | `<text>Auth &amp; Rate Limit</text>` |
| `fill="var(--accent)"` | `fill="#C15F3C"`（需要暗黑变量联动请改用 ` ```html `） |
| `<script>...</script>` 或 `<image href="https://..."/>` | 纯 SVG 禁止脚本与外链；需要交互请直接用 ` ```html ` |
