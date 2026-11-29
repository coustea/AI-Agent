# GSAP + SVG 动效配方

所有配方共用以下约定：

- 整个文件只有一条 `const tl = gsap.timeline({ paused: true })`，全部 tween 添加完毕后注册 `window.__timelines["main"] = tl`（键名与 `data-composition-id` 一致）。
- 动画端点一律用 `tl.fromTo(...)`；同一选择器第二次起传 `immediateRender: false`。
- 第三个参数是**绝对时间（秒）**，由设计文档中“场景起点 + 场景内时间”算出，不用相对位置字符串串联。
- 颜色从 CSS Token 读成常量，因为 GSAP 不能补间 `var()`：

```js
const css = getComputedStyle(document.documentElement);
const T = {
  surface: css.getPropertyValue("--surface").trim(),
  raised: css.getPropertyValue("--raised").trim(),
  line: css.getPropertyValue("--line").trim(),
  ink: css.getPropertyValue("--ink").trim(),
  ink2: css.getPropertyValue("--ink-2").trim(),
  focus: css.getPropertyValue("--focus").trim(),
  focusWash: css.getPropertyValue("--focus-wash").trim(),
  ok: css.getPropertyValue("--ok").trim(),
  okWash: css.getPropertyValue("--ok-wash").trim(),
  bad: css.getPropertyValue("--bad").trim(),
  badWash: css.getPropertyValue("--bad-wash").trim(),
};
const tl = gsap.timeline({ paused: true });
```

---

## 配方 1：执行指针移动 + 焦点交接（签名动作）

指针一次补间移到新目标；落位 60ms 后新目标进入焦点态，上一个目标同时退回中性或完成态。指针坐标按“格子中心 x − 11、格子顶 y − 34”预先算成常量。

```js
// 格子 c0 位于 left 592 / top 224，c1 位于 left 728 / top 224，宽 112
const P0 = { x: 637, y: 190 };
const P1 = { x: 773, y: 190 };

// 首次出现：在 c0 上方淡入，不做位移
tl.fromTo("#pointer", { x: P0.x, y: P0.y, opacity: 0 },
  { x: P0.x, y: P0.y, opacity: 1, duration: 0.25, ease: "power2.out" }, 1.0);
tl.fromTo("#c0", { backgroundColor: T.surface, borderColor: T.line },
  { backgroundColor: T.focusWash, borderColor: T.focus, duration: 0.25, ease: "power2.out" }, 1.06);

// 移到 c1：指针 0.4s power3.inOut，c0 变为完成态，c1 进入焦点态
tl.fromTo("#pointer", { x: P0.x, y: P0.y },
  { x: P1.x, y: P1.y, duration: 0.4, ease: "power3.inOut", immediateRender: false }, 3.2);
tl.fromTo("#c0", { backgroundColor: T.focusWash, borderColor: T.focus, color: T.ink },
  { backgroundColor: T.raised, borderColor: T.line, color: T.ink2, duration: 0.25,
    ease: "power2.out", immediateRender: false }, 3.66);
tl.fromTo("#c1", { backgroundColor: T.surface, borderColor: T.line },
  { backgroundColor: T.focusWash, borderColor: T.focus, duration: 0.25, ease: "power2.out" }, 3.66);
```

---

## 配方 2：讲解对象逐部件生长

对象从最简单的正确形态开始，讲到哪个部件就让哪个部件出现。实体用长尾减速入场，标签稍后淡入并保持静止，**都不回弹**。

```js
// 数组 6 个格子依次出现：0.5s expo.out，间隔 0.06s
tl.fromTo(".cell", { opacity: 0, y: 16 },
  { opacity: 1, y: 0, duration: 0.5, stagger: 0.06, ease: "expo.out" }, 0.4);

// 下标标签在格子完成约 40% 时跟进，只改透明度
tl.fromTo(".cell .index", { opacity: 0 },
  { opacity: 1, duration: 0.3, stagger: 0.06, ease: "power2.out" }, 0.6);
```

---

## 配方 3：SVG 连线手绘

用于指针引线、链表 next、图的边、调用关系、报文路径。先按真实长度设置虚线，再从隐藏状态绘出。中性连线 3px `--ink-3`，当前路径 4px `--focus`。

