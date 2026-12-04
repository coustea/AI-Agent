# 视觉系统、XML 安全与防截断排版规范 (Visual System)

所有 SVG 图解均应遵循统一的暖白陶土协调色系、排版尺寸与 `SvgDiagramBlock` 安全约束，确保在亮色与暗色阅读界面中同样清晰锐利。

---

## 1. 语义调色板（与前端暖白陶土主题一致）

画布背景保持透明，**严禁在 SVG 内使用 `var(--...)`**，必须直接填入下表 HEX 色值：

| 语义角色 | 浅底填充 `fill` | 描边 `stroke` | 标题文字 `title` | 副标/说明 `subtext` | 典型用途 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **中性卡片** | `#FFFFFF` | `#D4D1C8` | `#1A1917` | `#66635C` | 常规组件、默认节点、白底标签胶囊 |
| **暖灰分组区** | `#F3F2EE` | `#D4D1C8` | `#1A1917` | `#66635C` | 虚线子系统分区、背景泳道、静态层 |
| **赤陶主强调** | `#FBF0EC` | `#D4846A` | `#9F3D1E` | `#B54B2A` | 核心引擎、焦点模块、关键状态、主路径 |
| **静谧蓝（信息/数据）** | `#F1F6FA` | `#8FB0CE` | `#244F7A` | `#3B6E9C` | 存储层、输入输出、客户端、协议报文 |
| **鼠尾草绿（成功/状态）** | `#EEF7F2` | `#74B496` | `#1E523A` | `#2D6A4F` | 正向收益、通过节点、堆区、收敛输出 |
| **暖琥珀（异步/缓冲）** | `#FBF6EA` | `#D9B468` | `#7A4807` | `#8A5309` | 队列缓冲、中间件、决策分支、栈/时序 |
| **柔靛紫（抽象/AI）** | `#F4F1FA` | `#A799CC` | `#46386F` | `#5B4B8A` | AI 模型、神经网络层、控制平面、元数据 |
| **警示红（错误/阻断）** | `#FCF2F1` | `#DE938C` | `#8C1E15` | `#9F251B` | 瓶颈、异常分支、内核限制、错误状态 |

辅助线条色：主连线 `#66635C`，次要虚线/坐标轴 `#928F87`，微弱标尺辅助线 `#E5E3DC`。

---

## 2. 通用 `<defs>` 复用片段

每张结构图/架构图建议在根元素内按需放入以下轻量定义（注意 `filter` 范围需给足负偏移，且最外层卡片距 `viewBox` 边界保留 `>= 20px` 边距以防阴影被裁切）：

```xml
<defs>
  <!-- 柔和暖调卡片阴影 -->
  <filter id="softShadow" x="-12%" y="-12%" width="128%" height="132%">
    <feDropShadow dx="0" dy="3" stdDeviation="6" flood-color="#1A1917" flood-opacity="0.06"/>
  </filter>

  <!-- 标准中性箭头与赤陶强调箭头 -->
  <marker id="arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
    <path d="M 0 1.5 L 8.5 5 L 0 8.5 z" fill="#66635C"/>
  </marker>
  <marker id="arrowAccent" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
    <path d="M 0 1.5 L 8.5 5 L 0 8.5 z" fill="#B54B2A"/>
  </marker>

  <!-- 重点卡片顶部赤陶色条渐变 -->
  <linearGradient id="terracottaBar" x1="0%" y1="0%" x2="100%" y2="0%">
    <stop offset="0%" stop-color="#B54B2A"/>
    <stop offset="100%" stop-color="#D4846A"/>
  </linearGradient>
</defs>
```

---

## 3. 字体、圆角与线宽标准

* **正文与标题字体**：`font-family="system-ui, -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'PingFang SC', 'Microsoft YaHei', sans-serif"`
* **代码 / 地址 / 位宽字体**：`font-family="ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace"`
* **字号层级**：
  * 图内主标题（如无必要可省略，直接放正文）：`15px`~`16px`，`font-weight="600"`，`fill="#1A1917"`
  * 卡片/节点标题：`13px`~`14px`，`font-weight="600"`
  * 副标题/职责说明：`11px`，`font-weight="normal"`，`fill="#66635C"`
  * 刻度/协议标签/微角标：`9.5px`~`10px`
* **圆角与线宽**：
  * 分组容器 `rx="12"`，虚线 `stroke-dasharray="5 4"`，`stroke-width="1.25"`
  * 主实体卡片 `rx="10"`，`stroke-width="1.5"`
  * 状态/连线胶囊 `rx="9999"` 或 `rx="5"`
  * 报文字段格 `rx="4"`
  * 主数据流连线 `stroke-width="1.75"`，辅助引导线 `stroke-width="1.25"`

---

## 4. 防重叠、防截断与严格 XML 自检

### ① 文本宽度的安全估算公式
由于前端通过 `<img>` 渲染静态 SVG，文字无法自动折行，必须在设计坐标时预留充足宽度：
* **单行视觉宽度估算**：`文本总宽度 ≈ 中文字符数 × fontSize + 英文与符号数 × (fontSize × 0.58)`
* **卡片最小宽度**：`cardWidth >= max(单行文本总宽度 + 32, 136)`（若标题左侧有 24×24 图标，还需额外加 `30px` 占位）。
* **多行显式换行**：超过 14 个汉字的说明优先拆成两行：
  ```xml
  <text x="20" y="46" font-size="11" fill="#66635C">
    <tspan x="20" dy="0">第一行精炼说明</tspan>
    <tspan x="20" dy="16">第二行补充细节</tspan>
  </text>
  ```

### ② 连线文字防压线
连线中点标注协议、条件（如 `HTTPS`、`命中缓存`、`是 / 否`）时，**必须先画一个遮罩底框再画文字**：
```xml
<rect x="230" y="54" width="68" height="20" rx="5" fill="#FAF9F6" stroke="#E5E3DC" stroke-width="1"/>
<text x="264" y="68" font-size="10" font-weight="500" fill="#66635C" text-anchor="middle">gRPC</text>
```

### ③ 严格 XML 检查表（`Blob` + `<img>` 模式禁区）
| 错误写法（会导致白屏） | 正确写法 |
| :--- | :--- |
| `<svg viewBox="0 0 800 400">`（缺少 `xmlns`） | `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 800 400" width="100%">` |
| `<text>Auth & Rate Limit</text>` | `<text>Auth &amp; Rate Limit</text>` |
| `<text>x < 10 && y > 0</text>` | `<text>x &lt; 10 &amp;&amp; y &gt; 0</text>` |
| `fill="var(--accent)"` | `fill="#B54B2A"` |
| `<rect x="0" y="0" width="800" height="400" stroke="#D4D1C8"/>` | 不画最外层整图描边外框，保持透明呼吸感 |
| `<script>...</script>` 或 `<image href="https://..."/>` | 内联代码禁止脚本与外链；需要交互时写独立 `/output/*.html` |
