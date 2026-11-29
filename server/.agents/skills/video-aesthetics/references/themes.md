# 主题 Token 与舞台模板

四套主题的颜色组合都已逐对计算过：`--ink`、`--ink-2`、`--ink-3`、`--focus`、`--ok`、`--bad` 放在 `--ground`、`--surface`、`--raised` 上对比度均 ≥ 4.5:1；`--ink` 放在 18% 语义淡底上 ≥ 9:1。不要改动单个色值，要换就整套换。

每套主题都包含：一条中性色阶、三种文字角色、一个焦点色、两个语义色、字体分工，以及这套主题特有的**材质处理**。

---

## `slate`：讲台粉笔板

适用：排序、查找、图论、动态规划、数学推导、密码学。

```css
:root {
  --ground: #131719;
  --surface: #1a1f22;
  --raised: #232a2e;
  --line: rgba(236, 238, 234, 0.18);
  --ink: #eceeea;
  --ink-2: #b2b9b5;
  --ink-3: #8e9692;
  --focus: #f2c94c;          /* 粉笔黄：指针、当前元素、当前路径 */
  --on-focus: #131719;       /* 焦点色实底上的文字 */
  --ok: #6fcf97;             /* 粉笔绿：有序、命中、成立 */
  --bad: #f28b7d;            /* 粉笔红：冲突、越界、淘汰 */
  --focus-wash: #413e2a;
  --ok-wash: #293f37;
  --bad-wash: #413232;
  --lift-shadow: 0 16px 32px rgba(0, 0, 0, 0.35);
  --font-text: "PingFang SC", sans-serif;
  --font-mono: "IBM Plex Mono", monospace;
  --font-figure: "IBM Plex Mono", monospace;
}
```

材质：格子和节点是 `--surface` 底加 2px `--line` 框，圆角 8；数值用 48px 等宽 500。图的边是 3px `--ink-3` 直线，当前遍历的边换成 4px `--focus`。不做粉笔纹理滤镜，“粉笔感”来自黄、绿、红三种粉笔色本身。

---

## `paper`：教材纸页

适用：系统架构、操作系统、编译原理、设计模式、概念对比。

```css
:root {
  --ground: #f5f1e8;
  --surface: #fcfaf5;
  --raised: #ebe4d6;
  --line: rgba(31, 27, 22, 0.18);
  --ink: #1f1b16;
  --ink-2: #544b40;
  --ink-3: #6b6256;
  --focus: #1f4e9c;          /* 印刷蓝：教材的第二印色 */
  --on-focus: #ffffff;
  --ok: #2e6b3c;
  --bad: #b0362a;            /* 红笔：批改错误 */
  --focus-wash: #d4dbe5;
  --ok-wash: #d7e0d4;
  --bad-wash: #eed7d0;
  --object-shadow: 0 2px 4px rgba(31, 27, 22, 0.06);
  --lift-shadow: 0 16px 32px rgba(31, 27, 22, 0.12);
  --font-text: "PingFang SC", sans-serif;
  --font-mono: "IBM Plex Mono", monospace;
  --font-figure: "EB Garamond", "PingFang SC", serif;
}
```

材质：对象像教材插图，`--surface` 底加 2px `--ink-2` 线框，圆角 8–16；分层架构用等宽横条堆叠，层名左对齐。错误用**红笔批改**：4px `--bad` 删除线用 `strokeDashoffset` 画过错误项，旁边以 32px `--bad` 写出更正。舞台底部（y≈780，仍在舞台内）可放一行图号，如 `图 3  进程状态转换`，28px `--ink-3`。大号数字与英文标题用 `--font-figure`。

---

## `blueprint`：协议图纸

适用：TCP/HTTP/QUIC、内存与寄存器布局、CPU 流水线、分布式通信。

