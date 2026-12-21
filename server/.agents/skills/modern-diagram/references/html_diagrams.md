# 内联 HTML 生成式交互图解模板库 (HTML Diagrams)

本参考提供 6 类高审美、编辑级 ` ```html ` 片段模板（对标 Gemini Interactive Visuals / Canvas 质感）。
所有模板均直接复用宿主注入的 Mentorly 亮/暗语义变量与可选 `.g-*` 原子样式（`@layer mentorly-ui`），零外链、支持右侧 Canvas 分屏画布、容器响应式不溢框。

### 审美铁律（生成任何 HTML 图解前先核对）
1. **自然景深与呼吸感（严禁盒子套盒子）**：顶栏用 `<div class="g-header">`（衬线 `<h2 class="g-title">` + 一行 `<p class="g-subtitle">` + 右侧无边框 `.g-pill` 徽章），用**色调分层（`var(--surface)` / `var(--card)`）与柔和环境阴影（`var(--shadow-sm)`）**区隔层次，避免层层叠加 `1px solid var(--border)` 实线框。
2. **克制而有生命的交互**：步进推演配可点击进度节点 + SVG 流动连线（`.g-flow-line`）；参数探索配实时滑块 + 同步跳动的 KPI 数值与 SVG 曲线；多维分析配平滑 Tab 切换（`.g-tabs`）。
3. **语义色一致**：用 `--tone-blue-*` / `--tone-green-*` / `--accent-*` / `--chart-1..6` 表达角色与状态变化，禁止硬编码纯白背景或高饱和霓虹色。

---

## 1. 交互式协议 / 状态机单步推演（带进度轨道与流动箭头）

适用场景：TCP 三次握手、TLS 协商、HTTP 缓存、分布式共识（Raft/2PC）、状态机流转。

```html
<style>
  .stage { display: grid; grid-template-columns: minmax(0, 1fr) minmax(130px, 1.1fr) minmax(0, 1fr); align-items: center; gap: 14px; }
  @container (max-width: 560px) { .stage { grid-template-columns: 1fr; } .wire { padding: 4px 0; } }
  .endpoint { border-radius: 16px; border: 0; background: var(--surface); padding: 18px 16px; text-align: center; transition: all 220ms ease; }
  .endpoint.active { background: var(--card); box-shadow: var(--shadow-md), inset 0 0 0 1px color-mix(in oklab, var(--accent) 26%, transparent); }
  .endpoint.ready { background: var(--tone-green-bg); box-shadow: var(--shadow-xs); }
  .ep-role { font-size: 11px; letter-spacing: 0.04em; text-transform: uppercase; color: var(--muted); font-weight: 600; }
  .ep-name { font-family: var(--font-serif); font-size: 17px; font-weight: 600; color: var(--fg); margin: 2px 0 8px; }
  .ep-state { display: inline-block; font: 600 11.5px var(--font-mono); padding: 3px 10px; border-radius: 999px; background: var(--card); box-shadow: var(--shadow-xs); color: var(--fg); }
  .endpoint.active .ep-state { background: var(--accent-soft); box-shadow: none; color: var(--accent-fg); }
  .endpoint.ready .ep-state { background: var(--card); color: var(--tone-green-fg); }
  .wire { display: grid; gap: 8px; justify-items: center; }
  .pkt-chip { font: 600 12px var(--font-mono); padding: 6px 12px; border-radius: 999px; background: var(--accent-soft); color: var(--accent-fg); text-align: center; }
  .steps-dots { display: flex; gap: 6px; align-items: center; }
  .dot-btn { padding: 4px 10px; border-radius: 999px; font-size: 11.5px; border: 0; background: transparent; color: var(--muted); box-shadow: none; }
  .dot-btn.on { background: var(--card); color: var(--accent-fg); font-weight: 600; box-shadow: var(--shadow-xs); }
