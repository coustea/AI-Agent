# HTML + CSS + JS 可操控教学模拟器模板库 (Interactive Simulators)

使用 **HTML + CSS + JS（可按需搭配内嵌 `<svg>`/`<canvas>`）** 构建学习者能**亲手点击、单步推演、自动播放、注入异常、调节参数**的交互式教学演示台。复用宿主 `.g-stage` / `.g-cell` / `.g-badge` / `.g-status` / `.g-tone-*` / `.g-toolbar` / `.g-kpi-strip`，严禁文字墙与长段落卡片。

---

## 1. 网络协议可操控演示台（TCP 四次挥手 + 模拟丢包）

HTML 双方实体 + CSS `left` 平滑飞行封包轨道 + `上一步 / 下一步 / 自动播放 / 重置 / 丢包开关` + 单行 `.g-status` 事件播报。

```html
<style>
  .net-grid { display: grid; grid-template-columns: 120px minmax(0, 1fr) 120px; gap: 12px; align-items: center; }
  .host { display: grid; gap: 6px; place-items: center; padding: 14px 10px; }
  .host b { font-size: 14px; }
  .lane { position: relative; height: 76px; display: flex; align-items: center; }
  .wire { position: absolute; left: 0; right: 0; top: 50%; height: 2px; background: var(--border-strong); border-radius: 2px; }
  .pkt { position: absolute; top: 50%; transform: translate(-50%, -50%); z-index: 1; padding: 5px 10px; border-radius: 999px; font: 600 11px var(--font-mono); white-space: nowrap; transition: left 360ms cubic-bezier(.22,1,.36,1), opacity 240ms ease; }
  .pkt.drop { opacity: 0.35; text-decoration: line-through; }
  @container (max-width: 520px) { .net-grid { grid-template-columns: 92px minmax(0, 1fr) 92px; } }
</style>
<div class="g-root">
  <div class="g-header">
    <h2 class="g-title">TCP 四次挥手交互演示</h2>
    <span class="g-pill" id="stepPill">0 / 4</span>
  </div>
  <div class="g-stage">
    <div class="net-grid">
      <div class="g-cell g-tone-blue host" id="cBox"><b>Client</b><span class="g-badge" id="cSt">ESTABLISHED</span></div>
      <div class="lane"><div class="wire"></div><span class="pkt g-tone-accent" id="pkt" style="left:50%;opacity:0;"></span></div>
      <div class="g-cell g-tone-green host" id="sBox"><b>Server</b><span class="g-badge" id="sSt">ESTABLISHED</span></div>
    </div>
  </div>
  <div class="g-status" id="evt">点击「下一步」或「自动播放」发起连接关闭</div>
  <div class="g-toolbar">
    <div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;">
      <button type="button" class="g-btn" id="prev">上一步</button>
      <button type="button" class="g-btn-primary" id="next">下一步</button>
      <button type="button" class="g-btn" id="play">自动播放</button>
      <button type="button" class="g-btn" id="reset">重置</button>
    </div>
    <label style="display:inline-flex;align-items:center;gap:6px;font-size:12px;color:var(--muted);cursor:pointer;">
      <input type="checkbox" id="dropFin" /> 模拟第 3 步 FIN 丢包
    </label>
  </div>
</div>
<script>
  const base = [
    { c: "ESTABLISHED", s: "ESTABLISHED", txt: "", pos: 50, op: 0, msg: "连接已建立，等待主动关闭" },
    { c: "FIN_WAIT_1", s: "ESTABLISHED", txt: "FIN seq=u →", pos: 72, op: 1, tone: "g-tone-accent", msg: "1. Client → Server · FIN=1, seq=u" },
    { c: "FIN_WAIT_2", s: "CLOSE_WAIT", txt: "← ACK ack=u+1", pos: 28, op: 1, tone: "g-tone-blue", msg: "2. Server → Client · ACK=1（半关闭：服务端仍可发数据）" },
    { c: "FIN_WAIT_2", s: "LAST_ACK", txt: "← FIN,ACK seq=w", pos: 28, op: 1, tone: "g-tone-amber", msg: "3. Server → Client · FIN=1, ACK=1, seq=w, ack=u+1" },
    { c: "TIME_WAIT (2MSL)", s: "CLOSED", txt: "ACK ack=w+1 →", pos: 72, op: 1, tone: "g-tone-green", msg: "4. Client → Server · ACK=1（等待 2MSL 后进入 CLOSED）" }
  ];
  let idx = 0, timer = null;
  function render() {
    const drop = document.getElementById("dropFin").checked;
    const st = base[idx];
    const lost = drop && idx === 3;
    document.getElementById("stepPill").textContent = `${idx} / 4`;
    document.getElementById("cSt").textContent = lost ? "FIN_WAIT_2" : st.c;
    document.getElementById("sSt").textContent = st.s;
    const pkt = document.getElementById("pkt");
    pkt.className = `pkt ${lost ? "g-tone-red drop" : (st.tone || "g-tone-accent")}`;
    pkt.textContent = lost ? "FIN 丢失 · 待重传" : st.txt;
    pkt.style.left = `${lost ? 50 : st.pos}%`;
    pkt.style.opacity = st.op;
    document.getElementById("cBox").classList.toggle("active", idx === 1 || idx === 4);
    document.getElementById("sBox").classList.toggle("active", idx === 2 || idx === 3);
    document.getElementById("evt").textContent = lost ? "3. FIN 丢失！Server 未收到 ACK 将触发超时重传" : st.msg;
    document.getElementById("prev").disabled = idx === 0;
    document.getElementById("next").disabled = idx === 4;
  }
  function stop() { if (timer) { clearInterval(timer); timer = null; } document.getElementById("play").textContent = "自动播放"; }
  document.getElementById("prev").onclick = () => { stop(); if (idx > 0) { idx--; render(); } };
  document.getElementById("next").onclick = () => { stop(); if (idx < 4) { idx++; render(); } };
  document.getElementById("reset").onclick = () => { stop(); idx = 0; render(); };
  document.getElementById("dropFin").onchange = render;
  document.getElementById("play").onclick = () => {
    if (timer) return stop();
    if (idx === 4) idx = 0;
    render();
    document.getElementById("play").textContent = "暂停";
    timer = setInterval(() => { if (idx < 4) { idx++; render(); } else stop(); }, 1200);
  };
  render();
</script>
```