```css
:root {
  --ground: #0d1320;
  --surface: #131b2b;
  --raised: #1b2538;
  --line: rgba(220, 232, 255, 0.18);
  --ink: #edf1f7;
  --ink-2: #aab4c5;
  --ink-3: #8792a7;
  --focus: #5ccbe6;          /* 制图青 */
  --on-focus: #0d1320;
  --ok: #6fd39a;
  --bad: #f39c6e;            /* 工程警示橙 */
  --focus-wash: #203b4d;
  --ok-wash: #243c3f;
  --bad-wash: #3b3237;
  --grid-minor: rgba(92, 203, 230, 0.10);
  --grid-major: rgba(92, 203, 230, 0.16);
  --lift-shadow: 0 16px 32px rgba(0, 0, 0, 0.35);
  --font-text: "PingFang SC", sans-serif;
  --font-mono: "Space Mono", monospace;
  --font-figure: "Space Mono", monospace;
}
```

材质：唯一铺网格的主题，网格就是图纸本身。报文画成 **RFC 位域图**：每行 32 位，每位 40px（整行 1280px），顶部一行 28px `--ink-3` 位偏移 `0 8 16 24 31`；字段为 2px `--line` 方框，圆角 4，字段名 28px `--ink-2`，字段值 36px `--ink`。内存是竖排条带，左侧等宽地址 `0x7ffe…`。数据包在两台主机间沿水平泳道匀速移动（`ease: "none"`），不同报文使用不同泳道。

网格（放在背景层，标 `data-layout-ignore`）：

```html
<svg class="grid" width="1920" height="1080" aria-hidden="true">
  <defs>
    <pattern id="grid-minor" width="48" height="48" patternUnits="userSpaceOnUse">
      <path d="M 48 0 L 0 0 0 48" fill="none" stroke="var(--grid-minor)" stroke-width="1.5" />
    </pattern>
    <pattern id="grid-major" width="192" height="192" patternUnits="userSpaceOnUse">
      <rect width="192" height="192" fill="url(#grid-minor)" />
      <path d="M 192 0 L 0 0 0 192" fill="none" stroke="var(--grid-major)" stroke-width="2" />
    </pattern>
  </defs>
  <rect width="1920" height="1080" fill="url(#grid-major)" />
</svg>
```

---

## `glacier`：FrameForge 品牌白板

适用：编程入门、轻量步骤拆解、用户明确要求浅色清爽。

```css
:root {
  --ground: #ffffff;
  --surface: #f2f7f6;
  --raised: #e4eeeb;
  --line: rgba(18, 32, 30, 0.14);
  --ink: #12201e;
  --ink-2: #43514e;
  --ink-3: #5f6d6a;
  --focus: #0f766e;          /* 冰川绿 */
  --on-focus: #ffffff;
  --ok: #3f6b0a;
  --bad: #b42318;
  --focus-wash: #c9e0de;
  --ok-wash: #d2decc;
  --bad-wash: #e7d1ce;
  --object-shadow: 0 2px 4px rgba(18, 32, 30, 0.06), 0 8px 24px rgba(18, 32, 30, 0.06);
  --lift-shadow: 0 16px 32px rgba(18, 32, 30, 0.12);
  --font-text: "PingFang SC", sans-serif;
  --font-mono: "IBM Plex Mono", monospace;
  --font-figure: "IBM Plex Mono", monospace;
}
```

材质：对象卡片为 `--surface` 底、2px `--line` 框、圆角 16，带 `--object-shadow`；内部格子圆角 8（16 − 8 内边距）。代码片段放在 `--raised` 面板里，24px 内边距，32px 等宽，当前执行行用 `--focus-wash` 整行底色，执行指针停在行号左侧。

---

## 舞台模板

所有主题共用同一套骨架。只需替换 `:root` 中的 Token，并按需加入 `blueprint` 网格。坐标对应 `SKILL.md` 第 4 节的三条纵向带。

