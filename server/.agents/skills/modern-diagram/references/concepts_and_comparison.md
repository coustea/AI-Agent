# 概念对比、象限权衡、层级、时间线与知识树 (Concepts & Comparison)

面向非代码架构类的通用教学与方案解释图解，遵循**“视觉同构”**原则——让构图结构直接表达对比、取舍、递进、演进或包含关系，避免用单调流程图代替一切。

> **载体优先级**：A vs B 双栏对比、2×2 象限、金字塔/层级卡片、演进时间线与可折叠知识树，**优先使用内联 ` ```html `**（CSS Grid/Flex 自动换行对齐、原生适配亮/暗主题，参见 `html_diagrams.md` 第 2 节）；下方纯 ` ```svg ` 片段仅作需要静态 `.svg` 导出时的参考。

---

## 1. A vs B / Before-After 左右对比图

适用场景：方案对比、新旧架构演进、正反优劣对照（如 TCP vs UDP、同步 vs 异步、重构前 vs 重构后）。
设计要点：
* **不画外层大图框**，左右两栏（左侧中性/旧态 `#F3F2EE`，右侧推荐/新态 `#FBF0EC`）之间留白放置对比轴或 `VS` / `演进` 胶囊。
* **逐行维度对齐**：同一行左栏与右栏表达同一维度（例如第 1 行对比“延迟”、第 2 行对比“一致性”），一眼看出差异。

```xml
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 760 296" width="100%">
  <!-- 左栏：方案 A -->
  <g transform="translate(24, 24)">
    <rect x="0" y="0" width="322" height="248" rx="12" fill="#F3F2EE" stroke="#D4D1C8" stroke-width="1.5"/>
    <rect x="20" y="18" width="94" height="24" rx="9999" fill="#FFFFFF" stroke="#D4D1C8"/>
    <text x="67" y="34" font-family="system-ui, sans-serif" font-size="11" font-weight="600" fill="#66635C" text-anchor="middle">方案 A · 轮询</text>
    <text x="20" y="70" font-family="system-ui, sans-serif" font-size="14" font-weight="600" fill="#1A1917">定时短轮询 (Polling)</text>

    <rect x="20" y="90" width="282" height="44" rx="8" fill="#FFFFFF" stroke="#E5E3DC"/>
    <text x="34" y="110" font-family="system-ui, sans-serif" font-size="11.5" font-weight="600" fill="#1A1917">连接开销：高</text>
    <text x="34" y="126" font-family="system-ui, sans-serif" font-size="10.5" fill="#66635C">固定间隔反复建连，大量空响应</text>

    <rect x="20" y="144" width="282" height="44" rx="8" fill="#FFFFFF" stroke="#E5E3DC"/>
    <text x="34" y="164" font-family="system-ui, sans-serif" font-size="11.5" font-weight="600" fill="#1A1917">实时性：取决于轮询周期</text>
    <text x="34" y="180" font-family="system-ui, sans-serif" font-size="10.5" fill="#66635C">周期越短服务器负载越高</text>

    <rect x="20" y="198" width="282" height="34" rx="8" fill="#FFFFFF" stroke="#E5E3DC"/>
    <text x="34" y="219" font-family="system-ui, sans-serif" font-size="11" fill="#66635C">适用：低频状态检查、简单无状态接口</text>
  </g>

  <!-- 中间对比徽章 -->
  <line x1="380" y1="36" x2="380" y2="260" stroke="#D4D1C8" stroke-width="1.25" stroke-dasharray="4 4"/>
  <circle cx="380" cy="148" r="19" fill="#FAF9F6" stroke="#D4846A" stroke-width="1.5"/>
  <text x="380" y="152" font-family="ui-monospace, monospace" font-size="11" font-weight="700" fill="#B54B2A" text-anchor="middle">VS</text>

  <!-- 右栏：方案 B -->
  <g transform="translate(414, 24)">
    <rect x="0" y="0" width="322" height="248" rx="12" fill="#FBF0EC" stroke="#D4846A" stroke-width="1.5"/>
    <rect x="20" y="18" width="114" height="24" rx="9999" fill="#FFFFFF" stroke="#D4846A"/>
    <text x="77" y="34" font-family="system-ui, sans-serif" font-size="11" font-weight="600" fill="#9F3D1E" text-anchor="middle">方案 B · 流式推送</text>
    <text x="20" y="70" font-family="system-ui, sans-serif" font-size="14" font-weight="600" fill="#9F3D1E">Server-Sent Events (SSE)</text>

    <rect x="20" y="90" width="282" height="44" rx="8" fill="#FFFFFF" stroke="#E6BEB0"/>
    <text x="34" y="110" font-family="system-ui, sans-serif" font-size="11.5" font-weight="600" fill="#1A1917">连接开销：极低</text>
    <text x="34" y="126" font-family="system-ui, sans-serif" font-size="10.5" fill="#66635C">单次长连接按事件增量推送</text>

    <rect x="20" y="144" width="282" height="44" rx="8" fill="#FFFFFF" stroke="#E6BEB0"/>
    <text x="34" y="164" font-family="system-ui, sans-serif" font-size="11.5" font-weight="600" fill="#1A1917">实时性：毫秒级直达</text>
    <text x="34" y="180" font-family="system-ui, sans-serif" font-size="10.5" fill="#66635C">天然支持断线重连与游标续传</text>

    <rect x="20" y="198" width="282" height="34" rx="8" fill="#FFFFFF" stroke="#E6BEB0"/>
    <text x="34" y="219" font-family="system-ui, sans-serif" font-size="11" fill="#9F3D1E">适用：AI 流式输出、实时日志与进度通知</text>
  </g>
</svg>
```

