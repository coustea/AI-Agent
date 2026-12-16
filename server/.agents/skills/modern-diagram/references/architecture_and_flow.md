# 系统架构、流水线、时序泳道与 Mermaid 规范 (Architecture & Flow)

用于绘制分层架构、多智能体/微服务拓扑、流水线与反馈闭环、跨角色时序交互以及轻量 Mermaid 拓扑。

> **载体优先级**：分层卡片架构、流水线与带状态高亮的交互式时序泳道优先采用内联 **` ```html `**（参见 `html_diagrams.md`，CSS Grid 自动排版绝不文字溢出且天然适配亮/暗主题）；仅需轻量拓扑（≤10 节点）时用 **` ```mermaid `**；仅在需要纯矢量导图或精细自由连线时使用下方 **` ```svg `** 备选模板。

---

## 1. 分层系统与服务编排架构（纯 SVG 备选模板）

设计要点：
* **层次划分**：采用自左向右或自顶向下的明确动线（入口 → 网关/调度 → 业务集群虚线分区 → 持久化层），用浅暖灰虚线框（`fill="#F3F2EE"` `stroke="#D4D1C8"`）包裹同类集群，左上角挂胶囊标签。
* **焦点突出**：核心网关或调度节点顶部加赤陶装饰条并配 `stroke="#D4846A"`；普通节点使用白底 `#FFFFFF` + 微图标。
* **连线标注**：发散/收敛连线用三次贝塞尔曲线 `C cx1 cy1, cx2 cy2, x2 y2`，协议名置于带底色矩形内避免压线。