---

## 2. 数据结构可操控操作台（环形队列 `.g-cell` 格槽）

用户直接点击 `入队` / `出队` / `重置`，实时观察 `head` / `tail` 取模回绕与满/空边界。栈、哈希桶、滑动窗口、堆数组均遵循同一模式。

```html
<style>
  .ring { display: grid; grid-template-columns: repeat(6, minmax(0, 1fr)); gap: 8px; }
  .slot-idx { font: 500 10px var(--font-mono); color: var(--muted); }
  .slot-val { font: 700 15px var(--font-mono); }
  .slot-ptrs { display: flex; gap: 4px; min-height: 18px; }
</style>
<div class="g-root">
  <div class="g-header">
    <h2 class="g-title">环形队列（容量 6）</h2>
    <span class="g-pill" id="qMeta">size = 0 / 6</span>
  </div>
  <div class="g-stage"><div class="ring" id="ring"></div></div>
  <div class="g-status" id="qStatus">就绪：点击入队或出队观察 head / tail 指针回绕</div>
  <div class="g-toolbar">
    <div style="display:flex;gap:6px;">
      <button type="button" class="g-btn-primary" id="enq">入队 Push</button>
      <button type="button" class="g-btn" id="deq">出队 Pop</button>
      <button type="button" class="g-btn" id="rst">重置</button>
    </div>
    <div class="g-legend">
      <span class="g-legend-item"><span class="g-dot" style="background:var(--tone-blue-fg)"></span>head</span>
      <span class="g-legend-item"><span class="g-dot" style="background:var(--accent)"></span>tail</span>
    </div>
  </div>
</div>
<script>
  const CAP = 6;
  let arr = Array(CAP).fill(null), head = 0, tail = 0, count = 0, seq = 10;
  function render(msg) {
    document.getElementById("qMeta").textContent = `size = ${count} / ${CAP}`;
    if (msg) document.getElementById("qStatus").textContent = msg;
    document.getElementById("ring").innerHTML = arr.map((v, i) => `
      <div class="g-cell ${v !== null ? "g-tone-blue" : ""} ${(i === tail && count < CAP) ? "active" : ""}">
        <span class="slot-idx">[${i}]</span>
        <span class="slot-val">${v ?? "—"}</span>
        <div class="slot-ptrs">
          ${i === head ? '<span class="g-badge g-tone-blue">H</span>' : ""}
          ${i === tail ? '<span class="g-badge g-tone-accent">T</span>' : ""}
        </div>
      </div>`).join("");
  }
  document.getElementById("enq").onclick = () => {
    if (count === CAP) return render("队满！无法继续入队（tail 追上 head）");
    arr[tail] = seq++; const at = tail; tail = (tail + 1) % CAP; count++;
    render(`入队 ${arr[at]} → 槽 [${at}]，tail 移至 [${tail}]`);
  };
  document.getElementById("deq").onclick = () => {
    if (count === 0) return render("队空！没有可出队元素");
    const val = arr[head], at = head; arr[head] = null; head = (head + 1) % CAP; count--;
    render(`出队 ${val} ← 槽 [${at}]，head 移至 [${head}]`);
  };
  document.getElementById("rst").onclick = () => {
    arr = Array(CAP).fill(null); head = tail = count = 0; seq = 10;
    render("已重置为空队列");
  };
  render();
</script>
```

