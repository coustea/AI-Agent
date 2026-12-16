# 协议报文、内存布局与指针数据结构规范 (Structures & Protocols)

涵盖计算机底层的三类高精度图解：网络协议位级帧结构、进程虚拟内存/栈帧布局、链表/树/哈希表指针结构。

> **载体优先级**：
> - **32-bit 协议报文标尺 & 进程虚拟内存/栈帧**：优先使用内联 **` ```html `**（`grid-template-columns: repeat(32, 1fr)` 与 Flexbox 垂直堆叠，零手算像素、支持悬浮字段说明与亮/暗双主题，见 `html_diagrams.md` 第 3 节）。
> - **复杂曲线指针图（链表插入断链/红黑树/哈希拉链）**：可在 **` ```html `** 中内嵌 `<svg>`（可用 `var(--...)` 适配暗黑模式并支持单步演进），或直接使用下方纯净 **` ```svg `** 模板。

---

## 1. 网络协议报文与帧结构（0~31 位标尺）

设计要点：
* 以 `32-bit`（4 字节）为一行基准，主体宽 `660px`（每 1-bit 约 `20.6px`），左侧留 `28px` 边距，画布透明无外框。
* 顶部给出 `0, 4, 8, 15 16, 24, 31` 位标尺刻度与微弱辅助线；关键字段与标志位用低饱和语义底色高亮。

```xml
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 720 356" width="100%">
  <!-- 顶部 0~31 位标尺 -->
  <g font-family="ui-monospace, monospace" font-size="10.5" fill="#66635C" text-anchor="middle">
    <text x="30" y="28">0</text>
    <text x="112" y="28">4</text>
    <text x="195" y="28">8</text>
    <text x="360" y="28">15 16</text>
    <text x="525" y="28">24</text>
    <text x="690" y="28">31</text>
    <line x1="30" y1="36" x2="690" y2="36" stroke="#D4D1C8" stroke-width="1" stroke-dasharray="2 2"/>
  </g>

  <!-- Row 1: 源端口 + 目的端口 -->
  <g transform="translate(30, 44)">
    <rect x="0" y="0" width="326" height="46" rx="5" fill="#F1F6FA" stroke="#8FB0CE" stroke-width="1.5"/>
    <text x="163" y="22" font-family="system-ui, sans-serif" font-size="12.5" font-weight="600" fill="#244F7A" text-anchor="middle">源端口 (Source Port, 16 bits)</text>
    <text x="163" y="38" font-family="ui-monospace, monospace" font-size="10" fill="#3B6E9C" text-anchor="middle">示例: 54321</text>

    <rect x="334" y="0" width="326" height="46" rx="5" fill="#F1F6FA" stroke="#8FB0CE" stroke-width="1.5"/>
    <text x="497" y="22" font-family="system-ui, sans-serif" font-size="12.5" font-weight="600" fill="#244F7A" text-anchor="middle">目的端口 (Destination Port, 16 bits)</text>
    <text x="497" y="38" font-family="ui-monospace, monospace" font-size="10" fill="#3B6E9C" text-anchor="middle">示例: 443 (HTTPS)</text>
  </g>

  <!-- Row 2: 序号 -->
  <g transform="translate(30, 98)">
    <rect x="0" y="0" width="660" height="46" rx="5" fill="#EEF7F2" stroke="#74B496" stroke-width="1.5"/>
    <text x="330" y="28" font-family="system-ui, sans-serif" font-size="12.5" font-weight="600" fill="#1E523A" text-anchor="middle">序号 (Sequence Number, 32 bits) — 标识本段数据首字节偏移</text>
  </g>

  <!-- Row 3: 确认号 -->
  <g transform="translate(30, 152)">
    <rect x="0" y="0" width="660" height="46" rx="5" fill="#FBF6EA" stroke="#D9B468" stroke-width="1.5"/>
    <text x="330" y="28" font-family="system-ui, sans-serif" font-size="12.5" font-weight="600" fill="#7A4807" text-anchor="middle">确认号 (Acknowledgment Number, 32 bits) — 期望收到的下一字节序号</text>
  </g>

  <!-- Row 4: 数据偏移 + 保留 + 标志位 + 窗口 -->
  <g transform="translate(30, 206)">
    <rect x="0" y="0" width="82" height="48" rx="4" fill="#FFFFFF" stroke="#D4D1C8" stroke-width="1.5"/>
    <text x="41" y="22" font-family="system-ui, sans-serif" font-size="11" font-weight="600" fill="#1A1917" text-anchor="middle">数据偏移</text>
    <text x="41" y="38" font-family="ui-monospace, monospace" font-size="9.5" fill="#66635C" text-anchor="middle">4 bits</text>

    <rect x="88" y="0" width="76" height="48" rx="4" fill="#F3F2EE" stroke="#D4D1C8" stroke-width="1.5"/>
    <text x="126" y="22" font-family="system-ui, sans-serif" font-size="11" font-weight="600" fill="#66635C" text-anchor="middle">保留位</text>
    <text x="126" y="38" font-family="ui-monospace, monospace" font-size="9.5" fill="#66635C" text-anchor="middle">6 bits</text>

    <rect x="170" y="0" width="212" height="48" rx="5" fill="#FBF0EC" stroke="#D4846A" stroke-width="1.5"/>
    <text x="276" y="19" font-family="system-ui, sans-serif" font-size="11" font-weight="600" fill="#9F3D1E" text-anchor="middle">控制标志位 (Flags, 6 bits)</text>
    <text x="276" y="37" font-family="ui-monospace, monospace" font-size="9.5" font-weight="bold" fill="#B54B2A" text-anchor="middle">URG · ACK · PSH · RST · SYN · FIN</text>

    <rect x="388" y="0" width="272" height="48" rx="5" fill="#F4F1FA" stroke="#A799CC" stroke-width="1.5"/>
    <text x="524" y="22" font-family="system-ui, sans-serif" font-size="12" font-weight="600" fill="#46386F" text-anchor="middle">窗口大小 (Window Size, 16 bits)</text>
    <text x="524" y="38" font-family="system-ui, sans-serif" font-size="10" fill="#5B4B8A" text-anchor="middle">接收端流量控制滑动窗口</text>
  </g>

  <!-- Row 5: 校验和 + 紧急指针 -->
  <g transform="translate(30, 262)">
    <rect x="0" y="0" width="326" height="44" rx="5" fill="#FFFFFF" stroke="#D4D1C8" stroke-width="1.5"/>
    <text x="163" y="27" font-family="system-ui, sans-serif" font-size="12" font-weight="600" fill="#1A1917" text-anchor="middle">校验和 (Checksum, 16 bits)</text>

    <rect x="334" y="0" width="326" height="44" rx="5" fill="#FFFFFF" stroke="#D4D1C8" stroke-width="1.5"/>
    <text x="497" y="27" font-family="system-ui, sans-serif" font-size="12" font-weight="600" fill="#1A1917" text-anchor="middle">紧急指针 (Urgent Pointer, 16 bits)</text>
  </g>

  <text x="360" y="334" font-family="system-ui, sans-serif" font-size="11" fill="#66635C" text-anchor="middle">标准 TCP 固定首部为 20 字节（5 行 × 32-bit），不含可选项（Options）</text>