```xml
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 840 410" width="100%">
  <defs>
    <filter id="softShadow" x="-12%" y="-12%" width="128%" height="132%">
      <feDropShadow dx="0" dy="3" stdDeviation="6" flood-color="#1A1917" flood-opacity="0.06"/>
    </filter>
    <marker id="arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
      <path d="M 0 1.5 L 8.5 5 L 0 8.5 z" fill="#66635C"/>
    </marker>
    <linearGradient id="terracottaBar" x1="0%" y1="0%" x2="100%" y2="0%">
      <stop offset="0%" stop-color="#B54B2A"/>
      <stop offset="100%" stop-color="#D4846A"/>
    </linearGradient>
  </defs>

  <!-- 1. 客户端接入 -->
  <g transform="translate(28, 128)">
    <rect x="0" y="0" width="164" height="76" rx="10" fill="#FFFFFF" stroke="#D4D1C8" stroke-width="1.5" filter="url(#softShadow)"/>
    <g transform="translate(14, 18) scale(0.75)" stroke="#66635C" stroke-width="2" fill="none" stroke-linecap="round" stroke-linejoin="round">
      <rect x="2" y="3" width="20" height="14" rx="2"/>
      <line x1="8" y1="21" x2="16" y2="21"/>
      <line x1="12" y1="17" x2="12" y2="21"/>
    </g>
    <text x="42" y="32" font-family="system-ui, sans-serif" font-size="13" font-weight="600" fill="#1A1917">Web / 移动终端</text>
    <text x="42" y="52" font-family="system-ui, sans-serif" font-size="11" fill="#66635C">发起请求与接收流</text>
  </g>

  <!-- 连线: 终端 -> 网关 -->
  <path d="M 192 166 L 274 166" fill="none" stroke="#66635C" stroke-width="1.75" marker-end="url(#arrow)"/>
  <rect x="206" y="155" width="54" height="20" rx="5" fill="#FAF9F6" stroke="#E5E3DC"/>
  <text x="233" y="169" font-family="ui-monospace, monospace" font-size="9.5" fill="#66635C" text-anchor="middle">HTTPS</text>

  <!-- 2. 核心网关层 -->
  <g transform="translate(278, 114)">
    <rect x="0" y="0" width="196" height="104" rx="10" fill="#FBF0EC" stroke="#D4846A" stroke-width="1.5" filter="url(#softShadow)"/>
    <path d="M 0 10 Q 0 0 10 0 L 186 0 Q 196 0 196 10 L 196 6 L 0 6 Z" fill="url(#terracottaBar)"/>
    <text x="18" y="34" font-family="system-ui, sans-serif" font-size="14" font-weight="600" fill="#9F3D1E">API 网关与路由</text>
    <text x="18" y="56" font-family="system-ui, sans-serif" font-size="11" fill="#66635C">• 鉴权校验 &amp; 令牌限流</text>
    <text x="18" y="76" font-family="system-ui, sans-serif" font-size="11" fill="#66635C">• 请求分发 &amp; SSE 推送</text>
  </g>

  <!-- 连线: 网关 -> 业务服务集群 -->
  <path d="M 474 150 C 514 150, 520 96, 560 96" fill="none" stroke="#66635C" stroke-width="1.75" marker-end="url(#arrow)"/>
  <path d="M 474 182 C 514 182, 520 212, 560 212" fill="none" stroke="#66635C" stroke-width="1.75" marker-end="url(#arrow)"/>

  <!-- 3. 业务服务集群虚线分区 -->
  <g transform="translate(544, 32)">
    <rect x="0" y="0" width="268" height="236" rx="12" fill="#F3F2EE" stroke="#D4D1C8" stroke-width="1.25" stroke-dasharray="5 4"/>
    <rect x="14" y="-11" width="104" height="22" rx="9999" fill="#FFFFFF" stroke="#D4D1C8"/>
    <text x="66" y="4" font-family="system-ui, sans-serif" font-size="10.5" font-weight="600" fill="#1A1917" text-anchor="middle">核心服务集群</text>

    <g transform="translate(18, 26)">
      <rect x="0" y="0" width="232" height="76" rx="10" fill="#FFFFFF" stroke="#A799CC" stroke-width="1.5" filter="url(#softShadow)"/>
      <g transform="translate(14, 18) scale(0.75)" stroke="#5B4B8A" stroke-width="2" fill="none" stroke-linecap="round" stroke-linejoin="round">
        <path d="M12 3l1.9 5.3L19 10.2l-5.1 1.9L12 17.5l-1.9-5.4L5 10.2l5.1-1.9z"/>
      </g>
      <text x="42" y="32" font-family="system-ui, sans-serif" font-size="13" font-weight="600" fill="#46386F">推理与编排服务</text>
      <text x="42" y="52" font-family="system-ui, sans-serif" font-size="11" fill="#66635C">上下文裁剪与工具调度</text>
    </g>

    <g transform="translate(18, 126)">
      <rect x="0" y="0" width="232" height="76" rx="10" fill="#FFFFFF" stroke="#74B496" stroke-width="1.5" filter="url(#softShadow)"/>
      <g transform="translate(14, 18) scale(0.75)" stroke="#2D6A4F" stroke-width="2" fill="none" stroke-linecap="round" stroke-linejoin="round">
        <rect x="2" y="2" width="20" height="8" rx="2"/>
        <rect x="2" y="14" width="20" height="8" rx="2"/>
      </g>
      <text x="42" y="32" font-family="system-ui, sans-serif" font-size="13" font-weight="600" fill="#1E523A">异步任务 Worker</text>
      <text x="42" y="52" font-family="system-ui, sans-serif" font-size="11" fill="#66635C">独立沙箱与并行执行</text>
    </g>
  </g>

  <!-- 连线: 服务集群 -> 持久层 -->
  <path d="M 678 268 C 678 326, 566 340, 520 340" fill="none" stroke="#66635C" stroke-width="1.75" marker-end="url(#arrow)"/>
  <path d="M 612 268 C 612 318, 396 340, 314 340" fill="none" stroke="#66635C" stroke-width="1.75" marker-end="url(#arrow)"/>

  <!-- 4. 存储与缓存层 -->
  <g transform="translate(132, 302)">
    <rect x="0" y="0" width="180" height="76" rx="10" fill="#F1F6FA" stroke="#8FB0CE" stroke-width="1.5" filter="url(#softShadow)"/>
    <g transform="translate(14, 18) scale(0.75)" stroke="#244F7A" stroke-width="2" fill="none" stroke-linecap="round" stroke-linejoin="round">
      <ellipse cx="12" cy="5" rx="9" ry="3"/>
      <path d="M21 12c0 1.66-4 3-9 3s-9-1.34-9-3"/>
      <path d="M3 5v14c0 1.66 4 3 9 3s9-1.34 9-3V5"/>
    </g>
    <text x="42" y="32" font-family="system-ui, sans-serif" font-size="13" font-weight="600" fill="#244F7A">关系型数据库</text>
    <text x="42" y="52" font-family="system-ui, sans-serif" font-size="11" fill="#3B6E9C">会话与状态持久化</text>
  </g>

  <g transform="translate(340, 302)">
    <rect x="0" y="0" width="178" height="76" rx="10" fill="#FBF6EA" stroke="#D9B468" stroke-width="1.5" filter="url(#softShadow)"/>
    <g transform="translate(14, 18) scale(0.75)" stroke="#8A5309" stroke-width="2" fill="none" stroke-linecap="round" stroke-linejoin="round">
      <rect x="2" y="5" width="4" height="14" rx="1"/>
      <rect x="10" y="5" width="4" height="14" rx="1"/>
      <rect x="18" y="5" width="4" height="14" rx="1"/>
    </g>
    <text x="42" y="32" font-family="system-ui, sans-serif" font-size="13" font-weight="600" fill="#7A4807">高速缓存 / 队列</text>
    <text x="42" y="52" font-family="system-ui, sans-serif" font-size="11" fill="#8A5309">热点读加速与解耦</text>
  </g>
</svg>
```

