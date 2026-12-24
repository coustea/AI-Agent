# 统一视觉令牌、混合舞台原语与防重叠规范

所有随文图解统一采用 ` ```html `，由前端 `HtmlSandboxFrame` 自动注入亮/暗双主题 CSS 变量与 `@layer mentorly-ui` 精简原语。切换主题时自动触发 `themechange` 事件（`e.detail = { theme, dark }`）供 `<canvas>` 重绘。

---

## 1. HTML + CSS + JS 与 SVG / Canvas 协作分工

| 手段 | 最适用元素 |
| :--- | :--- |
| **HTML + CSS + JS** | 协议封包轨道、内存页帧、队列/栈/哈希桶格槽、CPU 调度甘特图、状态徽章、交互按钮/滑块/开关 |
| **内嵌 `<svg>`** | 状态机弯弧环路、时序生命线、任意角度有向箭头、链表/树指针连线、32-bit 比例位图、函数曲线 |
| **内嵌 `<canvas>`** | 物理波形/粒子、图搜索网格等高频逐帧动画 |

---

## 2. 宿主注入语义令牌（HTML CSS 与 SVG `fill`/`stroke` 通用）

| 语义变量 | 亮色（暖羊皮纸与赤陶） | 暗色（暖炭夜读） | 典型用途 |
| :--- | :--- | :--- | :--- |
| `--bg` / `--card` / `--surface` | `#FAF9F5` / `#FFFFFF` / `#F5F4EE` | `#262624` / `#30302E` / `#232220` | 页面底色 / 槽位与高亮节点 / `.g-stage` 舞台底色 |
| `--fg` / `--muted` | `#141413` / `#5E5D59` | `#FAF9F5` / `#A6A49B` | 主标题与核心字 / 副标签与辅助线 |
| `--border` / `--border-strong` | `#E5E3DA` / `#D5D2C6` | `#3E3D39` / `#52504A` | 轨道线、网格、虚线生命线、分区框 |
| `--accent` / `--accent-soft` / `--accent-border` / `--accent-fg` | 赤陶色系 | 柔赤陶夜读版 | 激活节点、主路径、当前封包/操作 |
| `--tone-{blue,green,amber,purple,red}-{bg,border,fg}` | 五组低饱和语义色 | 深色夜读版 | 角色/状态/队列/内存帧颜色编码 |
| `--chart-1` ~ `--chart-6` | 赤陶/蓝/绿/琥珀/靛紫/青 | 高对比夜读版 | 函数曲线、多序列数据 |
| `--font-sans` / `--font-serif` / `--font-mono` | 无衬线 / 编辑衬线 / 等宽 | 同左 | 正文标签 / `.g-title` / 状态码与数值 |

---

## 3. `@layer mentorly-ui` 精简原语表

- **骨架与控制**：`.g-root`、`.g-header` / `.g-title` / `.g-pill`、`.g-stage`、`.g-toolbar`、`.g-btn`、`.g-btn-primary`、`.g-tabs` / `.g-tab`（`.active`）、`.g-legend` / `.g-legend-item` / `.g-dot`、`.g-kpi-strip` / `.g-kpi` / `.g-kpi-label` / `.g-kpi-value`。
- **交互模拟器实体原语**：
  - `.g-tone-{accent,blue,green,amber,purple,red}`：统一语义着色（浅底色 + 深对比字 + 极轻内描边），适用于格槽、封包、甘特条、徽章。
  - `.g-cell`（支持 `.active` 浮起与强调环）：数组/队列/栈/物理页帧/缓存行通用槽位。
  - `.g-badge`：紧凑等宽状态码胶囊（如 `SYN_SENT`、`TIME_WAIT`、`RUNNING`、`HIT`、`MISS`）。
  - `.g-status`：单行实时事件播报条（自动截断防撑高，禁止写多段长解释）。
- **SVG 排版与动效**：`.g-svg-label`、`.g-svg-sub`、`.g-svg-code`、`.g-svg-edge-label`（`paint-order: stroke` 自动断线防粘连）、`.g-flow-line`、`.g-pulse`。

---

## 4. 防碰撞与性能纪律

1. **SVG**：固定整数 `viewBox`（推荐宽 `640` / `680`）；双向边用相反二次贝塞尔控制点分离；边标签加 `.g-svg-edge-label`；时序消息按等距行 `y = 100 + i * 54`。
2. **HTML 模拟器**：用 CSS Grid / Flexbox 排布槽位与轨道，`@container (max-width: 520px)` 适配窄屏；动画优先 `transform` / `left` / `opacity`。
3. **严禁外联与文字墙**：无任何 CDN 或外部图片；不放长句说明段落或双栏文字对照表。
