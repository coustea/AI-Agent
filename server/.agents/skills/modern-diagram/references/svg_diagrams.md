# SVG 矢量几何交互图解模板库 (Visual-First Diagrams)

所有模板严格遵循 **图形面积 ≥ 75%、零文字墙、零文字列表、零绝对定位重叠**：用确定的 `viewBox` 坐标、`paint-order: stroke` 边标注光晕（`.g-svg-edge-label`）、`<defs><marker>` 矢量箭头与语义 CSS 变量（自动兼容亮/暗双主题）把抽象机制直接**画出来**。

> 详细解释、长句原理与纯文字对比表，**一律放在图解代码块外的 Markdown 正文或表格中**，不要塞进 `<svg>` 或控制条里。

---

## 1. 矢量有限状态机（三角拓扑 + 贝塞尔弯弧 + 点击聚焦出边）

适用场景：Raft 选举状态机、TCP 连接状态、进程五态、Promise 生命周期、订单状态流转。

```html
<div class="g-root">
  <div class="g-header">
    <h2 class="g-title">Raft 选举状态机</h2>
    <span class="g-pill" id="smState">Follower</span>
  </div>
  <div class="g-stage">
    <svg viewBox="0 0 640 280" role="img" aria-label="Raft 三态选举状态机拓扑图">
      <defs>
        <marker id="arr" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse">
          <path d="M0 1.5L9 5L0 8.5Z" fill="var(--muted)"/>
        </marker>
        <marker id="arr-on" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse">
          <path d="M0 1.5L9 5L0 8.5Z" fill="var(--accent)"/>
        </marker>
      </defs>
      <!-- 初始入口 -->
      <circle cx="38" cy="186" r="6" fill="var(--fg)"/>
      <path d="M44 186 H82" stroke="var(--fg)" stroke-width="1.8" marker-end="url(#arr)"/>
      <!-- 有向弯弧（反向边经控制点错开，绝不重合） -->
      <g class="sm-edge" data-from="follower" stroke="var(--muted)" fill="none" stroke-width="1.8">
        <path d="M180 156 Q205 90 256 76" marker-end="url(#arr)"/>
        <text x="192" y="102" text-anchor="middle" class="g-svg-edge-label">超时 term++</text>
      </g>
      <g class="sm-edge" data-from="candidate" stroke="var(--muted)" fill="none" stroke-width="1.8">
        <path d="M276 104 Q248 164 218 174" marker-end="url(#arr)"/>
        <text x="262" y="152" text-anchor="middle" class="g-svg-edge-label">发现新 Leader</text>
      </g>
      <g class="sm-edge" data-from="candidate" stroke="var(--muted)" fill="none" stroke-width="1.8">
        <path d="M292 40 C272 2 368 2 348 40" marker-end="url(#arr)"/>
        <text x="320" y="16" text-anchor="middle" class="g-svg-edge-label">平票 term++</text>
      </g>
      <g class="sm-edge" data-from="candidate" stroke="var(--muted)" fill="none" stroke-width="1.8">
        <path d="M384 76 Q435 90 460 156" marker-end="url(#arr)"/>
        <text x="448" y="102" text-anchor="middle" class="g-svg-edge-label">票数 &gt; N/2</text>
      </g>
      <g class="sm-edge" data-from="leader" stroke="var(--muted)" fill="none" stroke-width="1.8">
        <path d="M424 206 Q320 264 218 206" marker-end="url(#arr)"/>
        <text x="320" y="246" text-anchor="middle" class="g-svg-edge-label">收到更高 term</text>
      </g>
      <!-- 状态节点（点击切换焦点） -->
      <g class="sm-node" data-id="follower" style="cursor:pointer" transform="translate(88,158)">
        <rect width="128" height="56" rx="14" fill="var(--tone-blue-bg)" stroke="var(--tone-blue-border)" stroke-width="1.8"/>
        <text x="64" y="27" text-anchor="middle" class="g-svg-label" style="fill:var(--tone-blue-fg)">Follower</text>
        <text x="64" y="44" text-anchor="middle" class="g-svg-sub">响应心跳</text>
      </g>
      <g class="sm-node" data-id="candidate" style="cursor:pointer" transform="translate(256,42)">
        <rect width="128" height="56" rx="14" fill="var(--tone-amber-bg)" stroke="var(--tone-amber-border)" stroke-width="1.8"/>
        <text x="64" y="27" text-anchor="middle" class="g-svg-label" style="fill:var(--tone-amber-fg)">Candidate</text>
        <text x="64" y="44" text-anchor="middle" class="g-svg-sub">RequestVote</text>
      </g>
      <g class="sm-node" data-id="leader" style="cursor:pointer" transform="translate(424,158)">
        <rect width="128" height="56" rx="14" fill="var(--tone-green-bg)" stroke="var(--tone-green-border)" stroke-width="1.8"/>
        <text x="64" y="27" text-anchor="middle" class="g-svg-label" style="fill:var(--tone-green-fg)">Leader</text>
        <text x="64" y="44" text-anchor="middle" class="g-svg-sub">心跳与写入</text>
      </g>
    </svg>
  </div>
  <div class="g-toolbar">
    <div class="g-tabs">
      <button type="button" class="g-tab active" data-pick="follower">Follower</button>
      <button type="button" class="g-tab" data-pick="candidate">Candidate</button>
      <button type="button" class="g-tab" data-pick="leader">Leader</button>
    </div>
    <span class="g-legend"><span class="g-legend-item"><span class="g-dot" style="background:var(--accent)"></span>当前出边</span></span>
  </div>
</div>
<script>
  let cur = "follower";
  function draw() {
    document.getElementById("smState").textContent = cur[0].toUpperCase() + cur.slice(1);
    document.querySelectorAll(".g-tab").forEach((b) => b.classList.toggle("active", b.dataset.pick === cur));
    document.querySelectorAll(".sm-node").forEach((n) => {
      const on = n.dataset.id === cur;
      const r = n.querySelector("rect");
      r.setAttribute("stroke-width", on ? "2.8" : "1.4");
      n.style.opacity = on ? "1" : "0.72";
    });
    document.querySelectorAll(".sm-edge").forEach((e) => {
      const on = e.dataset.from === cur;
      const p = e.querySelector("path");
      p.setAttribute("stroke", on ? "var(--accent)" : "var(--border-strong)");
      p.setAttribute("stroke-width", on ? "2.4" : "1.4");
      p.setAttribute("marker-end", on ? "url(#arr-on)" : "url(#arr)");
      p.classList.toggle("g-flow-line", on);
      e.querySelector("text").style.fill = on ? "var(--accent-fg)" : "var(--muted)";
      e.style.opacity = on ? "1" : "0.42";
    });
  }
  document.querySelectorAll(".sm-node").forEach((n) => n.addEventListener("click", () => { cur = n.dataset.id; draw(); }));
  document.querySelectorAll(".g-tab").forEach((b) => b.addEventListener("click", () => { cur = b.dataset.pick; draw(); }));
  draw();
</script>
```

