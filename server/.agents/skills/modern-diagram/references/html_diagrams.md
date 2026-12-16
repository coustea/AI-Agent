# 内联 HTML 视觉图解与交互模板库 (HTML Diagrams)

本参考提供 4 类高频教学与工程图解的低 Token、高审美 ` ```html ` 片段模板。
所有模板均直接消费宿主注入的 Mentorly CSS 语义变量（`var(--card)`、`var(--surface)`、`var(--fg)`、`var(--accent)`、`var(--tone-*)`），自动适配亮/暗双主题，零外链、不溢框。

---

## 1. 分层架构与数据流图（CSS Grid + 轻量连接器）

适用场景：系统分层架构、微服务编排、RAG/Multi-Agent 管道、前后端交互链路。

```html
<style>
  .arch { display: grid; gap: 14px; }
  .arch-row { display: grid; grid-template-columns: 1fr auto 1.2fr auto 1.3fr; align-items: center; gap: 10px; }
  @media (max-width: 640px) { .arch-row { grid-template-columns: 1fr; } .conn { transform: rotate(90deg); justify-self: center; } }
  .node { background: var(--card); border: 1.5px solid var(--border-strong); border-radius: 10px; padding: 12px 14px; }
  .node.accent { background: var(--accent-soft); border-color: var(--accent-border); border-top: 3px solid var(--accent); }
  .node.blue { background: var(--tone-blue-bg); border-color: var(--tone-blue-border); }
  .node.green { background: var(--tone-green-bg); border-color: var(--tone-green-border); }
  .node.purple { background: var(--tone-purple-bg); border-color: var(--tone-purple-border); }
  .title { font-size: 13px; font-weight: 600; color: var(--fg); margin-bottom: 4px; }
  .node.accent .title { color: var(--accent-fg); }
  .node.blue .title { color: var(--tone-blue-fg); }
  .node.green .title { color: var(--tone-green-fg); }
  .node.purple .title { color: var(--tone-purple-fg); }
  .desc { font-size: 11.5px; color: var(--muted); line-height: 1.5; }
  .zone { background: var(--surface); border: 1.25px dashed var(--border-strong); border-radius: 12px; padding: 14px 12px 12px; position: relative; display: grid; gap: 8px; }
  .zone-tag { position: absolute; top: -10px; left: 12px; background: var(--card); border: 1px solid var(--border-strong); border-radius: 999px; padding: 1px 9px; font-size: 10.5px; font-weight: 600; color: var(--fg); }
  .conn { display: flex; flex-direction: column; align-items: center; gap: 2px; color: var(--muted); font: 500 10px var(--font-mono); }
  .storage { display: grid; grid-template-columns: repeat(2, 1fr); gap: 10px; padding-top: 2px; }
</style>
<div class="arch">
  <div class="arch-row">
    <div class="node">
      <div class="title">Web / 移动终端</div>
      <div class="desc">发起会话请求并增量渲染 SSE 流</div>
    </div>
    <div class="conn">
      <span>HTTPS</span>
      <svg width="34" height="12" viewBox="0 0 34 12"><path d="M1 6h28M24 2l5 4-5 4" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>
    </div>
    <div class="node accent">
      <div class="title">API 网关与流式调度</div>
      <div class="desc">• JWT 鉴权与令牌桶限流<br>• 会话锁保护与 SSE 推送</div>
    </div>
    <div class="conn">
      <span>gRPC</span>
      <svg width="34" height="12" viewBox="0 0 34 12"><path d="M1 6h28M24 2l5 4-5 4" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>
    </div>
    <div class="zone">
      <span class="zone-tag">核心服务集群</span>
      <div class="node purple">
        <div class="title">推理与编排服务</div>
        <div class="desc">上下文预算控制与工具路由</div>
      </div>
      <div class="node green">
        <div class="title">异步任务 Worker</div>
        <div class="desc">独立执行产物构建与验证</div>
      </div>
    </div>
  </div>
  <div class="storage">
    <div class="node blue">
      <div class="title">关系型数据库 (MySQL)</div>
      <div class="desc">消息块、运行事件与长期学习画像持久化</div>
    </div>
    <div class="node" style="background:var(--tone-amber-bg);border-color:var(--tone-amber-border);">
      <div class="title" style="color:var(--tone-amber-fg);">本地知识索引 (FTS5 + 向量)</div>
      <div class="desc">混合检索与 RRF 重排，毫秒级返回出处片段</div>
    </div>
  </div>