</style>
<div class="g-root">
  <div class="g-header">
    <div>
      <h2 class="g-title">TCP 三次握手状态流转演示</h2>
      <p class="g-subtitle">点击步骤或按钮观察双方序列号同步与状态跃迁</p>
    </div>
    <span class="g-pill" id="stepBadge">第 1 / 3 步</span>
  </div>

  <div class="stage">
    <div class="endpoint" id="clientCard">
      <div class="ep-role">主动发起方</div>
      <div class="ep-name">Client</div>
      <span class="ep-state" id="clientState">SYN_SENT</span>
    </div>
    <div class="wire">
      <div class="pkt-chip" id="pktLabel">SYN = 1, seq = x</div>
      <svg id="wireSvg" width="140" height="22" viewBox="0 0 140 22" aria-hidden="true"></svg>
    </div>
    <div class="endpoint" id="serverCard">
      <div class="ep-role">被动监听方</div>
      <div class="ep-name">Server</div>
      <span class="ep-state" id="serverState">LISTEN</span>
    </div>
  </div>

  <div class="g-note" id="note"></div>

  <div class="g-control-bar">
    <div class="steps-dots" id="dots"></div>
    <div style="display:flex;gap:8px;">
      <button class="g-btn" id="prevBtn">上一步</button>
      <button class="g-btn-primary" id="nextBtn">下一步握手</button>
      <button class="g-btn" id="resetBtn">重置</button>
    </div>
  </div>
</div>
<script>
  const steps = [
    { label: "1. SYN", client: "SYN_SENT", server: "LISTEN", pkt: "SYN = 1, seq = x", dir: "right", active: "client", ready: false, note: "客户端发起建连请求，随机生成初始序列号 x，发送 SYN 报文后进入 SYN_SENT 状态。" },
    { label: "2. SYN-ACK", client: "SYN_SENT", server: "SYN_RCVD", pkt: "SYN = 1, ACK = x+1, seq = y", dir: "left", active: "server", ready: false, note: "服务端收到 SYN 后分配半连接资源，确认 x+1 并携带自身初始序列号 y，进入 SYN_RCVD。" },
    { label: "3. ACK", client: "ESTABLISHED", server: "ESTABLISHED", pkt: "ACK = y+1, seq = x+1", dir: "right", active: "both", ready: true, note: "客户端确认 y+1 后率先建立连接；服务端收到该 ACK 即进入 ESTABLISHED，全双工传输就绪。" }
  ];
  let idx = 0;
  function arrowSvg(dir) {
    return dir === "right"
      ? `<line x1="8" y1="11" x2="124" y2="11" stroke="var(--accent)" stroke-width="2" class="g-flow-line"/><path d="M119 5l9 6-9 6" fill="none" stroke="var(--accent)" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>`
      : `<line x1="132" y1="11" x2="16" y2="11" stroke="var(--accent)" stroke-width="2" class="g-flow-line"/><path d="M21 5l-9 6 9 6" fill="none" stroke="var(--accent)" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>`;
  }
  function render() {
    const s = steps[idx];
    document.getElementById("stepBadge").textContent = `第 ${idx + 1} / ${steps.length} 步`;
    document.getElementById("clientState").textContent = s.client;
    document.getElementById("serverState").textContent = s.server;
    document.getElementById("pktLabel").textContent = s.pkt;
    document.getElementById("wireSvg").innerHTML = arrowSvg(s.dir);
    document.getElementById("note").textContent = s.note;
    document.getElementById("clientCard").className = "endpoint " + (s.ready ? "ready" : s.active === "client" ? "active" : "");
    document.getElementById("serverCard").className = "endpoint " + (s.ready ? "ready" : s.active === "server" ? "active" : "");
    document.getElementById("prevBtn").disabled = idx === 0;
    document.getElementById("nextBtn").disabled = idx === steps.length - 1;
    document.getElementById("dots").innerHTML = steps.map((st, i) =>
      `<button class="dot-btn ${i === idx ? "on" : ""}" data-i="${i}">${st.label}</button>`
    ).join("");
    document.querySelectorAll(".dot-btn").forEach((el) => {
      el.onclick = () => { idx = Number(el.dataset.i); render(); };
    });
  }
  document.getElementById("prevBtn").onclick = () => { if (idx > 0) { idx--; render(); } };
  document.getElementById("nextBtn").onclick = () => { if (idx < steps.length - 1) { idx++; render(); } };
  document.getElementById("resetBtn").onclick = () => { idx = 0; render(); };
  render();