---

## 2. 矢量跨角色时序生命线图（垂直虚线 + 水平箭头 + 数据包推进）

适用场景：TCP 三次握手、Raft 日志复制、TLS 协商、OAuth2 授权、RPC 调用链。**固定列坐标 `x` 与等距行坐标 `y`**，绝不重叠。

```html
<div class="g-root">
  <div class="g-header">
    <h2 class="g-title">TCP 三次握手时序</h2>
    <span class="g-pill" id="seqPill">Step 1 / 3</span>
  </div>
  <div class="g-stage">
    <svg id="seqSvg" viewBox="0 0 640 250" role="img" aria-label="TCP 三次握手生命线时序图"></svg>
  </div>
  <div class="g-toolbar">
    <div class="g-tabs" id="seqTabs"></div>
    <div style="display:flex;gap:6px;">
      <button type="button" class="g-btn" id="prevBtn">上一步</button>
      <button type="button" class="g-btn-primary" id="nextBtn">下一步</button>
    </div>
  </div>
</div>
<script>
  const actors = [
    { name: "Client", x: 140, fill: "var(--tone-blue-bg)", stroke: "var(--tone-blue-border)", fg: "var(--tone-blue-fg)" },
    { name: "Server", x: 500, fill: "var(--tone-green-bg)", stroke: "var(--tone-green-border)", fg: "var(--tone-green-fg)" }
  ];
  const steps = [
    { from: 0, to: 1, y: 100, label: "SYN=1, seq=x", st: ["SYN_SENT", "LISTEN"] },
    { from: 1, to: 0, y: 156, label: "SYN=1, ACK=1, seq=y, ack=x+1", st: ["SYN_SENT", "SYN_RCVD"] },
    { from: 0, to: 1, y: 212, label: "ACK=1, ack=y+1", st: ["ESTABLISHED", "ESTABLISHED"] }
  ];
  let idx = 0;
  function render() {
    const s = steps[idx];
    document.getElementById("seqPill").textContent = `Step ${idx + 1} / ${steps.length}`;
    const lines = actors.map((a, i) => `
      <line x1="${a.x}" y1="62" x2="${a.x}" y2="236" stroke="var(--border-strong)" stroke-width="1.6" stroke-dasharray="5 5"/>
      <rect x="${a.x - 66}" y="12" width="132" height="46" rx="12" fill="${a.fill}" stroke="${a.stroke}" stroke-width="1.6"/>
      <text x="${a.x}" y="31" text-anchor="middle" class="g-svg-label" style="fill:${a.fg}">${a.name}</text>
      <text x="${a.x}" y="49" text-anchor="middle" class="g-svg-code" style="fill:${a.fg}">${s.st[i]}</text>
    `).join("");
    const arrows = steps.map((st, i) => {
      const x1 = actors[st.from].x, x2 = actors[st.to].x;
      const mx = (x1 + x2) / 2;
      const on = i === idx, past = i < idx;
      const color = on ? "var(--accent)" : past ? "var(--tone-green-fg)" : "var(--border-strong)";
      const op = on ? 1 : past ? 0.65 : 0.35;
      return `<g opacity="${op}">
        <line x1="${x1}" y1="${st.y}" x2="${x2}" y2="${st.y}" stroke="${color}" stroke-width="${on ? 2.4 : 1.5}" ${on ? 'class="g-flow-line"' : ""} marker-end="url(#${on ? "sa-on" : "sa"})"/>
        <text x="${mx}" y="${st.y - 9}" text-anchor="middle" class="g-svg-edge-label" style="fill:${on ? "var(--accent-fg)" : "var(--fg)"}">${st.label}</text>
        ${on ? `<circle cx="${mx}" cy="${st.y}" r="4.5" fill="var(--accent)" class="g-pulse"/>` : ""}
      </g>`;
    }).join("");
    document.getElementById("seqSvg").innerHTML = `<defs>
      <marker id="sa" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto"><path d="M0 1.5L9 5L0 8.5Z" fill="var(--border-strong)"/></marker>
      <marker id="sa-on" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto"><path d="M0 1.5L9 5L0 8.5Z" fill="var(--accent)"/></marker>
    </defs>${lines}${arrows}`;
    document.getElementById("seqTabs").innerHTML = steps.map((_, i) =>
      `<button type="button" class="g-tab ${i === idx ? "active" : ""}" data-i="${i}">${i + 1}</button>`
    ).join("");
    document.querySelectorAll("#seqTabs .g-tab").forEach((b) => b.onclick = () => { idx = Number(b.dataset.i); render(); });
    document.getElementById("prevBtn").disabled = idx === 0;
    document.getElementById("nextBtn").disabled = idx === steps.length - 1;
  }
  document.getElementById("prevBtn").onclick = () => { if (idx > 0) { idx--; render(); } };
  document.getElementById("nextBtn").onclick = () => { if (idx < steps.length - 1) { idx++; render(); } };
  render();
</script>
```