---

## 2. 2×2 概念象限与权衡矩阵

适用场景：二元张力分析（如艾森豪威尔四象限、CAP 权衡定位、技术选型成熟度与复杂度定位）。**若存在真实数值数据点，按 `html_diagrams.md` 第 5 节用内联 HTML/SVG 绘制散点图**；概念定位图用原生 SVG 绘制四象限浅底与带说明锚点：

```xml
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 640 380" width="100%">
  <defs>
    <marker id="axisArrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto">
      <path d="M 0 1.5 L 8.5 5 L 0 8.5 z" fill="#66635C"/>
    </marker>
  </defs>

  <!-- 四象限浅底区域 -->
  <rect x="90" y="40" width="228" height="146" rx="8" fill="#F1F6FA"/>
  <rect x="322" y="40" width="228" height="146" rx="8" fill="#EEF7F2"/>
  <rect x="90" y="190" width="228" height="146" rx="8" fill="#F3F2EE"/>
  <rect x="322" y="190" width="228" height="146" rx="8" fill="#FBF6EA"/>

  <!-- 象限角落标签 -->
  <text x="104" y="62" font-family="system-ui, sans-serif" font-size="11" font-weight="600" fill="#244F7A">高价值 · 需规划投入</text>
  <text x="536" y="62" font-family="system-ui, sans-serif" font-size="11" font-weight="600" fill="#1E523A" text-anchor="end">首选突破区（高收益低门槛）</text>
  <text x="104" y="324" font-family="system-ui, sans-serif" font-size="11" font-weight="600" fill="#66635C">低优先 · 暂缓观察</text>
  <text x="536" y="324" font-family="system-ui, sans-serif" font-size="11" font-weight="600" fill="#7A4807" text-anchor="end">快速微调 · 自动化处理</text>

  <!-- 十字坐标轴 -->
  <line x1="76" y1="188" x2="572" y2="188" stroke="#66635C" stroke-width="1.5" marker-end="url(#axisArrow)"/>
  <line x1="320" y1="348" x2="320" y2="26" stroke="#66635C" stroke-width="1.5" marker-end="url(#axisArrow)"/>
  <text x="578" y="192" font-family="system-ui, sans-serif" font-size="11" font-weight="600" fill="#1A1917">易实现 →</text>
  <text x="320" y="18" font-family="system-ui, sans-serif" font-size="11" font-weight="600" fill="#1A1917" text-anchor="middle">学习 / 业务影响 ↑</text>

  <!-- 锚点示例 -->
  <circle cx="436" cy="108" r="7" fill="#B54B2A"/>
  <text x="436" y="94" font-family="system-ui, sans-serif" font-size="11.5" font-weight="600" fill="#9F3D1E" text-anchor="middle">核心策略 A</text>

  <circle cx="204" cy="116" r="6" fill="#244F7A"/>
  <text x="204" y="102" font-family="system-ui, sans-serif" font-size="11.5" font-weight="600" fill="#244F7A" text-anchor="middle">长期基建 B</text>
</svg>
```

---

## 3. 金字塔与同心圆层级模型

* **金字塔层级（自底向上抽象/依赖，如存储金字塔、测试金字塔、DIKW 认知模型）**：用梯形 `<polygon>` 自宽到窄堆叠，底部用中性或静谧蓝表示基座，顶层用赤陶表示稀缺高价值核心；右侧引出水平细线标注特征（如延迟/容量对比）。
* **同心圆圈层（内核向外扩展，如 Linux Ring 0~3、洋葱架构、安全纵深防御）**：从外到内绘制 3~4 个递增饱和度的 `<circle>`，最内环采用赤陶 `#FBF0EC` / `#D4846A`，各环上方错开标注环层职责，禁止文字压在圆周线上。