```js
const edge = document.getElementById("edge-a-b");
const edgeLen = edge.getTotalLength();
edge.style.strokeDasharray = String(edgeLen);
edge.style.strokeDashoffset = String(edgeLen);

tl.fromTo(edge, { strokeDashoffset: edgeLen },
  { strokeDashoffset: 0, duration: 0.6, ease: "power2.inOut" }, 2.0);
```

箭头不要用 `marker-end`（线还没画完箭头就已出现）。把箭头单独画成一个 `<path>`，在连线画完时淡入（0.15s）。

---

## 配方 4：两个元素交换

先蓄力微缩，再沿上下错开的弧线交换位置，最后以轻回弹落进槽位。弧线错开可以避免两个格子中途文字重叠；交换期间两者都带 `--lift-shadow`，落位后撤掉。

```js
// 1. 蓄力 0.1s
tl.fromTo(["#c2", "#c4"], { scale: 1 },
  { scale: 0.94, duration: 0.1, ease: "power2.in" }, 6.0);

// 2. 弧线交换，间距 272px（两个格子步长）
tl.fromTo("#c2", { x: 0, y: 0, scale: 0.94 }, {
  keyframes: [
    { x: 136, y: -96, scale: 1.04, duration: 0.35, ease: "power2.out" },
    { x: 272, y: 0, scale: 1, duration: 0.4, ease: "back.out(1.2)" },
  ],
  immediateRender: false,
}, 6.1);
tl.fromTo("#c4", { x: 0, y: 0, scale: 0.94 }, {
  keyframes: [
    { x: -136, y: 96, scale: 1.04, duration: 0.35, ease: "power2.out" },
    { x: -272, y: 0, scale: 1, duration: 0.4, ease: "back.out(1.2)" },
  ],
  immediateRender: false,
}, 6.1);
```

交换后，DOM id 和视觉位置已经不一致，后续指针坐标要按交换后的位置计算。

---

## 配方 5：报文沿泳道匀速传输（`blueprint`）

数据在两台主机间的传输是匀速的，用 `ease: "none"`。每种报文走自己的水平泳道（y 相差 ≥ 96px），或等上一枚完全淡出后再出发。

```js
// SYN 走上泳道，从左主机外缘 x=520 到右主机外缘 x=1400
tl.fromTo("#pkt-syn", { x: 520, opacity: 0 },
  { x: 520, opacity: 1, duration: 0.2, ease: "power2.out" }, 4.0);
tl.fromTo("#pkt-syn", { x: 520 },
  { x: 1400, duration: 1.2, ease: "none", immediateRender: false }, 4.2);
tl.fromTo("#pkt-syn", { opacity: 1 },
  { opacity: 0, duration: 0.2, ease: "power3.in", immediateRender: false }, 5.5);
```

---

## 配方 6：同一文字槽换文案（字幕、标题、序号）

复用同一个 DOM 元素：模糊淡出 → 在透明空窗里 `tl.call()` 换字 → 模糊清晰。不加位移，字幕带的位置始终稳定。

```js
tl.fromTo("#caption", { opacity: 1, filter: "blur(0px)" },
  { opacity: 0, filter: "blur(8px)", duration: 0.2, ease: "power3.in", immediateRender: false }, 8.8);
tl.call(() => {
  document.getElementById("caption").textContent = "比较后发现 5 > 2，交换两者";
}, null, 9.05);
tl.fromTo("#caption", { opacity: 0, filter: "blur(8px)" },
  { opacity: 1, filter: "blur(0px)", duration: 0.2, ease: "expo.out", immediateRender: false }, 9.1);
```

`#scene-index`、`#scene-title` 换场时使用同样的写法；两者与字幕错开 0.06s，不要同时变化。

---

## 配方 7：逐词清晰的标题入场

用于封面标题和章节开场，与配方 6 交替使用，避免每个标题都以同一种方式出现。每个词写成静态 `<span class="w">`，不要用脚本拆分。

```html
<h1 id="cover-title"><span class="w">三次握手</span><span class="w">为什么</span><span class="w">不是两次</span></h1>
```

```js
tl.fromTo("#cover-title .w", { opacity: 0, filter: "blur(6px)" },
  { opacity: 1, filter: "blur(0px)", duration: 0.13, stagger: 0.067, ease: "power2.out" }, 0.3);
```