---

## 3. 矢量架构与数据流拓扑图（分区框 + 紧凑节点 + 流动连线）

适用场景：微服务架构、RAG 管道、Multi-Agent 调度、网络拓扑。每个节点仅保留**图标/主词 + ≤ 6 字副标签**。

```html
<div class="g-root">
  <div class="g-header"><h2 class="g-title">RAG 检索与推理拓扑</h2></div>
  <div class="g-stage">
    <svg viewBox="0 0 680 230" role="img" aria-label="RAG 检索增强推理系统架构图">
      <defs>
        <marker id="ar" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto">
          <path d="M0 1.5L9 5L0 8.5Z" fill="var(--muted)"/>
        </marker>
      </defs>
      <!-- 分组域 -->
      <rect x="330" y="18" width="328" height="194" rx="16" fill="var(--card)" stroke="var(--border-strong)" stroke-width="1.3" stroke-dasharray="5 5"/>
      <text x="348" y="39" class="g-svg-sub">核心引擎</text>
      <!-- 节点 -->
      <rect x="20" y="88" width="106" height="54" rx="12" fill="var(--card)" stroke="var(--border-strong)" stroke-width="1.5"/>
      <text x="73" y="112" text-anchor="middle" class="g-svg-label">用户终端</text>
      <text x="73" y="128" text-anchor="middle" class="g-svg-sub">HTTP / SSE</text>

      <rect x="174" y="88" width="106" height="54" rx="12" fill="var(--accent-soft)" stroke="var(--accent-border)" stroke-width="1.6"/>
      <text x="227" y="112" text-anchor="middle" class="g-svg-label" style="fill:var(--accent-fg)">API 网关</text>
      <text x="227" y="128" text-anchor="middle" class="g-svg-sub">鉴权 · 限流</text>

      <rect x="356" y="54" width="120" height="54" rx="12" fill="var(--tone-purple-bg)" stroke="var(--tone-purple-border)" stroke-width="1.6"/>
      <text x="416" y="78" text-anchor="middle" class="g-svg-label" style="fill:var(--tone-purple-fg)">Agent 编排</text>
      <text x="416" y="94" text-anchor="middle" class="g-svg-sub">工具路由</text>

      <rect x="356" y="138" width="120" height="54" rx="12" fill="var(--tone-amber-bg)" stroke="var(--tone-amber-border)" stroke-width="1.6"/>
      <text x="416" y="162" text-anchor="middle" class="g-svg-label" style="fill:var(--tone-amber-fg)">向量索引</text>
      <text x="416" y="178" text-anchor="middle" class="g-svg-sub">ChromaDB</text>

      <rect x="520" y="54" width="116" height="54" rx="12" fill="var(--tone-green-bg)" stroke="var(--tone-green-border)" stroke-width="1.6"/>
      <text x="578" y="78" text-anchor="middle" class="g-svg-label" style="fill:var(--tone-green-fg)">LLM 推理</text>
      <text x="578" y="94" text-anchor="middle" class="g-svg-sub">流式输出</text>

      <rect x="520" y="138" width="116" height="54" rx="12" fill="var(--tone-blue-bg)" stroke="var(--tone-blue-border)" stroke-width="1.6"/>
      <text x="578" y="162" text-anchor="middle" class="g-svg-label" style="fill:var(--tone-blue-fg)">MySQL</text>
      <text x="578" y="178" text-anchor="middle" class="g-svg-sub">会话持久化</text>

      <!-- 流动连线 -->
      <path d="M126 115 H170" stroke="var(--accent)" stroke-width="1.9" class="g-flow-line" marker-end="url(#ar)"/>
      <text x="148" y="106" text-anchor="middle" class="g-svg-edge-label">请求</text>
      <path d="M280 105 C312 105 320 81 352 81" fill="none" stroke="var(--muted)" stroke-width="1.7" class="g-flow-line" marker-end="url(#ar)"/>
      <path d="M280 125 C312 125 320 165 352 165" fill="none" stroke="var(--muted)" stroke-width="1.7" marker-end="url(#ar)"/>
      <path d="M416 108 V134" stroke="var(--muted)" stroke-width="1.6" marker-end="url(#ar)"/>
      <text x="416" y="125" text-anchor="middle" class="g-svg-edge-label">Top-K</text>
      <path d="M476 81 H516" stroke="var(--accent)" stroke-width="1.9" class="g-flow-line" marker-end="url(#ar)"/>
      <path d="M476 165 H516" stroke="var(--muted)" stroke-width="1.6" marker-end="url(#ar)"/>
    </svg>
  </div>
</div>
```