---

## 4. 演进时间线与路线图（SVG 模板）

适用场景：技术演进历程、多阶段学习路线、里程碑规划。采用**水平主轴 + 圆点锚标 + 上下交替卡片**避免相邻节点文字互相挤压：

```xml
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 760 236" width="100%">
  <!-- 时间主轴 -->
  <line x1="48" y1="118" x2="712" y2="118" stroke="#D4D1C8" stroke-width="3" stroke-linecap="round"/>

  <!-- 节点 1（上方） -->
  <circle cx="116" cy="118" r="7" fill="#FFFFFF" stroke="#244F7A" stroke-width="2.5"/>
  <line x1="116" y1="111" x2="116" y2="86" stroke="#8FB0CE" stroke-width="1.5"/>
  <rect x="44" y="24" width="144" height="62" rx="8" fill="#F1F6FA" stroke="#8FB0CE" stroke-width="1.25"/>
  <text x="116" y="46" font-family="ui-monospace, monospace" font-size="10.5" font-weight="600" fill="#244F7A" text-anchor="middle">阶段 1 · 基础夯实</text>
  <text x="116" y="66" font-family="system-ui, sans-serif" font-size="11.5" fill="#1A1917" text-anchor="middle">语法与核心原语</text>

  <!-- 节点 2（下方） -->
  <circle cx="292" cy="118" r="7" fill="#FFFFFF" stroke="#2D6A4F" stroke-width="2.5"/>
  <line x1="292" y1="125" x2="292" y2="150" stroke="#74B496" stroke-width="1.5"/>
  <rect x="220" y="150" width="144" height="62" rx="8" fill="#EEF7F2" stroke="#74B496" stroke-width="1.25"/>
  <text x="292" y="172" font-family="ui-monospace, monospace" font-size="10.5" font-weight="600" fill="#1E523A" text-anchor="middle">阶段 2 · 模型协同</text>
  <text x="292" y="192" font-family="system-ui, sans-serif" font-size="11.5" fill="#1A1917" text-anchor="middle">多模态与工具调用</text>

  <!-- 节点 3（上方） -->
  <circle cx="468" cy="118" r="7" fill="#FFFFFF" stroke="#5B4B8A" stroke-width="2.5"/>
  <line x1="468" y1="111" x2="468" y2="86" stroke="#A799CC" stroke-width="1.5"/>
  <rect x="396" y="24" width="144" height="62" rx="8" fill="#F4F1FA" stroke="#A799CC" stroke-width="1.25"/>
  <text x="468" y="46" font-family="ui-monospace, monospace" font-size="10.5" font-weight="600" fill="#46386F" text-anchor="middle">阶段 3 · 工程治理</text>
  <text x="468" y="66" font-family="system-ui, sans-serif" font-size="11.5" fill="#1A1917" text-anchor="middle">上下文压缩与容错</text>

  <!-- 节点 4（下方 · 当前焦点） -->
  <circle cx="644" cy="118" r="8" fill="#B54B2A" stroke="#FBF0EC" stroke-width="3"/>
  <line x1="644" y1="126" x2="644" y2="150" stroke="#D4846A" stroke-width="1.5"/>
  <rect x="572" y="150" width="144" height="62" rx="8" fill="#FBF0EC" stroke="#D4846A" stroke-width="1.5"/>
  <text x="644" y="172" font-family="ui-monospace, monospace" font-size="10.5" font-weight="600" fill="#9F3D1E" text-anchor="middle">阶段 4 · 生产验证</text>
  <text x="644" y="192" font-family="system-ui, sans-serif" font-size="11.5" fill="#1A1917" text-anchor="middle">观测评估与持续优化</text>
</svg>
```

---

## 5. 知识树与发散 / 收敛因果图要点

* **知识层级树**：根节点放在左侧焦点胶囊（`#FBF0EC`），用平滑三次贝塞尔枝线向右展开一级分支（文字直接加下划引导线自由排版，**无需每个叶子都套方框**），在末端用小圆点 `r="3"` + 说明文字呈现高信息密度。
* **因果鱼骨 / 汇聚图**：多条原因曲线汇聚向主干箭头（或一因发散向多果），主因用实线加粗、次因用细线，用颜色区分可控因素与外部约束。