</script>
```

---

## 2. 交互式参数实验室（滑块调参 + 实时 KPI + 动态 SVG 曲线）

适用场景：数学函数/概率分布、梯度下降学习率、物理阻尼振动、复利增长、拥塞控制窗口。

```html
<style>
  .sliders { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px; }
  .sl-item { display: grid; gap: 6px; font-size: 12px; color: var(--muted); }
  .sl-head { display: flex; justify-content: space-between; align-items: baseline; }
  .sl-head strong { font-family: var(--font-mono); color: var(--fg); font-variant-numeric: tabular-nums; }
  .chart-box { background: var(--card); border: 1px solid var(--border); border-radius: 14px; padding: 14px 16px 8px; }
</style>
<div class="g-root">
  <div class="g-header">
    <div>
      <h2 class="g-title">指数衰减与学习率收敛演示</h2>
      <p class="g-subtitle">拖动学习率 η，观察损失曲线从平稳收敛到震荡发散的临界点</p>
    </div>
    <span class="g-pill" id="regime">平稳收敛</span>
  </div>

  <div class="g-control-bar sliders">
    <label class="sl-item">
      <span class="sl-head"><span>学习率 η</span><strong id="lrVal">0.20</strong></span>
      <input id="lr" type="range" min="0.05" max="1.05" step="0.05" value="0.20" />
    </label>
    <label class="sl-item">
      <span class="sl-head"><span>迭代步数</span><strong id="stepsVal">16 步</strong></span>
      <input id="steps" type="range" min="8" max="24" step="2" value="16" />
    </label>
  </div>

  <div class="g-grid-3">
    <div class="g-kpi"><span class="g-kpi-label">初始误差 x₀</span><span class="g-kpi-value">1.000</span></div>
    <div class="g-kpi"><span class="g-kpi-label">末步误差 |xₙ|</span><span class="g-kpi-value" id="finalErr">0.000</span></div>
    <div class="g-kpi"><span class="g-kpi-label">收缩因子 |1 - 2η|</span><span class="g-kpi-value" id="factor">0.60</span></div>
  </div>

  <div class="chart-box">
    <svg id="plot" viewBox="0 0 560 200" width="100%" role="img" aria-label="梯度下降误差随迭代步数变化曲线"></svg>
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
    const reg = document.getElementById("regime");
    reg.textContent = Math.abs(r) >= 1 ? "震荡发散" : r < 0 ? "震荡收敛" : "单调收敛";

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

## 3. 分层架构与数据流图（CSS Grid + 语义分层）

适用场景：系统分层架构、微服务编排、RAG/Multi-Agent 管道、前后端交互链路。