---

## 4. 矢量数据结构 / 指针重连 & 协议 32-bit 位图

### A. 链表节点与指针弯弧（直观呈现断链/重连）
```html
<div class="g-root">
  <div class="g-header">
    <h2 class="g-title">单链表头插法指针变化</h2>
    <span class="g-pill" id="llPill">初始</span>
  </div>
  <div class="g-stage">
    <svg id="llSvg" viewBox="0 0 620 175" role="img" aria-label="单链表指针插入示意图"></svg>
  </div>
  <div class="g-toolbar">
    <div class="g-tabs">
      <button type="button" class="g-tab active" data-s="0">1. 准备</button>
      <button type="button" class="g-tab" data-s="1">2. new→head</button>
      <button type="button" class="g-tab" data-s="2">3. 更新 head</button>
    </div>
  </div>
</div>
<script>
  const draw = (st) => {
    document.getElementById("llPill").textContent = ["准备节点", "新节点指向旧头", "head 前移"][st];
    document.querySelectorAll(".g-tab").forEach((b) => b.classList.toggle("active", Number(b.dataset.s) === st));
    const headX = st === 2 ? 96 : 244;
    const oldLink = st >= 1
      ? `<path d="M180 112 Q212 112 240 112" stroke="var(--accent)" stroke-width="2.2" class="g-flow-line" marker-end="url(#la)"/>`
      : `<text x="212" y="106" text-anchor="middle" class="g-svg-sub">null</text>`;
    document.getElementById("llSvg").innerHTML = `<defs>
      <marker id="la" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto"><path d="M0 1.5L9 5L0 8.5Z" fill="var(--accent)"/></marker>
      <marker id="ln" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto"><path d="M0 1.5L9 5L0 8.5Z" fill="var(--muted)"/></marker>
    </defs>
    <!-- head 指针 -->
    <rect x="${headX}" y="16" width="84" height="32" rx="16" fill="var(--accent-soft)" stroke="var(--accent-border)" stroke-width="1.6"/>
    <text x="${headX + 42}" y="36" text-anchor="middle" class="g-svg-code">head</text>
    <path d="M${headX + 42} 48 V80" stroke="var(--accent)" stroke-width="2" marker-end="url(#la)"/>
    <!-- 节点 -->
    <g transform="translate(96,84)">
      <rect width="84" height="54" rx="10" fill="var(--tone-amber-bg)" stroke="var(--tone-amber-border)" stroke-width="1.8"/>
      <line x1="56" y1="0" x2="56" y2="54" stroke="var(--tone-amber-border)" stroke-width="1.2"/>
      <text x="28" y="32" text-anchor="middle" class="g-svg-label" style="fill:var(--tone-amber-fg)">new</text>
      <circle cx="70" cy="27" r="4" fill="var(--tone-amber-fg)"/>
    </g>
    ${oldLink}
    <g transform="translate(244,84)">
      <rect width="84" height="54" rx="10" fill="var(--tone-blue-bg)" stroke="var(--tone-blue-border)" stroke-width="1.6"/>
      <line x1="56" y1="0" x2="56" y2="54" stroke="var(--tone-blue-border)" stroke-width="1.2"/>
      <text x="28" y="32" text-anchor="middle" class="g-svg-label" style="fill:var(--tone-blue-fg)">A</text>
      <circle cx="70" cy="27" r="4" fill="var(--tone-blue-fg)"/>
    </g>
    <path d="M328 112 H390" stroke="var(--muted)" stroke-width="1.8" marker-end="url(#ln)"/>
    <g transform="translate(394,84)">
      <rect width="84" height="54" rx="10" fill="var(--tone-blue-bg)" stroke="var(--tone-blue-border)" stroke-width="1.6"/>
      <line x1="56" y1="0" x2="56" y2="54" stroke="var(--tone-blue-border)" stroke-width="1.2"/>
      <text x="28" y="32" text-anchor="middle" class="g-svg-label" style="fill:var(--tone-blue-fg)">B</text>
      <circle cx="70" cy="27" r="4" fill="var(--tone-blue-fg)"/>
    </g>
    <path d="M478 112 H534" stroke="var(--muted)" stroke-width="1.8" marker-end="url(#ln)"/>
    <text x="556" y="116" text-anchor="middle" class="g-svg-code" style="fill:var(--muted)">NULL</text>`;
  };
  document.querySelectorAll(".g-tab").forEach((b) => b.onclick = () => draw(Number(b.dataset.s)));
  draw(0);
</script>
```

