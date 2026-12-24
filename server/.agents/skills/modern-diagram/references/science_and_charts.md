# 数学函数、动态动画与真实数据图表模板库 (Science, Animation & Charts)

本参考覆盖 **数学函数曲线与滑块实验室、物理/算法/数据结构动态动画、真实数据图表（条形/折线/环形/散点）** 以及 **独立 `/output/*.html` 导出规范**。全部使用标准 ` ```html ` + 内嵌 `<svg>`/`<canvas>` + 原生 JS，全面适配亮/暗双主题且零外联。

---

## 1. 数学函数图像与实时参数实验室（滑块 + KPI + 动态 SVG 曲线）

适用场景：函数图像（正弦/指数/对数/正态分布）、导数切线、定积分面积近似、梯度下降收敛性、阻尼振动。内嵌 `<svg>` 直接引用 `var(--accent)` / `var(--chart-*)` / `var(--border)`，无需硬编码配色，自动跟随站点暗黑模式。

```html
<style>
  .sliders { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px; width: 100%; }
  .sl-item { display: grid; gap: 6px; font-size: 12px; color: var(--muted); }
  .sl-head { display: flex; justify-content: space-between; align-items: baseline; }
  .sl-head strong { font-family: var(--font-mono); color: var(--fg); font-variant-numeric: tabular-nums; }
</style>
<div class="g-root">
  <div class="g-header">
    <h2 class="g-title">指数衰减与学习率收敛</h2>
    <span class="g-pill" id="regime">单调收敛</span>
  </div>

  <div class="g-toolbar sliders">
    <label class="sl-item">
      <span class="sl-head"><span>学习率 η</span><strong id="lrVal">0.20</strong></span>
      <input id="lr" type="range" min="0.05" max="1.05" step="0.05" value="0.20" />
    </label>
    <label class="sl-item">
      <span class="sl-head"><span>迭代步数</span><strong id="stepsVal">16 步</strong></span>
      <input id="steps" type="range" min="8" max="24" step="2" value="16" />
    </label>
  </div>

  <div class="g-kpi-strip">
    <div class="g-kpi"><span class="g-kpi-label">初始误差 x₀</span><span class="g-kpi-value">1.000</span></div>
    <div class="g-kpi"><span class="g-kpi-label">末步误差 |xₙ|</span><span class="g-kpi-value" id="finalErr">0.000</span></div>
    <div class="g-kpi"><span class="g-kpi-label">收缩因子 |1 - 2η|</span><span class="g-kpi-value" id="factor">0.60</span></div>
  </div>

  <div class="g-stage">
    <svg id="plot" viewBox="0 0 560 200" width="100%" role="img" aria-label="误差随迭代步数变化函数曲线"></svg>
  </div>
</div>
<script>
  const lrEl = document.getElementById("lr");
  const stEl = document.getElementById("steps");
  function render() {
    const lr = Number(lrEl.value);
    const n = Number(stEl.value);
    const r = 1 - 2 * lr;
    document.getElementById("lrVal").textContent = lr.toFixed(2);
    document.getElementById("stepsVal").textContent = `${n} 步`;
    document.getElementById("factor").textContent = Math.abs(r).toFixed(2);
    const pts = [];
    for (let k = 0; k <= n; k++) pts.push({ k, y: Math.pow(r, k) });
    const finalY = Math.abs(pts[pts.length - 1].y);
    document.getElementById("finalErr").textContent = finalY > 99 ? "> 99" : finalY.toFixed(3);
    document.getElementById("regime").textContent = Math.abs(r) >= 1 ? "震荡发散" : r < 0 ? "震荡收敛" : "单调收敛";

    const maxAbs = Math.max(1.1, ...pts.map((p) => Math.min(2.2, Math.abs(p.y))));
    const sx = (k) => 46 + (k / n) * 492;
    const sy = (v) => 100 - (Math.max(-maxAbs, Math.min(maxAbs, v)) / maxAbs) * 76;
    const poly = pts.map((p) => `${sx(p.k).toFixed(1)},${sy(p.y).toFixed(1)}`).join(" ");
    const color = Math.abs(r) >= 1 ? "var(--error)" : "var(--chart-1)";
    document.getElementById("plot").innerHTML = `
      <line x1="46" y1="24" x2="538" y2="24" stroke="var(--border)" stroke-dasharray="3 3"/>
      <line x1="46" y1="100" x2="538" y2="100" stroke="var(--border-strong)"/>
      <line x1="46" y1="176" x2="538" y2="176" stroke="var(--border)" stroke-dasharray="3 3"/>
      <text x="38" y="28" text-anchor="end" font-size="10.5" fill="var(--muted)">+${maxAbs.toFixed(1)}</text>
      <text x="38" y="104" text-anchor="end" font-size="10.5" fill="var(--muted)">0</text>
      <text x="38" y="180" text-anchor="end" font-size="10.5" fill="var(--muted)">-${maxAbs.toFixed(1)}</text>
      <polyline points="${poly}" fill="none" stroke="${color}" stroke-width="2.4" stroke-linejoin="round" stroke-linecap="round"/>
      ${pts.map((p) => `<circle cx="${sx(p.k).toFixed(1)}" cy="${sy(p.y).toFixed(1)}" r="3.4" fill="${color}"/>`).join("")}
    `;
  }
  lrEl.oninput = render;
  stEl.oninput = render;
  render();