```html
<style>
  .arch-row { display: grid; grid-template-columns: 1fr auto 1.2fr auto 1.3fr; align-items: center; gap: 10px; }
  @container (max-width: 600px) { .arch-row { grid-template-columns: 1fr; } .conn { transform: rotate(90deg); justify-self: center; } }
  .node { background: var(--card); border: 1px solid var(--border-strong); border-radius: 12px; padding: 12px 14px; box-shadow: var(--shadow-xs); }
  .node.accent { background: var(--accent-soft); border-color: var(--accent-border); border-top: 3px solid var(--accent); }
  .node.blue { background: var(--tone-blue-bg); border-color: var(--tone-blue-border); }
  .node.green { background: var(--tone-green-bg); border-color: var(--tone-green-border); }
  .node.purple { background: var(--tone-purple-bg); border-color: var(--tone-purple-border); }
  .n-title { font-size: 13px; font-weight: 600; color: var(--fg); margin-bottom: 4px; }
  .node.accent .n-title { color: var(--accent-fg); }
  .node.blue .n-title { color: var(--tone-blue-fg); }
  .node.green .n-title { color: var(--tone-green-fg); }
  .node.purple .n-title { color: var(--tone-purple-fg); }
  .n-desc { font-size: 11.5px; color: var(--muted); line-height: 1.5; }
  .zone { background: var(--surface); border: 1px dashed var(--border-strong); border-radius: 14px; padding: 14px 12px 12px; position: relative; display: grid; gap: 8px; }
  .zone-tag { position: absolute; top: -10px; left: 12px; background: var(--card); border: 1px solid var(--border); border-radius: 999px; padding: 1px 9px; font-size: 10.5px; font-weight: 600; color: var(--fg); }
  .conn { display: flex; flex-direction: column; align-items: center; gap: 2px; color: var(--muted); font: 500 10px var(--font-mono); }
</style>
<div class="g-root">
  <div class="g-header">
    <div>
      <h2 class="g-title">实时流式推理与检索架构</h2>
      <p class="g-subtitle">请求经网关鉴权后进入编排与异步执行集群</p>
    </div>
  </div>
  <div class="arch-row">
    <div class="node">
      <div class="n-title">Web / 移动终端</div>
      <div class="n-desc">发起会话并增量渲染 SSE 事件流</div>
    </div>
    <div class="conn">
      <span>HTTPS</span>
      <svg width="34" height="12" viewBox="0 0 34 12"><path d="M1 6h28M24 2l5 4-5 4" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>
    </div>
    <div class="node accent">
      <div class="n-title">API 网关与流式调度</div>
      <div class="n-desc">• JWT 鉴权与限流<br>• 会话锁保护与 SSE 推送</div>
    </div>
    <div class="conn">
      <span>gRPC</span>
      <svg width="34" height="12" viewBox="0 0 34 12"><path d="M1 6h28M24 2l5 4-5 4" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>
    </div>
    <div class="zone">
      <span class="zone-tag">核心服务集群</span>
      <div class="node purple">
        <div class="n-title">推理与编排服务</div>
        <div class="n-desc">上下文预算控制与工具路由</div>
      </div>
      <div class="node green">
        <div class="n-title">异步任务 Worker</div>
        <div class="n-desc">独立执行产物构建与验证</div>
      </div>
    </div>
  </div>
  <div class="g-grid-2">
    <div class="node blue">
      <div class="n-title">关系型数据库 (MySQL)</div>
      <div class="n-desc">消息块、运行事件与长期学习画像持久化</div>
    </div>
    <div class="node" style="background:var(--tone-amber-bg);border-color:var(--tone-amber-border);">
      <div class="n-title" style="color:var(--tone-amber-fg);">向量知识库 (ChromaDB)</div>
      <div class="n-desc">文档切片嵌入与余弦相似度检索，附带来源出处</div>
    </div>
  </div>
</div>
```

---

## 4. A vs B 概念对比 & 维度对齐表

适用场景：方案对比、协议优劣、重构前后演进（逐行维度严格对齐，绝无文字重叠）。