### B. 协议 32-bit 按比特宽度比例绘制
```html
<div class="g-root">
  <div class="g-header"><h2 class="g-title">TCP 首部 32-bit 位结构</h2><span class="g-pill">20B Min</span></div>
  <div class="g-stage">
    <svg viewBox="0 0 640 216" role="img" aria-label="TCP 首部 32 位字段宽度比例图">
      <g class="g-svg-sub" font-family="var(--font-mono)">
        <text x="0" y="14">0</text><text x="80" y="14">4</text><text x="200" y="14">10</text>
        <text x="320" y="14" text-anchor="middle">16</text><text x="640" y="14" text-anchor="end">31</text>
      </g>
      <!-- Row 1: 16 + 16 (每 bit = 20px) -->
      <rect x="0" y="24" width="316" height="40" rx="8" fill="var(--tone-blue-bg)" stroke="var(--tone-blue-border)"/>
      <text x="158" y="49" text-anchor="middle" class="g-svg-label" style="fill:var(--tone-blue-fg)">Source Port (16b)</text>
      <rect x="324" y="24" width="316" height="40" rx="8" fill="var(--tone-blue-bg)" stroke="var(--tone-blue-border)"/>
      <text x="482" y="49" text-anchor="middle" class="g-svg-label" style="fill:var(--tone-blue-fg)">Dest Port (16b)</text>
      <!-- Row 2: 32 -->
      <rect x="0" y="72" width="640" height="40" rx="8" fill="var(--tone-green-bg)" stroke="var(--tone-green-border)"/>
      <text x="320" y="97" text-anchor="middle" class="g-svg-label" style="fill:var(--tone-green-fg)">Sequence Number (32b)</text>
      <!-- Row 3: 32 -->
      <rect x="0" y="120" width="640" height="40" rx="8" fill="var(--tone-amber-bg)" stroke="var(--tone-amber-border)"/>
      <text x="320" y="145" text-anchor="middle" class="g-svg-label" style="fill:var(--tone-amber-fg)">Acknowledgment Number (32b)</text>
      <!-- Row 4: 4 + 6 + 6 + 16 -->
      <rect x="0" y="168" width="76" height="40" rx="8" fill="var(--card)" stroke="var(--border-strong)"/>
      <text x="38" y="193" text-anchor="middle" class="g-svg-sub">HLEN 4b</text>
      <rect x="82" y="168" width="114" height="40" rx="8" fill="var(--card)" stroke="var(--border-strong)"/>
      <text x="139" y="193" text-anchor="middle" class="g-svg-sub">Reserved 6b</text>
      <rect x="202" y="168" width="114" height="40" rx="8" fill="var(--accent-soft)" stroke="var(--accent-border)"/>
      <text x="259" y="193" text-anchor="middle" class="g-svg-code">Flags 6b</text>
      <rect x="324" y="168" width="316" height="40" rx="8" fill="var(--tone-purple-bg)" stroke="var(--tone-purple-border)"/>
      <text x="482" y="193" text-anchor="middle" class="g-svg-label" style="fill:var(--tone-purple-fg)">Window Size (16b)</text>
    </svg>
  </div>
</div>
```