</div>
```

---

## 2. A vs B 概念对比 & 维度对齐表

适用场景：方案对比、协议优劣、重构前后演进（逐行维度严格对齐，绝无文字重叠）。

```html
<style>
  .cmp { display: grid; grid-template-columns: 1fr auto 1fr; gap: 12px; align-items: stretch; }
  @media (max-width: 600px) { .cmp { grid-template-columns: 1fr; } .vs-col { display: none; } }
  .col { border-radius: 12px; padding: 14px; display: grid; gap: 8px; align-content: start; border: 1.5px solid var(--border-strong); background: var(--surface); }
  .col.focus { background: var(--accent-soft); border-color: var(--accent-border); }
  .pill { display: inline-block; width: fit-content; padding: 2px 10px; border-radius: 999px; font-size: 11px; font-weight: 600; background: var(--card); border: 1px solid var(--border-strong); color: var(--muted); }
  .col.focus .pill { border-color: var(--accent-border); color: var(--accent-fg); }
  .col h4 { margin: 2px 0 4px; font-size: 14px; color: var(--fg); }
  .col.focus h4 { color: var(--accent-fg); }
  .row { background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 9px 11px; }
  .row b { display: block; font-size: 12px; color: var(--fg); margin-bottom: 2px; }
  .row span { font-size: 11px; color: var(--muted); }
  .vs-col { display: flex; align-items: center; justify-content: center; position: relative; }
  .vs-col::before { content: ""; position: absolute; inset-block: 8px; width: 1px; border-left: 1.5px dashed var(--border-strong); }
  .vs { position: relative; width: 34px; height: 34px; border-radius: 999px; display: grid; place-items: center; background: var(--card); border: 1.5px solid var(--accent-border); font: 700 11px var(--font-mono); color: var(--accent); }
</style>
<div class="cmp">
  <div class="col">
    <span class="pill">方案 A · 短轮询</span>
    <h4>定时短轮询 (Polling)</h4>
    <div class="row"><b>连接开销：高</b><span>固定间隔反复建连，大量空响应消耗带宽</span></div>
    <div class="row"><b>实时性：受限于轮询周期</b><span>周期越短，服务端 QPS 压力呈倍数放大</span></div>
    <div class="row"><b>适用场景</b><span>低频状态检查、极简无状态查询接口</span></div>
  </div>
  <div class="vs-col"><span class="vs">VS</span></div>
  <div class="col focus">
    <span class="pill">方案 B · 流式推送</span>
    <h4>Server-Sent Events (SSE)</h4>
    <div class="row"><b>连接开销：极低</b><span>单次 HTTP 长连接按事件帧增量推送</span></div>
    <div class="row"><b>实时性：毫秒级直达</b><span>原生支持断线重连与 Last-Event-ID 续传</span></div>
    <div class="row"><b>适用场景</b><span>AI 流式输出、实时构建日志与任务进度</span></div>
  </div>
</div>
```

---

## 3. 协议 32-bit 位标尺（CSS Grid 零手算像素）

适用场景：TCP/IP/HTTP2/自定义二进制协议首部。用 `grid-template-columns: repeat(32, 1fr)` 让字段宽度直接对应真实 bit 数！

```html
<style>
  .pkt { display: grid; gap: 6px; font-family: var(--font-sans); }
  .ruler { display: flex; justify-content: space-between; font: 500 10.5px var(--font-mono); color: var(--muted); padding: 0 2px 4px; border-bottom: 1px dashed var(--border-strong); }
  .bit-row { display: grid; grid-template-columns: repeat(32, minmax(0, 1fr)); gap: 5px; }
  .field { border-radius: 6px; padding: 8px 6px; text-align: center; border: 1.5px solid var(--border-strong); background: var(--card); display: flex; flex-direction: column; justify-content: center; min-height: 48px; }
  .field b { font-size: 12px; color: var(--fg); line-height: 1.25; }
  .field small { font: 400 10px var(--font-mono); color: var(--muted); margin-top: 2px; }
  .f-blue { background: var(--tone-blue-bg); border-color: var(--tone-blue-border); }
  .f-blue b { color: var(--tone-blue-fg); }
  .f-green { background: var(--tone-green-bg); border-color: var(--tone-green-border); }
  .f-green b { color: var(--tone-green-fg); }
  .f-amber { background: var(--tone-amber-bg); border-color: var(--tone-amber-border); }
  .f-amber b { color: var(--tone-amber-fg); }
  .f-accent { background: var(--accent-soft); border-color: var(--accent-border); }
  .f-accent b { color: var(--accent-fg); }
  .f-purple { background: var(--tone-purple-bg); border-color: var(--tone-purple-border); }
  .f-purple b { color: var(--tone-purple-fg); }
