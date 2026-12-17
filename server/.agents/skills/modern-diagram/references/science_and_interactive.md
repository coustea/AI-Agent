# AI 模型、数理学科原理图与交互式产物规范 (Science & Interactive)

覆盖三类高教学价值场景：AI/深度学习机制图解、数学/物理/自然科学定性原理图，以及写入 `/output/` 的独立 SVG 与单文件交互式 HTML 演示。

---

## 1. AI 与深度学习机制图解（SVG 模板）

适用场景：Transformer / Self-Attention、RAG 检索增强管道、扩散模型去噪、LoRA 微调分支等。
设计要点：
* **用颜色区分张量流向与可训练参数**：常规主干用中性/静谧蓝，关键权重或缩放机制用赤陶高亮，跳跃残差连接用外绕大弧线标出 `+`。
* **数学公式排版**：直接写 Unicode 上下标（如 `Q·Kᵀ / √dₖ`、`Softmax`），避免 SVG 内部嵌入复杂 LaTeX 解析器。

```xml
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 740 250" width="100%">
  <defs>
    <marker id="aiArrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto">
      <path d="M 0 1.5 L 8.5 5 L 0 8.5 z" fill="#66635C"/>
    </marker>
    <marker id="aiAccent" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto">
      <path d="M 0 1.5 L 8.5 5 L 0 8.5 z" fill="#B54B2A"/>
    </marker>
  </defs>

  <!-- 输入向量 Q, K, V -->
  <rect x="28" y="34" width="84" height="44" rx="8" fill="#F1F6FA" stroke="#8FB0CE" stroke-width="1.5"/>
  <text x="70" y="61" font-family="ui-monospace, monospace" font-size="14" font-weight="600" fill="#244F7A" text-anchor="middle">Query (Q)</text>

  <rect x="28" y="102" width="84" height="44" rx="8" fill="#F1F6FA" stroke="#8FB0CE" stroke-width="1.5"/>
  <text x="70" y="129" font-family="ui-monospace, monospace" font-size="14" font-weight="600" fill="#244F7A" text-anchor="middle">Key (K)</text>

  <rect x="28" y="170" width="84" height="44" rx="8" fill="#EEF7F2" stroke="#74B496" stroke-width="1.5"/>
  <text x="70" y="197" font-family="ui-monospace, monospace" font-size="14" font-weight="600" fill="#1E523A" text-anchor="middle">Value (V)</text>

  <!-- Q·Kᵀ 相似度矩阵 -->
  <path d="M 112 56 C 148 56, 148 80, 182 80" fill="none" stroke="#66635C" stroke-width="1.5" marker-end="url(#aiArrow)"/>
  <path d="M 112 124 C 148 124, 148 100, 182 100" fill="none" stroke="#66635C" stroke-width="1.5" marker-end="url(#aiArrow)"/>

  <rect x="188" y="62" width="126" height="56" rx="8" fill="#FFFFFF" stroke="#D4D1C8" stroke-width="1.5"/>
  <text x="251" y="86" font-family="ui-monospace, monospace" font-size="13" font-weight="600" fill="#1A1917" text-anchor="middle">MatMul (Q·Kᵀ)</text>
  <text x="251" y="104" font-family="system-ui, sans-serif" font-size="10.5" fill="#66635C" text-anchor="middle">计算 token 间相关性</text>

  <!-- Scale + Mask + Softmax -->
  <path d="M 314 90 L 354 90" fill="none" stroke="#66635C" stroke-width="1.5" marker-end="url(#aiArrow)"/>
  <rect x="358" y="62" width="132" height="56" rx="8" fill="#FBF0EC" stroke="#D4846A" stroke-width="1.5"/>
  <text x="424" y="86" font-family="ui-monospace, monospace" font-size="12.5" font-weight="600" fill="#9F3D1E" text-anchor="middle">Scale (÷ √dₖ)</text>
  <text x="424" y="105" font-family="system-ui, sans-serif" font-size="10.5" fill="#B54B2A" text-anchor="middle">Softmax 归一化权重</text>

  <!-- 加权求和 -->
  <path d="M 490 90 C 522 90, 522 124, 548 124" fill="none" stroke="#B54B2A" stroke-width="1.75" marker-end="url(#aiAccent)"/>
  <path d="M 112 192 C 360 192, 480 192, 548 144" fill="none" stroke="#2D6A4F" stroke-width="1.5" marker-end="url(#aiArrow)"/>

  <rect x="552" y="100" width="156" height="68" rx="10" fill="#F4F1FA" stroke="#A799CC" stroke-width="1.5"/>
  <text x="630" y="128" font-family="system-ui, sans-serif" font-size="13" font-weight="600" fill="#46386F" text-anchor="middle">加权聚合输出</text>
  <text x="630" y="148" font-family="ui-monospace, monospace" font-size="11" fill="#5B4B8A" text-anchor="middle">Attention(Q,K,V)</text>
</svg>
```

---

## 2. 数学、物理与自然科学定性原理示意图

> **重要边界**：需要用真实数据集绘制柱状图、折线图或散点图时，按 `html_diagrams.md` 第 5 节使用内联 HTML/SVG；仅当讲解**定性原理**（几何辅助线、导数切线与定积分面积、牛顿受力矢量分解、光路折射、电路与化学反应能垒）时，使用原生 SVG 绘制：