```html
<style>
  .cmp { display: grid; grid-template-columns: 1fr auto 1fr; gap: 14px; align-items: stretch; }
  @container (max-width: 560px) { .cmp { grid-template-columns: 1fr; } .vs-col { display: none; } }
  .col { border-radius: 14px; padding: 16px; display: grid; gap: 8px; align-content: start; border: 1px solid var(--border); background: var(--surface); }
  .col.focus { background: var(--accent-soft); border-color: var(--accent-border); }
  .col h3 { margin: 2px 0 4px; font-family: var(--font-serif); font-size: 16px; color: var(--fg); }
  .col.focus h3 { color: var(--accent-fg); }
  .item { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px; }
  .item b { display: block; font-size: 12.5px; color: var(--fg); margin-bottom: 2px; }
  .item span { font-size: 11.5px; color: var(--muted); }
  .vs-col { display: flex; align-items: center; justify-content: center; position: relative; }
  .vs-col::before { content: ""; position: absolute; inset-block: 10px; width: 1px; border-left: 1px dashed var(--border-strong); }
  .vs { position: relative; width: 32px; height: 32px; border-radius: 999px; display: grid; place-items: center; background: var(--card); border: 1px solid var(--accent-border); font: 700 11px var(--font-mono); color: var(--accent); box-shadow: var(--shadow-xs); }
</style>
<div class="g-root">
  <div class="g-header">
    <h2 class="g-title">短轮询 vs SSE 流式推送对比</h2>
  </div>
  <div class="cmp">
    <div class="col">
      <span class="g-pill" style="background:var(--card);border-color:var(--border-strong);color:var(--muted);">方案 A · 短轮询</span>
      <h3>定时短轮询 (Polling)</h3>
      <div class="item"><b>连接开销：高</b><span>固定间隔反复建连，大量空响应消耗带宽</span></div>
      <div class="item"><b>实时性：受限于轮询周期</b><span>周期越短，服务端 QPS 压力呈倍数放大</span></div>
      <div class="item"><b>适用场景</b><span>低频状态检查、极简无状态查询接口</span></div>
    </div>
    <div class="vs-col"><span class="vs">VS</span></div>
    <div class="col focus">
      <span class="g-pill">方案 B · 推荐</span>
      <h3>Server-Sent Events (SSE)</h3>
      <div class="item"><b>连接开销：极低</b><span>单次 HTTP 长连接按事件帧增量推送</span></div>
      <div class="item"><b>实时性：毫秒级直达</b><span>原生支持断线重连与 Last-Event-ID 续传</span></div>
      <div class="item"><b>适用场景</b><span>AI 流式输出、实时构建日志与任务进度</span></div>
    </div>
  </div>
</div>
```

---

## 5. 协议 32-bit 位标尺（CSS Grid 零手算像素）

适用场景：TCP/IP/HTTP2/自定义二进制协议首部。用 `grid-template-columns: repeat(32, 1fr)` 让字段宽度直接对应真实 bit 数。