</style>
<div class="pkt">
  <div class="ruler"><span>0</span><span>4</span><span>8</span><span>15 | 16</span><span>24</span><span>31</span></div>
  <div class="bit-row">
    <div class="field f-blue" style="grid-column: span 16;"><b>源端口 (Source Port)</b><small>16 bits · 如 54321</small></div>
    <div class="field f-blue" style="grid-column: span 16;"><b>目的端口 (Destination Port)</b><small>16 bits · 如 443</small></div>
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
    <div class="field f-purple" style="grid-column: span 16;"><b>窗口大小 (Window Size)</b><small>16 bits · 接收端流量控制</small></div>
  </div>
</div>
```

---

## 4. 交互式单步推演器（原生 JS，聊天气泡内直接操作）

适用场景：二分查找/快排指针演变、TCP 三次握手、LRU 缓存淘汰、状态机步进、RAG 检索过程。

```html
<style>
  .lab { display: grid; gap: 12px; }
  .bar { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; }
  .btns { display: flex; gap: 6px; }
  .btn { border: 1px solid var(--border-strong); background: var(--surface); color: var(--fg); border-radius: 7px; padding: 5px 11px; font-size: 12px; cursor: pointer; }
  .btn.primary { background: var(--accent); border-color: var(--accent); color: #fff; font-weight: 500; }
  .btn:disabled { opacity: 0.4; cursor: not-allowed; }
  .badge { font: 600 11.5px var(--font-mono); color: var(--accent-fg); background: var(--accent-soft); border: 1px solid var(--accent-border); padding: 3px 9px; border-radius: 999px; }
  .cells { display: grid; grid-template-columns: repeat(7, 1fr); gap: 6px; }
  .cell { border: 1.5px solid var(--border-strong); background: var(--card); border-radius: 8px; padding: 10px 4px; text-align: center; transition: all .18s ease; }
  .cell .val { font: 600 15px var(--font-mono); color: var(--fg); }
  .cell .idx { font: 400 10px var(--font-mono); color: var(--muted); margin-top: 2px; }
  .cell .ptr { font: 600 10px var(--font-mono); min-height: 15px; margin-top: 3px; color: var(--tone-blue-fg); }
  .cell.out { opacity: 0.35; background: var(--surface); }
  .cell.mid { background: var(--accent-soft); border-color: var(--accent); }
  .cell.mid .val, .cell.mid .ptr { color: var(--accent-fg); }
  .cell.hit { background: var(--tone-green-bg); border-color: var(--tone-green-border); }
  .cell.hit .val, .cell.hit .ptr { color: var(--tone-green-fg); }
  .note { background: var(--surface); border-left: 3px solid var(--accent); border-radius: 6px; padding: 9px 12px; font-size: 12.5px; color: var(--fg); }
</style>
<div class="lab">
  <div class="bar">
    <span class="badge" id="stepTag">目标值 target = 23</span>
    <div class="btns">
      <button class="btn" id="prevBtn">上一步</button>
      <button class="btn primary" id="nextBtn">下一步</button>
      <button class="btn" id="resetBtn">重置</button>
    </div>
  </div>
  <div class="cells" id="cells"></div>
  <div class="note" id="note"></div>
</div>
<script>
  const arr = [4, 9, 15, 23, 31, 42, 58];
  const steps = [
    { l: 0, r: 6, m: 3, hit: false, text: "第 1 步：初始区间 [0, 6]，计算中点 mid = ⌊(0+6)/2⌋ = 3，比较 arr[3] = 23。" },
    { l: 0, r: 6, m: 3, hit: true,  text: "第 2 步：arr[3] == 23，一次比较即命中目标！返回索引 3（时间复杂度 O(log n)）。" }
  ];
  let cur = 0;
  function render() {
    const s = steps[cur];
    document.getElementById("stepTag").textContent = `target = 23 · 步骤 ${cur + 1} / ${steps.length}`;
    document.getElementById("prevBtn").disabled = cur === 0;
    document.getElementById("nextBtn").disabled = cur === steps.length - 1;
    document.getElementById("note").textContent = s.text;
    document.getElementById("cells").innerHTML = arr.map((v, i) => {
      const cls = ["cell"];
      if (i < s.l || i > s.r) cls.push("out");
      if (i === s.m) cls.push(s.hit ? "hit" : "mid");
      const tags = [];
      if (i === s.l) tags.push("L");
      if (i === s.m) tags.push(s.hit ? "HIT" : "M");
      if (i === s.r) tags.push("R");
      return `<div class="${cls.join(" ")}"><div class="val">${v}</div><div class="idx">[${i}]</div><div class="ptr">${tags.join("/")}</div></div>`;
    }).join("");
  }
  document.getElementById("prevBtn").onclick = () => { if (cur > 0) { cur--; render(); } };
  document.getElementById("nextBtn").onclick = () => { if (cur < steps.length - 1) { cur++; render(); } };
  document.getElementById("resetBtn").onclick = () => { cur = 0; render(); };
  render();
</script>
```