---

## 2. 数据流水线与反馈闭环图要点

当概念体现**连续加工（Input → Transform → Output）**或**迭代控制（ReAct 循环 / PID 控制 / 缓存命中与回源）**时：
* **流水线（Assembly Line）**：水平等距排布阶段卡片，阶段之间留 `48~64px` 间距放置带箭头和耗时/数据形态标签的流向线；分叉处标注条件胶囊。
* **闭环回路（Loop）**：正向路径走上方水平直线，回流反馈路径走下方大弧度三次贝塞尔回环（`stroke="#B54B2A"`，带 `marker-end="url(#arrowAccent)"`），并在回环底点放置条件胶囊（如 `校验未通过，携带错误继续重试`）。

---

## 3. 跨角色时序与泳道交互图（SVG 模板）

当需要突出**阶段背景带（如“认证阶段”vs“流式传输阶段”）**、**并发请求**或**超时/重试标注**时，SVG 比 Mermaid `sequenceDiagram` 视觉可控性更高：

```xml
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 720 350" width="100%">
  <defs>
    <marker id="seqSolid" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto">
      <path d="M 0 1.5 L 8.5 5 L 0 8.5 z" fill="#1A1917"/>
    </marker>
    <marker id="seqReply" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto">
      <path d="M 0 1.5 L 8.5 5 L 0 8.5 z" fill="#B54B2A"/>
    </marker>
  </defs>

  <!-- 阶段高光带（先绘制作为底层背景） -->
  <rect x="44" y="180" width="632" height="110" rx="10" fill="#FBF0EC" stroke="#E6BEB0" stroke-width="1"/>
  <rect x="56" y="188" width="94" height="20" rx="9999" fill="#FFFFFF" stroke="#D4846A"/>
  <text x="103" y="202" font-family="system-ui, sans-serif" font-size="10" font-weight="600" fill="#9F3D1E" text-anchor="middle">阶段二：流式推演</text>

  <!-- 参与者头部卡片 -->
  <rect x="64" y="22" width="132" height="42" rx="8" fill="#FFFFFF" stroke="#D4D1C8" stroke-width="1.5"/>
  <text x="130" y="48" font-family="system-ui, sans-serif" font-size="13" font-weight="600" fill="#1A1917" text-anchor="middle">客户端</text>

  <rect x="294" y="22" width="132" height="42" rx="8" fill="#F1F6FA" stroke="#8FB0CE" stroke-width="1.5"/>
  <text x="360" y="48" font-family="system-ui, sans-serif" font-size="13" font-weight="600" fill="#244F7A" text-anchor="middle">调度后端</text>

  <rect x="524" y="22" width="132" height="42" rx="8" fill="#F4F1FA" stroke="#A799CC" stroke-width="1.5"/>
  <text x="590" y="48" font-family="system-ui, sans-serif" font-size="13" font-weight="600" fill="#46386F" text-anchor="middle">大模型节点</text>

  <!-- 生命线 -->
  <line x1="130" y1="64" x2="130" y2="320" stroke="#D4D1C8" stroke-width="1.5" stroke-dasharray="4 4"/>
  <line x1="360" y1="64" x2="360" y2="320" stroke="#D4D1C8" stroke-width="1.5" stroke-dasharray="4 4"/>
  <line x1="590" y1="64" x2="590" y2="320" stroke="#D4D1C8" stroke-width="1.5" stroke-dasharray="4 4"/>

  <!-- 激活条 -->
  <rect x="354" y="96" width="12" height="196" rx="3" fill="#8FB0CE"/>
  <rect x="584" y="132" width="12" height="136" rx="3" fill="#A799CC"/>

  <!-- 消息 1 -->
  <line x1="130" y1="102" x2="350" y2="102" stroke="#1A1917" stroke-width="1.5" marker-end="url(#seqSolid)"/>
  <text x="240" y="94" font-family="system-ui, sans-serif" font-size="11" fill="#1A1917" text-anchor="middle">1. POST /runs 发起任务</text>

  <!-- 消息 2 -->
  <line x1="366" y1="138" x2="580" y2="138" stroke="#1A1917" stroke-width="1.5" marker-end="url(#seqSolid)"/>
  <text x="473" y="130" font-family="system-ui, sans-serif" font-size="11" fill="#1A1917" text-anchor="middle">2. 注入上下文与工具定义</text>

  <!-- 消息 3 (虚线流式返回) -->
  <line x1="584" y1="228" x2="370" y2="228" stroke="#B54B2A" stroke-width="1.5" stroke-dasharray="5 3" marker-end="url(#seqReply)"/>
  <text x="477" y="220" font-family="system-ui, sans-serif" font-size="11" fill="#9F3D1E" text-anchor="middle">3. 持续推送 Token &amp; 工具调用</text>

  <!-- 消息 4 -->
  <line x1="354" y1="264" x2="134" y2="264" stroke="#B54B2A" stroke-width="1.5" stroke-dasharray="5 3" marker-end="url(#seqReply)"/>
  <text x="244" y="256" font-family="system-ui, sans-serif" font-size="11" fill="#9F3D1E" text-anchor="middle">4. SSE delta 增量渲染</text>
</svg>
```