</script>
```

---

## 2. 物理 / 算法 / 数据结构交互动画（播放暂停 + 主题重绘）

适用场景：简谐振动与波形传播、排序/二分查找/BFS 步进动画、链表指针插入断链动画、Transformer Attention 权重流。

实现要点：
- **优先使用 SVG DOM + CSS `transition` / `requestAnimationFrame`**：平滑流畅、缩放清晰，且直接使用 `var(--...)` 自动响应暗亮主题。
- **若使用 `<canvas>`**：通过 `getComputedStyle(document.documentElement)` 读取 CSS 变量，并注册 `window.addEventListener("themechange", draw)` 确保切换暗黑模式即时重绘。
- **提供「播放 / 暂停」与「单步 / 重置」控制条**：避免无限空转占用 CPU，同时方便学习者定格观察关键帧。

```html
<div class="g-root">
  <div class="g-header">
    <h2 class="g-title">行波传播与质点简谐振动</h2>
    <span class="g-pill" id="phaseTag">φ = 0.00 rad</span>
  </div>

  <div class="g-stage">
    <svg id="waveSvg" viewBox="0 0 560 170" width="100%" role="img" aria-label="正弦行波与质点振动动画"></svg>
  </div>

  <div class="g-toolbar">
    <label style="display:flex;align-items:center;gap:10px;font-size:12px;color:var(--muted);">
      <span>角频率 ω</span>
      <input id="speed" type="range" min="0.5" max="2.5" step="0.25" value="1.25" />
    </label>
    <div style="display:flex;gap:8px;">
      <button class="g-btn-primary" id="toggleBtn">暂停动画</button>
      <button class="g-btn" id="resetBtn">归零</button>
    </div>
  </div>
</div>
<script>
  let phase = 0, running = true, last = performance.now();
  const svg = document.getElementById("waveSvg");
  const speedEl = document.getElementById("speed");
  const toggleBtn = document.getElementById("toggleBtn");

  function draw() {
    const pts = [];
    for (let x = 28; x <= 532; x += 6) {
      const y = 85 - Math.sin((x - 28) * 0.025 - phase) * 52;
      pts.push(`${x},${y.toFixed(1)}`);
    }
    const px = 220;
    const py = 85 - Math.sin((px - 28) * 0.025 - phase) * 52;
    document.getElementById("phaseTag").textContent = `φ = ${(phase % (Math.PI * 2)).toFixed(2)} rad`;
    svg.innerHTML = `
      <line x1="28" y1="85" x2="532" y2="85" stroke="var(--border-strong)" stroke-dasharray="4 4"/>
      <line x1="${px}" y1="24" x2="${px}" y2="146" stroke="var(--border)" stroke-dasharray="3 3"/>
      <polyline points="${pts.join(" ")}" fill="none" stroke="var(--chart-2)" stroke-width="2.5" stroke-linecap="round"/>
      <circle cx="${px}" cy="${py.toFixed(1)}" r="6.5" fill="var(--accent)"/>
      <text x="${px + 12}" y="${(py - 8).toFixed(1)}" font-size="11" font-weight="600" fill="var(--accent-fg)">追踪质点 P</text>
    `;
  }
  function tick(now) {
    const dt = Math.min(0.05, (now - last) / 1000);
    last = now;
    if (running) {
      phase += dt * Number(speedEl.value) * 2.2;
      draw();
    }
    requestAnimationFrame(tick);
  }
  toggleBtn.onclick = () => { running = !running; toggleBtn.textContent = running ? "暂停动画" : "继续播放"; };
  document.getElementById("resetBtn").onclick = () => { phase = 0; draw(); };
  draw();
  requestAnimationFrame(tick);