</svg>
```

---

## 2. 进程虚拟内存与栈帧布局

设计要点：
* **左侧十六进制地址轴**：顶部标 `0xFFFFFFFF (高地址)`，底部标 `0x00000000 (低地址)`，与虚线刻度对齐。
* **右侧生长方向指示**：用户栈区向下增长 `↓`（`#B54B2A`），动态堆区向上增长 `↑`（`#2D6A4F`），中间共享映射区用虚线描边体现弹性扩展边界。

```xml
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 680 436" width="100%">
  <defs>
    <marker id="downArrow" viewBox="0 0 10 10" refX="7" refY="5" markerWidth="6" markerHeight="6" orient="auto">
      <path d="M 0 1.5 L 8.5 5 L 0 8.5 z" fill="#B54B2A"/>
    </marker>
    <marker id="upArrow" viewBox="0 0 10 10" refX="7" refY="5" markerWidth="6" markerHeight="6" orient="auto">
      <path d="M 0 1.5 L 8.5 5 L 0 8.5 z" fill="#2D6A4F"/>
    </marker>
  </defs>

  <!-- 左侧地址标尺 -->
  <g transform="translate(24, 24)">
    <line x1="94" y1="8" x2="94" y2="380" stroke="#D4D1C8" stroke-width="1.5" stroke-dasharray="3 3"/>
    <text x="82" y="14" font-family="ui-monospace, monospace" font-size="11" fill="#1A1917" text-anchor="end">0xFFFFFFFF</text>
    <text x="82" y="29" font-family="system-ui, sans-serif" font-size="9.5" fill="#66635C" text-anchor="end">高地址</text>
    <text x="82" y="378" font-family="ui-monospace, monospace" font-size="11" fill="#1A1917" text-anchor="end">0x00000000</text>
    <text x="82" y="393" font-family="system-ui, sans-serif" font-size="9.5" fill="#66635C" text-anchor="end">低地址</text>
  </g>

  <!-- 中央内存主柱 -->
  <g transform="translate(144, 24)">
    <rect x="0" y="0" width="368" height="54" rx="8" fill="#FCF2F1" stroke="#DE938C" stroke-width="1.5"/>
    <text x="184" y="24" font-family="system-ui, sans-serif" font-size="13" font-weight="600" fill="#8C1E15" text-anchor="middle">内核空间 (Kernel Space)</text>
    <text x="184" y="42" font-family="system-ui, sans-serif" font-size="10.5" fill="#9F251B" text-anchor="middle">用户态不可直接访问 (Ring 0)</text>

    <rect x="0" y="64" width="368" height="64" rx="8" fill="#FBF0EC" stroke="#D4846A" stroke-width="1.5"/>
    <text x="184" y="91" font-family="system-ui, sans-serif" font-size="13" font-weight="600" fill="#9F3D1E" text-anchor="middle">用户栈区 (Stack)</text>
    <text x="184" y="110" font-family="system-ui, sans-serif" font-size="10.5" fill="#B54B2A" text-anchor="middle">局部变量、函数栈帧、返回地址</text>

    <line x1="398" y1="74" x2="398" y2="122" stroke="#B54B2A" stroke-width="2" marker-end="url(#downArrow)"/>
    <text x="412" y="102" font-family="system-ui, sans-serif" font-size="11" font-weight="600" fill="#B54B2A">向下增长 ↓</text>

    <rect x="0" y="138" width="368" height="48" rx="8" fill="#F3F2EE" stroke="#D4D1C8" stroke-width="1.5" stroke-dasharray="4 4"/>
    <text x="184" y="160" font-family="system-ui, sans-serif" font-size="12" font-weight="600" fill="#1A1917" text-anchor="middle">共享映射区 (mmap)</text>
    <text x="184" y="176" font-family="system-ui, sans-serif" font-size="10" fill="#66635C" text-anchor="middle">动态链接库、文件映射、共享内存</text>

    <line x1="398" y1="252" x2="398" y2="204" stroke="#2D6A4F" stroke-width="2" marker-end="url(#upArrow)"/>
    <text x="412" y="232" font-family="system-ui, sans-serif" font-size="11" font-weight="600" fill="#2D6A4F">向上增长 ↑</text>

    <rect x="0" y="196" width="368" height="62" rx="8" fill="#EEF7F2" stroke="#74B496" stroke-width="1.5"/>
    <text x="184" y="222" font-family="system-ui, sans-serif" font-size="13" font-weight="600" fill="#1E523A" text-anchor="middle">动态堆区 (Heap)</text>
    <text x="184" y="241" font-family="system-ui, sans-serif" font-size="10.5" fill="#2D6A4F" text-anchor="middle">malloc / new 动态按需分配</text>

    <rect x="0" y="268" width="368" height="54" rx="8" fill="#F4F1FA" stroke="#A799CC" stroke-width="1.5"/>
    <text x="184" y="291" font-family="system-ui, sans-serif" font-size="12.5" font-weight="600" fill="#46386F" text-anchor="middle">数据段 (.data / .bss)</text>
    <text x="184" y="309" font-family="system-ui, sans-serif" font-size="10.5" fill="#5B4B8A" text-anchor="middle">已初始化与未初始化全局 / 静态变量</text>

    <rect x="0" y="332" width="368" height="52" rx="8" fill="#F1F6FA" stroke="#8FB0CE" stroke-width="1.5"/>
    <text x="184" y="354" font-family="system-ui, sans-serif" font-size="12.5" font-weight="600" fill="#244F7A" text-anchor="middle">代码段 (.text, 只读)</text>
    <text x="184" y="372" font-family="system-ui, sans-serif" font-size="10.5" fill="#3B6E9C" text-anchor="middle">编译后的机器指令与常量字面量</text>
  </g>
</svg>
```