---

## 4. Mermaid 轻量快绘规范（何时用与避坑）

仅在**节点数量 ≤ 8~10 个、拓扑规整且不需要精密坐标/图标/自定义图形**时使用 ` ```mermaid `，例如：
* 简单条件判断流程图（`flowchart TD` / `flowchart LR`）
* 有限状态机（`stateDiagram-v2`）
* 实体关系 ER 图（`erDiagram`）、UML 类图（`classDiagram`）、Git 分支演进图（`gitGraph`）

**语法避坑红线（前端直接用 `mermaid.render()` 解析，报错会显示错误卡片）**：
1. **节点与边标签统一加英文双引号**：所有节点标签、子图标题及含符号的边标签一律用英文双引号包裹，避免生成到后半段出现 `f(x)`、`arr[i]`、`O(n)`、冒号、斜杠或中文标点时触发解析错误（正确：`A["函数值 f(x)"] -->|"决定"| B{"校验通过?"}`；错误：`A[函数值 f(x)]`）；标签内如需英文双引号，转义为 `&quot;`。
2. **严禁覆盖主题样式**：前端已内置暖白陶土亮/暗双主题变量，**不要**在 Mermaid 源码内写大段 `style` / `classDef` 硬编码背景色与文字色，避免在夜间模式下出现白底黑字突兀块或对比度失效。
3. **控制每行文字长度**：单个节点标签超过 16 字时使用 `<br/>` 主动折行，防止横向撑爆容器。