```html
<style>
  .pkt { display: grid; gap: 6px; }
  .ruler { display: flex; justify-content: space-between; font: 500 10.5px var(--font-mono); color: var(--muted); padding: 0 2px 5px; border-bottom: 1px dashed var(--border-strong); }
  .bit-row { display: grid; grid-template-columns: repeat(32, minmax(0, 1fr)); gap: 5px; }
  .field { border-radius: 8px; padding: 8px 6px; text-align: center; border: 1px solid var(--border-strong); background: var(--card); display: flex; flex-direction: column; justify-content: center; min-height: 48px; }
  .field b { font-size: 12px; color: var(--fg); line-height: 1.25; }
  .field small { font: 400 10px var(--font-mono); color: var(--muted); margin-top: 2px; }
  .f-blue { background: var(--tone-blue-bg); border-color: var(--tone-blue-border); } .f-blue b { color: var(--tone-blue-fg); }
  .f-green { background: var(--tone-green-bg); border-color: var(--tone-green-border); } .f-green b { color: var(--tone-green-fg); }
  .f-amber { background: var(--tone-amber-bg); border-color: var(--tone-amber-border); } .f-amber b { color: var(--tone-amber-fg); }
  .f-accent { background: var(--accent-soft); border-color: var(--accent-border); } .f-accent b { color: var(--accent-fg); }
  .f-purple { background: var(--tone-purple-bg); border-color: var(--tone-purple-border); } .f-purple b { color: var(--tone-purple-fg); }
</style>
<div class="g-root">
  <div class="g-header">
    <h2 class="g-title">TCP 首部 32-bit 位结构</h2>
    <span class="g-pill">最小 20 Bytes</span>
  </div>
  <div class="pkt">
    <div class="ruler"><span>0</span><span>4</span><span>8</span><span>15 | 16</span><span>24</span><span>31</span></div>
    <div class="bit-row">
      <div class="field f-blue" style="grid-column: span 16;"><b>源端口 (Source Port)</b><small>16 bits</small></div>
      <div class="field f-blue" style="grid-column: span 16;"><b>目的端口 (Destination Port)</b><small>16 bits</small></div>
    </div>
    <div class="bit-row">
      <div class="field f-green" style="grid-column: span 32;"><b>序号 (Sequence Number)</b><small>32 bits · 本段数据首字节偏移</small></div>
    </div>
    <div class="bit-row">
      <div class="field f-amber" style="grid-column: span 32;"><b>确认号 (Acknowledgment Number)</b><small>32 bits · 期望收到的下一字节序号</small></div>
    </div>
    <div class="bit-row">
      <div class="field" style="grid-column: span 4;"><b>偏移</b><small>4b</small></div>
      <div class="field" style="grid-column: span 6; background:var(--surface);"><b>保留</b><small>6b</small></div>
      <div class="field f-accent" style="grid-column: span 6;"><b>标志位</b><small>SYN/ACK</small></div>
      <div class="field f-purple" style="grid-column: span 16;"><b>窗口大小 (Window Size)</b><small>16 bits · 流量控制</small></div>
    </div>
  </div>
</div>
```

---

## 6. 真实数值图表（内联 CSS / SVG + `--chart-1..6`）

适用场景：用户提供了数据表、工具读到数据点，或题目给出了明确数值。**没有真实数据时不要编造图表数值**；估算值必须标明“估算”和口径。

### 先选图，再画图

| 数据任务 | 选择 | 避免 |
| :--- | :--- | :--- |
| 比较若干类别的数值 | 横向条形图（长标签）或纵向柱状图 | 3D 柱、倾斜文字 |
| 展示随时间变化的趋势 | 折线图；时间刻度等距，纵轴标明单位 | 无刻度、截断纵轴不说明 |
| 展示少量类别占整体的比例 | 不超过 5～6 项的环形图；直接标百分比 | 用面积或颜色深浅比较精确数值 |
| 观察两个连续变量的关系 | 散点图，说明横纵轴变量与单位 | 用折线连接无序类别 |

### 实现约束
- 图表用 ` ```html ` 输出，配色优先使用 `--chart-1` ~ `--chart-6` 与 `--border` / `--muted`，自动适配暗亮双主题。
- SVG 必须写 `viewBox` 与 `width="100%"`；数据数字加 `font-variant-numeric: tabular-nums`；刻度与标注精度服从原始数据；纵轴不从零开始时必须在标题或轴旁写明。
- 不引第三方图表库、不加载外链；数据来自用户输入或已验证资料时，在图下用 `<figcaption>` 注明来源。

```html
<style>
  .bars { display: grid; gap: 11px; background: var(--surface); border: 1px solid var(--border); border-radius: 14px; padding: 16px; }
  .bar-row { display: grid; grid-template-columns: 7.5rem minmax(0, 1fr) 4.5rem; align-items: center; gap: 12px; font-size: 12.5px; }
  .bar-label { color: var(--fg); font-weight: 500; overflow-wrap: anywhere; }
  .bar-track { height: 14px; border-radius: 999px; background: var(--card); border: 1px solid var(--border); overflow: hidden; }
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
  <figcaption class="chart-caption">数据来源：用户提供的基准测试结果（线性刻度，零基线）</figcaption>
</figure>
```
