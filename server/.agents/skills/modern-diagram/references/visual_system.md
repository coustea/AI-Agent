# 统一视觉系统与安全渲染规范 (Visual System)

本规范同时覆盖 **内联 ` ```html ` 图解（主力，支持亮/暗双主题实时同步）** 与 **静态 ` ```svg ` 图解（纯 HEX 隔离渲染）**。

---

## 1. 内联 ` ```html ` 宿主注入语义令牌（推荐首选）

前端 `HtmlSandboxFrame` 会在沙箱内自动注入完整的亮/暗双主题 CSS 变量（置于 `@layer mentorly-base` 中），当用户切换站点暗黑模式时即时更新且不重载页面。编写 ` ```html ` 图解时**直接使用下列 `var(--...)` 即可自动适配亮/暗主题**：

| 语义变量 | 亮色（暖白陶土） | 暗色（深炭夜读） | 典型用途 |
| :--- | :--- | :--- | :--- |
| `--bg` | `#FAF9F6` | `#1A1A18` | 页面底色（内联 `body` 默认透明融入卡片） |
| `--card` | `#FFFFFF` | `#222220` | 主组件卡片背景、节点面板 |
| `--surface` | `#F3F2EE` | `#282825` | 虚线子系统分区、表头、次级底板、按钮默认态 |
| `--fg` | `#1A1917` | `#ECECE8` | 主标题、正文、关键节点文字 |
| `--muted` | `#66635C` | `#9D9B93` | 副标题、职责说明、辅助连线、位标尺 |
| `--border` / `--border-strong` | `#E5E3DC` / `#D4D1C8` | `#33322D` / `#46453E` | 常规边框与强调分隔线 |
| `--accent` / `--accent-soft` / `--accent-border` / `--accent-fg` | `#B54B2A` / `#FBF0EC` / `#D4846A` / `#9F3D1E` | `#E07D5C` / `#30201A` / `#8E4B35` / `#F2A88D` | 核心引擎、焦点高亮、主路径、交互按钮 |
| `--tone-blue-{bg,border,fg,sub}` | 静谧蓝组 | 深蓝夜读组 | 输入输出、存储层、客户端、协议头 |
| `--tone-green-{bg,border,fg,sub}` | 鼠尾草绿组 | 深绿夜读组 | 成功状态、正向收益、堆区、收敛输出 |
| `--tone-amber-{bg,border,fg,sub}` | 暖琥珀组 | 深琥珀夜读组 | 缓冲队列、中间件、决策分支、栈/时序 |
| `--tone-purple-{bg,border,fg,sub}` | 柔靛紫组 | 深靛紫夜读组 | AI 模型、神经网络层、控制平面、元数据 |
| `--tone-red-{bg,border,fg,sub}` | 警示红组 | 深红夜读组 | 瓶颈、异常分支、内核边界、错误状态 |
| `--font-sans` / `--font-mono` | 系统无衬线 / 等宽字体 | 同左 | 正文排版与地址/代码/协议字段 |

### HTML 沙箱安全与排版红线
1. **严格零外联**：CSP 为 `default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data: blob:; font-src data:;`，禁止外部 JS/CSS/字体/图片/API 请求。
2. **输出精简片段即可**：直接写 `<style>...</style><div class="diagram">...</div>`（可选 `<script>...</script>`），宿主自动包裹文档壳、主题令牌与 `ResizeObserver` 自适应高度脚本。
3. **无外层大边框套娃**：前端外层已有卡片边框与顶栏，图解根容器直接排布内容，不要再套一层全宽实线边框。
4. **单屏克制高度**：内联沙箱高度上限 `860px`（超出出现滚动条），优先控制在 `240px ~ 680px` 之间；复杂多阶段内容用 Tab 或单步步进控件收拢。
5. **内嵌 SVG 继承主题**：在 ` ```html ` 内嵌 `<svg>` 时，可以直接使用 `stroke="var(--muted)"`、`fill="var(--accent)"` 或 `stroke="currentColor"`，完美随暗黑模式切换！

---

## 2. 纯 ` ```svg ` 静态调色板与 XML 安全红线

仅当输出独立 ` ```svg ` 代码块（前端通过 Blob + `<img>` 静态隔离渲染）时使用下表**硬编码 HEX**（纯 ` ```svg ` 内不可使用 `var(--...)`）：

| 语义角色 | 浅底填充 `fill` | 描边 `stroke` | 标题文字 `title` | 副标/说明 `subtext` |
| :--- | :--- | :--- | :--- | :--- |
| **中性卡片** | `#FFFFFF` | `#D4D1C8` | `#1A1917` | `#66635C` |
| **暖灰分组区** | `#F3F2EE` | `#D4D1C8` | `#1A1917` | `#66635C` |
| **赤陶主强调** | `#FBF0EC` | `#D4846A` | `#9F3D1E` | `#B54B2A` |
| **静谧蓝（信息/数据）** | `#F1F6FA` | `#8FB0CE` | `#244F7A` | `#3B6E9C` |
| **鼠尾草绿（成功/状态）** | `#EEF7F2` | `#74B496` | `#1E523A` | `#2D6A4F` |
| **暖琥珀（异步/缓冲）** | `#FBF6EA` | `#D9B468` | `#7A4807` | `#8A5309` |
| **柔靛紫（抽象/AI）** | `#F4F1FA` | `#A799CC` | `#46386F` | `#5B4B8A` |
| **警示红（错误/阻断）** | `#FCF2F1` | `#DE938C` | `#8C1E15` | `#9F251B` |

### 纯 ` ```svg ` 通用 `<defs>` 与 XML 检查表
```xml
<defs>
  <marker id="arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
    <path d="M 0 1.5 L 8.5 5 L 0 8.5 z" fill="#66635C"/>
  </marker>
  <marker id="arrowAccent" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
    <path d="M 0 1.5 L 8.5 5 L 0 8.5 z" fill="#B54B2A"/>
  </marker>
</defs>
```

| 错误写法（纯 ` ```svg ` 中会白屏） | 正确写法 |
| :--- | :--- |
| `<svg viewBox="0 0 800 400">`（缺 `xmlns`） | `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 800 400" width="100%">` |
| `<text>Auth & Rate Limit</text>` | `<text>Auth &amp; Rate Limit</text>` |
| `fill="var(--accent)"` | `fill="#B54B2A"`（需要暗黑变量联动请改用 ` ```html `） |
| `<script>...</script>` 或 `<image href="https://..."/>` | 纯 SVG 禁止脚本与外链；需要交互请直接用 ` ```html ` |