---

## 5. 矢量条件决策树（菱形判断节点 + 正交分叉箭头）

适用场景：Term 裁决、缓存命中/未命中分支、路由判定。

```html
<div class="g-root">
  <div class="g-header"><h2 class="g-title">Raft Term 比较决策树</h2></div>
  <div class="g-stage">
    <svg viewBox="0 0 640 210" role="img" aria-label="Raft Term 比较条件分支决策树">
      <defs>
        <marker id="da" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto"><path d="M0 1.5L9 5L0 8.5Z" fill="var(--muted)"/></marker>
      </defs>
      <!-- 菱形判断节点 -->
      <polygon points="118,54 202,105 118,156 34,105" fill="var(--tone-blue-bg)" stroke="var(--tone-blue-border)" stroke-width="1.8"/>
      <text x="118" y="101" text-anchor="middle" class="g-svg-label" style="fill:var(--tone-blue-fg)">msg.term</text>
      <text x="118" y="118" text-anchor="middle" class="g-svg-sub">vs local</text>
      <!-- 三条正交分叉 -->
      <path d="M160 80 H260 V42 H326" fill="none" stroke="var(--tone-amber-border)" stroke-width="1.9" marker-end="url(#da)"/>
      <text x="278" y="34" text-anchor="middle" class="g-svg-edge-label" style="fill:var(--tone-amber-fg)">&gt; local</text>
      <path d="M202 105 H326" fill="none" stroke="var(--tone-green-border)" stroke-width="1.9" marker-end="url(#da)"/>
      <text x="264" y="96" text-anchor="middle" class="g-svg-edge-label" style="fill:var(--tone-green-fg)">== local</text>
      <path d="M160 130 H260 V168 H326" fill="none" stroke="var(--tone-red-border)" stroke-width="1.9" marker-end="url(#da)"/>
      <text x="278" y="185" text-anchor="middle" class="g-svg-edge-label" style="fill:var(--tone-red-fg)">&lt; local</text>
      <!-- 结果节点 -->
      <rect x="332" y="18" width="136" height="48" rx="12" fill="var(--tone-amber-bg)" stroke="var(--tone-amber-border)" stroke-width="1.6"/>
      <text x="400" y="46" text-anchor="middle" class="g-svg-label" style="fill:var(--tone-amber-fg)">更新 term</text>
      <path d="M468 42 H502" stroke="var(--muted)" stroke-width="1.7" marker-end="url(#da)"/>
      <rect x="506" y="18" width="114" height="48" rx="12" fill="var(--accent-soft)" stroke="var(--accent-border)" stroke-width="1.6"/>
      <text x="563" y="46" text-anchor="middle" class="g-svg-label" style="fill:var(--accent-fg)">退回 Follower</text>

      <rect x="332" y="81" width="176" height="48" rx="12" fill="var(--tone-green-bg)" stroke="var(--tone-green-border)" stroke-width="1.6"/>
      <text x="420" y="109" text-anchor="middle" class="g-svg-label" style="fill:var(--tone-green-fg)">正常处理 RPC</text>

      <rect x="332" y="144" width="176" height="48" rx="12" fill="var(--tone-red-bg)" stroke="var(--tone-red-border)" stroke-width="1.6"/>
      <text x="420" y="172" text-anchor="middle" class="g-svg-label" style="fill:var(--tone-red-fg)">拒绝过期请求</text>
    </svg>
  </div>
</div>
```