---

## 配方 8：红笔批改（`paper`）

把错误的推论划掉，再在旁边写出正确的结论，用于“反例/误解”场景。删除线是一条 4px `--bad` 的 SVG 线。

```js
const strike = document.getElementById("strike-1");
const strikeLen = strike.getTotalLength();
strike.style.strokeDasharray = String(strikeLen);
strike.style.strokeDashoffset = String(strikeLen);

tl.fromTo(strike, { strokeDashoffset: strikeLen },
  { strokeDashoffset: 0, duration: 0.35, ease: "power2.inOut" }, 12.0);
tl.fromTo("#wrong-claim", { color: T.ink },
  { color: T.ink2, duration: 0.25, ease: "power2.out" }, 12.2);
tl.fromTo("#fix-note", { opacity: 0, filter: "blur(6px)" },
  { opacity: 1, filter: "blur(0px)", duration: 0.2, ease: "expo.out" }, 12.45);
```

---

## 配方 9：一次推近，讲完拉回

每个场景最多一次。只推向正在讲解的细节；推近期间镜头静止，讲完拉回。推近后，焦点区域的上边缘不能越过 y=260（标题带下沿）。

```js
tl.fromTo("#camera-rig", { scale: 1, x: 0, y: 0 },
  { scale: 1.2, x: 180, y: 0, duration: 0.8, ease: "power2.inOut" }, 14.0);
tl.fromTo("#camera-rig", { scale: 1.2, x: 180, y: 0 },
  { scale: 1, x: 0, y: 0, duration: 0.7, ease: "power2.inOut", immediateRender: false }, 18.2);
```

---

## 配方 10：结果带入下一场景（carry across）

把场景末尾得到的结果（一个数、一个已排序的子数组、一个建立好的连接）缩小并移动到它在下一场景中的位置，同时让其余元素模糊淡出，下一场景围绕它搭建起来。这样两个场景之间不用切换画面。

```js
// 场景 2 的其余元素 0.3s 模糊淡出
tl.fromTo(".s2-rest", { opacity: 1, filter: "blur(0px)" },
  { opacity: 0, filter: "blur(12px)", duration: 0.3, ease: "power3.in", immediateRender: false }, 21.6);

// 结果从舞台中央移动到场景 3 的左上角槽位，缩小到 0.6
tl.fromTo("#s2-result", { x: 0, y: 0, scale: 1 },
  { x: -520, y: -140, scale: 0.6, duration: 0.65, ease: "power2.inOut", immediateRender: false }, 21.7);

// 场景 3 的对象在结果落位前 0.15s 开始生长（配方 2）
tl.fromTo(".s3-cell", { opacity: 0, y: 16 },
  { opacity: 1, y: 0, duration: 0.5, stagger: 0.06, ease: "expo.out" }, 22.2);
```

其他可选转场：对象放大成为下一场景的底（0.65s `power2.inOut`，圆角随之减小）、同一舞台模糊换内容（配方 6 的写法用于整组元素）。一部片选 3–4 种，不做整场景交叉淡化。

---

## 配方 11：数值平滑变化

序列号、计数、复杂度等数值变化时使用。数字元素必须设置 `font-variant-numeric: tabular-nums`，否则数字宽度变化会让文字抖动。

```js
const seqEl = document.getElementById("seq-value");
const seq = { value: 1000 };
tl.fromTo(seq, { value: 1000 }, {
  value: 1001,
  duration: 0.4,
  ease: "power2.out",
  onUpdate: () => {
    seqEl.textContent = String(Math.round(seq.value));
  },
}, 6.4);
```

---

## 配方 12：代码当前行高亮（`glacier` / `paper`）

当前执行行的底色条用 `clip-path` 从左向右擦出，执行指针同时移动到该行行号左侧（配方 1）。上一行的底色条直接淡出。

```js
tl.fromTo("#line-hl-3", { clipPath: "inset(0% 100% 0% 0%)" },
  { clipPath: "inset(0% 0% 0% 0%)", duration: 0.35, ease: "power4.out" }, 16.0);
tl.fromTo("#line-hl-2", { opacity: 1 },
  { opacity: 0, duration: 0.2, ease: "power3.in", immediateRender: false }, 16.0);
```