</script>
```

---

## 3. 真实数值图表（内联 CSS / SVG + `--chart-1..6`）

适用场景：用户提供了真实数据表、工具读到指标或题目给定数值。**无真实数据时不要编造数字**；估算值须注明口径。

| 数据任务 | 推荐图表 | 避免 |
| :--- | :--- | :--- |
| 比较若干类别数值 | 横向条形图（长标签）或纵向柱状图 | 3D 柱、倾斜标签 |
| 展示随时间变化趋势 | SVG 折线图（等距刻度、标明单位） | 无刻度、隐瞒截断纵轴 |
| 展示少量占比构成 | ≤ 6 项环形图（`stroke-dasharray`）直接标百分比 | 用面积/明暗比较精确值 |
| 观察双连续变量关系 | SVG 散点图（说明横纵轴变量与单位） | 用折线连无序类别 |

```html
<style>
  .bars { display: grid; gap: 11px; background: var(--surface); border-radius: 14px; padding: 16px; }
  .bar-row { display: grid; grid-template-columns: 7.5rem minmax(0, 1fr) 4.5rem; align-items: center; gap: 12px; font-size: 12.5px; }
  .bar-label { color: var(--fg); font-weight: 500; overflow-wrap: anywhere; }
  .bar-track { height: 14px; border-radius: 999px; background: var(--card); overflow: hidden; box-shadow: inset 0 1px 2px rgba(0, 0, 0, 0.06); }
  .bar-fill { height: 100%; border-radius: inherit; background: var(--chart-1); }
  .bar-value { font-family: var(--font-mono); font-variant-numeric: tabular-nums; text-align: right; color: var(--muted); }
  .chart-caption { margin: 0; font-size: 11.5px; color: var(--muted); }
</style>
<figure class="g-root" style="margin:0;">
  <div class="g-header">
    <h2 class="g-title">各服务平均响应延迟对比</h2>
    <span class="g-pill">单位：ms · 零基线</span>
  </div>
  <div class="bars" role="img" aria-label="各服务平均响应时间：API 120 毫秒，搜索 260 毫秒，推理 480 毫秒">
    <div class="bar-row"><span class="bar-label">API 网关</span><div class="bar-track"><div class="bar-fill" style="width:25%;background:var(--chart-2)"></div></div><span class="bar-value">120 ms</span></div>
    <div class="bar-row"><span class="bar-label">知识检索</span><div class="bar-track"><div class="bar-fill" style="width:54.2%;background:var(--chart-3)"></div></div><span class="bar-value">260 ms</span></div>
    <div class="bar-row"><span class="bar-label">模型推理</span><div class="bar-track"><div class="bar-fill" style="width:100%;background:var(--chart-1)"></div></div><span class="bar-value">480 ms</span></div>
  </div>
  <figcaption class="chart-caption">数据来源：基准测试结果（线性刻度，零基线）</figcaption>
</figure>
```

---

## 4. 独立文件导出（写入 `/output/*.html`）

常规随文图解直接内联输出，不落盘。需要导出独立网页或体量庞大的多面板专题模拟器时，**默认直接写入 `/output/<语义文件名>.html`**（无需用户额外声明路径）：
- 保持单文件零外联（内联 `<style>` + 原生 `<script>` + 内嵌 SVG/Canvas）。
- 同样直接使用 `var(--bg, #FAF9F5)`、`var(--card, #FFFFFF)`、`var(--fg, #141413)`、`var(--accent, #C15F3C)`，确保工作区预览（自动注入主题变量）与本地浏览器直接打开时都呈现一致的编辑级质感。