```xml
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 560 280" width="100%">
  <defs>
    <marker id="mathAxis" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto">
      <path d="M 0 1.5 L 8.5 5 L 0 8.5 z" fill="#66635C"/>
    </marker>
    <marker id="tanArrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="5" markerHeight="5" orient="auto">
      <path d="M 0 1.5 L 8.5 5 L 0 8.5 z" fill="#B54B2A"/>
    </marker>
  </defs>

  <!-- 积分阴影面积（置于曲线下方） -->
  <path d="M 140 226 L 140 184 Q 230 146 320 82 L 320 226 Z" fill="#F1F6FA"/>

  <!-- 坐标轴 -->
  <line x1="60" y1="226" x2="496" y2="226" stroke="#66635C" stroke-width="1.5" marker-end="url(#mathAxis)"/>
  <line x1="88" y1="252" x2="88" y2="28" stroke="#66635C" stroke-width="1.5" marker-end="url(#mathAxis)"/>
  <text x="504" y="230" font-family="ui-monospace, monospace" font-size="12" fill="#1A1917">x</text>
  <text x="88" y="20" font-family="ui-monospace, monospace" font-size="12" fill="#1A1917" text-anchor="middle">y</text>

  <!-- 函数曲线 y = f(x) -->
  <path d="M 96 200 Q 250 162 424 44" fill="none" stroke="#244F7A" stroke-width="2.5" stroke-linecap="round"/>
  <text x="432" y="50" font-family="ui-monospace, monospace" font-size="12" font-weight="600" fill="#244F7A">y = f(x)</text>

  <!-- 积分区间边界与标注 -->
  <line x1="140" y1="184" x2="140" y2="226" stroke="#8FB0CE" stroke-width="1.25" stroke-dasharray="3 3"/>
  <line x1="320" y1="82" x2="320" y2="226" stroke="#8FB0CE" stroke-width="1.25" stroke-dasharray="3 3"/>
  <text x="140" y="244" font-family="ui-monospace, monospace" font-size="11" fill="#66635C" text-anchor="middle">a</text>
  <text x="320" y="244" font-family="ui-monospace, monospace" font-size="11" fill="#66635C" text-anchor="middle">b</text>
  <text x="240" y="182" font-family="system-ui, sans-serif" font-size="11.5" font-weight="600" fill="#244F7A" text-anchor="middle">定积分面积 ∫ f(x)dx</text>

  <!-- 切点 P 与切线 -->
  <line x1="180" y1="172" x2="352" y2="96" stroke="#B54B2A" stroke-width="1.75" marker-end="url(#tanArrow)"/>
  <circle cx="256" cy="138" r="5" fill="#B54B2A"/>
  <text x="242" y="122" font-family="system-ui, sans-serif" font-size="11" font-weight="600" fill="#9F3D1E" text-anchor="end">切点斜率 f'(x₀)</text>
</svg>
```

---

## 3. 交互式原理演示与独立文件导出（内联 ` ```html ` vs `/output/`）

默认直接在对话正文中输出内联 **` ```html `**（推荐，含单步推演与滑块调参）、**` ```svg `** 或 **` ```mermaid `**，无需落盘。仅在以下情况写入工作区 `/output/`：
1. 用户明确要求**导出/下载独立 `.html` 演示网页或 `.svg` 源文件**；
2. 演示体量庞大（多视图联动、大段模拟器代码），需要宽阔的独立工作区预览窗口。

### 独立交互 HTML 规范（适配前端共享 `HtmlSandboxFrame`）
* **零外部网络请求**：禁止 `<script src="https://...">`、外链字体与外部图片，使用单文件内联 `<style>` + 原生 `<script>` + 内联 SVG DOM。
* **亮/暗主题自适应**：直接使用宿主自动注入的 Mentorly CSS 语义变量（`var(--bg)`、`var(--card)`、`var(--fg)`、`var(--accent)`、`var(--tone-*)`，见 `visual_system.md`），无需硬编码纯白底色；常规内联演示直接参考 `html_diagrams.md` 第 4 节输出精简片段即可。

最小独立文件 `/output/*.html` 模板：
```html
<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>交互式原理解析</title>
  <style>
    body { margin: 0; padding: 24px; background: var(--bg, #FAF9F6); color: var(--fg, #1A1917); font-family: var(--font-sans, system-ui, sans-serif); }
    .controls { display: flex; gap: 12px; align-items: center; margin-bottom: 16px; }
    button { background: var(--accent, #B54B2A); color: #FFFFFF; border: 0; border-radius: 8px; padding: 6px 14px; cursor: pointer; }
    svg { width: 100%; max-width: 760px; display: block; }
  </style>
</head>
<body>
  <div class="controls">
    <label>参数：<input id="param" type="range" min="1" max="10" value="4" /></label>
    <span id="readout">4</span>
  </div>
  <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 600 120">
    <rect id="bar" x="40" y="36" width="160" height="44" rx="8" fill="var(--accent-soft, #FBF0EC)" stroke="var(--accent-border, #D4846A)" stroke-width="1.5"/>
    <text id="label" x="56" y="63" font-size="13" fill="var(--accent-fg, #9F3D1E)">当前参数值：4</text>
  </svg>
  <script>
    const input = document.getElementById("param");
    const readout = document.getElementById("readout");
    const bar = document.getElementById("bar");
    const label = document.getElementById("label");
    input.addEventListener("input", () => {
      readout.textContent = input.value;
      bar.setAttribute("width", String(Number(input.value) * 40));
      label.textContent = "当前参数值：" + input.value;
    });
  </script>
</body>
</html>
```

### 导出文件校验（写入 `/output/` 后按需执行）
* 校验 `.svg` 是否为合法 XML：
  ```bash
  .venv/bin/python -c "import xml.etree.ElementTree as ET; ET.parse('output/diagram.svg')"
  ```
* 复杂导出图如需确认最终排版效果，可将其渲染为图片后调用 `review` 视觉工具检查是否存在重叠或裁切。