```html
<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <script src="https://cdn.jsdelivr.net/npm/gsap@3.14.2/dist/gsap.min.js"></script>
  <style>
    @font-face { font-family: "PingFang SC"; src: local("PingFang SC"); }
    :root { /* 粘贴所选主题的 Token */ }

    #root {
      position: relative;
      width: 1920px;
      height: 1080px;
      overflow: hidden;
      background: var(--ground);
      color: var(--ink);
      font-family: var(--font-text);
    }
    .bg { position: absolute; inset: 0; background: var(--ground); }

    /* 标题带 y 108–228 */
    .title-band {
      position: absolute;
      left: 192px;
      top: 108px;
      width: 1536px;
      height: 120px;
      display: flex;
      flex-direction: column;
      justify-content: flex-end;
      gap: 8px;
    }
    #scene-index {
      font: 400 28px/36px var(--font-mono);
      color: var(--ink-3);
      font-variant-numeric: tabular-nums;
    }
    #scene-title { margin: 0; font: 500 56px/68px var(--font-text); }

    /* 主舞台 y 260–820；只由 GSAP 控制 scale/x/y，CSS 不写 transform */
    #camera-rig {
      position: absolute;
      left: 0;
      top: 260px;
      width: 1920px;
      height: 560px;
      transform-origin: 50% 50%;
    }

    /* 字幕带 y 852–972 */
    .caption-band {
      position: absolute;
      left: 192px;
      top: 852px;
      width: 1536px;
      height: 120px;
      display: flex;
      align-items: center;
      justify-content: center;
    }
    #caption {
      margin: 0;
      max-width: 896px;
      font: 400 36px/52px var(--font-text);
      text-align: center;
    }

    /* 讲解对象的基础格子，三种状态 */
    .cell {
      position: absolute;
      width: 112px;
      height: 112px;
      display: flex;
      align-items: center;
      justify-content: center;
      border: 2px solid var(--line);
      border-radius: 8px;
      background: var(--surface);
      font: 500 48px/1 var(--font-mono);
      font-variant-numeric: tabular-nums;
    }
    .cell .index {
      position: absolute;
      top: 128px;
      font: 400 28px/36px var(--font-mono);
      color: var(--ink-3);
    }

    /* 执行指针：横向排列的对象用 down，纵向排列的用 right，一部片只选一种 */
    #pointer {
      position: absolute;
      left: 0;
      top: 0;
      width: 22px;
      height: 22px;
      background: var(--focus);
    }
    #pointer.down { clip-path: polygon(0 0, 100% 0, 50% 100%); }
    #pointer.right { clip-path: polygon(0 0, 100% 50%, 0 100%); }
  </style>
</head>
<body>
  <div id="root" data-composition-id="main" data-width="1920" data-height="1080"
       data-fps="30" data-duration="48">
    <div class="bg" data-layout-ignore></div>

    <header class="title-band">
      <div id="scene-index">01 / 06</div>
      <h1 id="scene-title">为什么需要排序</h1>
    </header>

    <div id="camera-rig">
      <!-- 唯一讲解对象：绝对定位、固定坐标 -->
      <div class="cell" id="c0" style="left: 592px; top: 224px;">5<span class="index">0</span></div>
      <div class="cell" id="c1" style="left: 728px; top: 224px;">2<span class="index">1</span></div>
      <!-- …… -->
      <div id="pointer" class="down"></div>
    </div>

    <div class="caption-band">
      <p id="caption">无序数组里找一个数，只能从头看到尾</p>
    </div>
  </div>
</body>
</html>
```

格子之间的间距是 24px（112 + 24 = 136 的步长）。指针坐标按“格子中心 x − 11、格子顶 y − 34”写成常量，见 `motion-cookbook.md` 配方 1。

焦点态、完成态和淡出不用切换 class，而是在时间轴上直接补间颜色属性，这样每一帧都可以独立渲染：

| 状态 | `backgroundColor` | `borderColor` | 数值 `color` |
| --- | --- | --- | --- |
| 中性 | `--surface` | `--line` | `--ink` |
| 焦点 | `--focus-wash` | `--focus` | `--ink` |
| 成立 / 冲突 | `--ok-wash` / `--bad-wash` | `--ok` / `--bad` | `--ink` |
| 已完成 | `--raised` | `--line` | `--ink-2` |

GSAP 不能直接补间 `var()`，需要在脚本开头读取一次 Token：`const css = getComputedStyle(document.documentElement); const FOCUS = css.getPropertyValue("--focus").trim();`，之后在 tween 中使用这些常量。