---

## 3. 数据结构与贝塞尔指针图（链表 / 树 / 哈希桶）

设计要点：
* **复合节点**：单个节点拆分为 `[ 数据域 Data | 指针域 Next ]` 两格，中间加竖线分隔，下方可挂浅色等宽地址注释（如 `0x1040`）。
* **指针起点与终点**：从指针域中心的实心圆点（`r="4"`）出发，用平滑三次贝塞尔曲线或带弧度指针线指向目标节点左边缘；原位/断链指针修改用虚线对照新指针（赤陶强调色）。
* **`NULL` 终止符**：采用标准接地符号或小胶囊标注 `NULL`。

```xml
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 720 190" width="100%">
  <defs>
    <marker id="ptrArrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto">
      <path d="M 0 1.5 L 8.5 5 L 0 8.5 z" fill="#244F7A"/>
    </marker>
    <marker id="newPtr" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto">
      <path d="M 0 1.5 L 8.5 5 L 0 8.5 z" fill="#B54B2A"/>
    </marker>
  </defs>

  <!-- head 游离指针标签 -->
  <text x="48" y="64" font-family="ui-monospace, monospace" font-size="12" font-weight="600" fill="#9F3D1E" text-anchor="middle">head</text>
  <path d="M 68 60 L 106 60" fill="none" stroke="#B54B2A" stroke-width="1.75" marker-end="url(#newPtr)"/>

  <!-- Node A (0x1000) -->
  <g transform="translate(114, 34)">
    <rect x="0" y="0" width="116" height="52" rx="8" fill="#FFFFFF" stroke="#8FB0CE" stroke-width="1.5"/>
    <line x1="72" y1="0" x2="72" y2="52" stroke="#8FB0CE" stroke-width="1.25"/>
    <text x="36" y="31" font-family="ui-monospace, monospace" font-size="14" font-weight="600" fill="#1A1917" text-anchor="middle">12</text>
    <circle cx="94" cy="26" r="4.5" fill="#244F7A"/>
    <text x="58" y="70" font-family="ui-monospace, monospace" font-size="10" fill="#66635C" text-anchor="middle">0x1000</text>
  </g>

  <!-- 指针 A -> 新插入节点 B (赤陶高亮插入路径) -->
  <path d="M 208 60 C 234 60, 228 118, 266 118" fill="none" stroke="#B54B2A" stroke-width="1.75" marker-end="url(#newPtr)"/>
  <!-- 原指针 A -> C (已断开虚线) -->
  <path d="M 214 54 C 266 28, 366 28, 424 54" fill="none" stroke="#928F87" stroke-width="1.25" stroke-dasharray="4 3" marker-end="url(#ptrArrow)"/>
  <rect x="282" y="16" width="84" height="20" rx="5" fill="#FAF9F6" stroke="#E5E3DC"/>
  <text x="324" y="30" font-family="system-ui, sans-serif" font-size="10" fill="#66635C" text-anchor="middle">原指针断开</text>

  <!-- 新插入节点 Node B (0x2080) -->
  <g transform="translate(274, 92)">
    <rect x="0" y="0" width="116" height="52" rx="8" fill="#FBF0EC" stroke="#D4846A" stroke-width="1.5"/>
    <line x1="72" y1="0" x2="72" y2="52" stroke="#D4846A" stroke-width="1.25"/>
    <text x="36" y="31" font-family="ui-monospace, monospace" font-size="14" font-weight="600" fill="#9F3D1E" text-anchor="middle">25</text>
    <circle cx="94" cy="26" r="4.5" fill="#B54B2A"/>
    <text x="58" y="70" font-family="ui-monospace, monospace" font-size="10" fill="#B54B2A" text-anchor="middle">新节点 0x2080</text>
  </g>

  <!-- 指针 B -> C -->
  <path d="M 368 118 C 396 118, 392 60, 424 60" fill="none" stroke="#B54B2A" stroke-width="1.75" marker-end="url(#newPtr)"/>

  <!-- Node C (0x1040) -->
  <g transform="translate(432, 34)">
    <rect x="0" y="0" width="116" height="52" rx="8" fill="#FFFFFF" stroke="#8FB0CE" stroke-width="1.5"/>
    <line x1="72" y1="0" x2="72" y2="52" stroke="#8FB0CE" stroke-width="1.25"/>
    <text x="36" y="31" font-family="ui-monospace, monospace" font-size="14" font-weight="600" fill="#1A1917" text-anchor="middle">37</text>
    <circle cx="94" cy="26" r="4.5" fill="#244F7A"/>
    <text x="58" y="70" font-family="ui-monospace, monospace" font-size="10" fill="#66635C" text-anchor="middle">0x1040</text>
  </g>

  <!-- 指针 C -> NULL -->
  <path d="M 526 60 L 606 60" fill="none" stroke="#244F7A" stroke-width="1.75" marker-end="url(#ptrArrow)"/>
  <rect x="614" y="45" width="60" height="30" rx="9999" fill="#F3F2EE" stroke="#D4D1C8"/>
  <text x="644" y="64" font-family="ui-monospace, monospace" font-size="11" font-weight="600" fill="#66635C" text-anchor="middle">NULL</text>
</svg>
```