---

## 3. 操作系统可操控模拟器（LRU 分页内存帧置换）

用户直接点击任意页号按钮 `1~6`（或按预设序列单步推进），实时观察物理页帧的命中高亮（`HIT`）、淘汰置换（`EVICT`）与缺页率 KPI。

> **CPU 调度甘特图写法同理**：用 `display:flex` 横向时间块渲染进程色带（`.g-tone-*` + `flex: duration`），配合时间片滑块 `input[type="range"]` 重算周转/等待时间并更新 `.g-kpi-strip`。

```html
<style>
  .frames { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; }
  .frame { min-height: 68px; }
  .frame b { font: 700 20px var(--font-mono); }
  .pages { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
</style>
<div class="g-root">
  <div class="g-header">
    <h2 class="g-title">LRU 页面置换模拟器（3 物理帧）</h2>
    <span class="g-pill" id="lastTag">待访问</span>
  </div>
  <div class="g-kpi-strip">
    <div class="g-kpi"><span class="g-kpi-label">访问次数</span><span class="g-kpi-value" id="kTotal">0</span></div>
    <div class="g-kpi"><span class="g-kpi-label">缺页次数</span><span class="g-kpi-value" id="kMiss">0</span></div>
    <div class="g-kpi"><span class="g-kpi-label">缺页率</span><span class="g-kpi-value" id="kRate">0%</span></div>
  </div>
  <div class="g-stage"><div class="frames" id="frames"></div></div>
  <div class="g-status" id="lruMsg">点击下方页号手动访问，右侧为最久未使用（优先淘汰）</div>
  <div class="g-toolbar">
    <div class="pages" id="btns"></div>
    <button type="button" class="g-btn" id="lruRst">重置</button>
  </div>
</div>
<script>
  const CAP = 3;
  let frames = [], total = 0, miss = 0, lastHit = null, msg = "点击页号访问，最右帧下次将被淘汰";
  function access(p) {
    total++;
    const i = frames.indexOf(p);
    if (i >= 0) {
      frames.splice(i, 1); frames.unshift(p); lastHit = true;
      msg = `访问页 ${p} → HIT（移至 MRU 帧 0）`;
    } else {
      miss++; lastHit = false;
      const ev = frames.length >= CAP ? frames.pop() : null;
      frames.unshift(p);
      msg = ev === null ? `访问页 ${p} → MISS（装入空闲帧）` : `访问页 ${p} → MISS（淘汰 LRU 页 ${ev}）`;
    }
    render();
  }
  function render() {
    document.getElementById("kTotal").textContent = total;
    document.getElementById("kMiss").textContent = miss;
    document.getElementById("kRate").textContent = total ? `${Math.round(miss / total * 100)}%` : "0%";
    const tag = document.getElementById("lastTag");
    tag.textContent = lastHit === null ? "待访问" : lastHit ? "HIT" : "PAGE FAULT";
    tag.className = `g-pill ${lastHit === null ? "" : lastHit ? "g-tone-green" : "g-tone-red"}`;
    document.getElementById("lruMsg").textContent = msg;
    document.getElementById("frames").innerHTML = [0, 1, 2].map((i) => {
      const p = frames[i];
      const cls = p === undefined ? "" : i === 0 ? (lastHit ? "g-tone-green active" : "g-tone-amber active") : (i === 2 ? "g-tone-red" : "g-tone-blue");
      return `<div class="g-cell frame ${cls}">
        <span class="g-badge">${i === 0 ? "MRU" : i === 2 ? "LRU" : "MID"}</span>
        <b>${p ?? "—"}</b>
      </div>`;
    }).join("");
  }
  document.getElementById("btns").innerHTML = [1, 2, 3, 4, 5, 6].map((p) =>
    `<button type="button" class="g-btn" data-p="${p}">页 ${p}</button>`
  ).join("");
  document.querySelectorAll("#btns button").forEach((b) => b.onclick = () => access(Number(b.dataset.p)));
  document.getElementById("lruRst").onclick = () => { frames = []; total = miss = 0; lastHit = null; msg = "已重置"; render(); };
  render();
</script>
```
