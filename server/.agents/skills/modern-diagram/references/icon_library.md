# 跨领域纯 SVG 24×24 微图标库 (Icon Library)

生成组件卡片、流程图节点或学科示意图时，在标题左侧或节点中心嵌入以下标准 `24×24` 视口纯矢量微图标，避免整张图退化为“纯文字白方框”。

> **嵌入方式**：所有图标均按 `0 0 24 24` 坐标设计，直接拷贝内部 `<rect>`/`<path>`/`<circle>`/`<line>`，并用 `<g transform="translate(X, Y) scale(0.75)" ...>` 缩放到 `18×18` 放入卡片左上角（无需嵌套内层 `<svg>`，确保最简洁高效）。

```xml
<!-- 卡片左上角嵌入示例（卡片坐标 x=40, y=30） -->
<g transform="translate(40, 30)">
  <rect x="0" y="0" width="188" height="72" rx="10" fill="#FFFFFF" stroke="#D4D1C8" stroke-width="1.5" filter="url(#softShadow)"/>
  <g transform="translate(14, 16) scale(0.75)" stroke="#244F7A" stroke-width="2" fill="none" stroke-linecap="round" stroke-linejoin="round">
    <ellipse cx="12" cy="5" rx="9" ry="3"/>
    <path d="M21 12c0 1.66-4 3-9 3s-9-1.34-9-3"/>
    <path d="M3 5v14c0 1.66 4 3 9 3s9-1.34 9-3V5"/>
  </g>
  <text x="40" y="30" font-family="system-ui, sans-serif" font-size="13" font-weight="600" fill="#1A1917">关系型数据库</text>
  <text x="40" y="50" font-family="system-ui, sans-serif" font-size="11" fill="#66635C">持久化与事务存储</text>
</g>
```

---

## 一、计算与系统架构图标

### 1. 服务器 / 算力节点 (`icon-server`)
```xml
<g stroke="#B54B2A" stroke-width="1.8" fill="none" stroke-linecap="round" stroke-linejoin="round">
  <rect x="2" y="2" width="20" height="8" rx="2"/>
  <rect x="2" y="14" width="20" height="8" rx="2"/>
  <line x1="6" y1="6" x2="6.01" y2="6"/>
  <line x1="6" y1="18" x2="6.01" y2="18"/>
</g>
```

### 2. 数据库 / 存储 (`icon-database`)
```xml
<g stroke="#244F7A" stroke-width="1.8" fill="none" stroke-linecap="round" stroke-linejoin="round">
  <ellipse cx="12" cy="5" rx="9" ry="3"/>
  <path d="M21 12c0 1.66-4 3-9 3s-9-1.34-9-3"/>
  <path d="M3 5v14c0 1.66 4 3 9 3s9-1.34 9-3V5"/>
</g>
```

### 3. 云服务 / 网关网络 (`icon-cloud`)
```xml
<g stroke="#244F7A" stroke-width="1.8" fill="none" stroke-linecap="round" stroke-linejoin="round">
  <path d="M17.5 19H9a7 7 0 1 1 6.71-9h1.79a4.5 4.5 0 1 1 0 9Z"/>
</g>
```

### 4. 客户端 / 浏览器 (`icon-client`)
```xml
<g stroke="#66635C" stroke-width="1.8" fill="none" stroke-linecap="round" stroke-linejoin="round">
  <rect x="2" y="3" width="20" height="14" rx="2"/>
  <line x1="8" y1="21" x2="16" y2="21"/>
  <line x1="12" y1="17" x2="12" y2="21"/>
</g>
```

### 5. 消息队列 / 缓冲管道 (`icon-queue`)
```xml
<g stroke="#8A5309" stroke-width="1.8" fill="none" stroke-linecap="round" stroke-linejoin="round">
  <rect x="2" y="5" width="4" height="14" rx="1"/>
  <rect x="10" y="5" width="4" height="14" rx="1"/>
  <rect x="18" y="5" width="4" height="14" rx="1"/>
  <path d="M6 12h4m4 0h4"/>
</g>
```

### 6. CPU / 处理器 (`icon-cpu`)
```xml
<g stroke="#5B4B8A" stroke-width="1.8" fill="none" stroke-linecap="round" stroke-linejoin="round">
  <rect x="4" y="4" width="16" height="16" rx="2"/>
  <rect x="9" y="9" width="6" height="6"/>
  <line x1="9" y1="1" x2="9" y2="4"/>
  <line x1="15" y1="1" x2="15" y2="4"/>
  <line x1="9" y1="20" x2="9" y2="23"/>
  <line x1="15" y1="20" x2="15" y2="23"/>
  <line x1="20" y1="9" x2="23" y2="9"/>
  <line x1="20" y1="14" x2="23" y2="14"/>
  <line x1="1" y1="9" x2="4" y2="9"/>
  <line x1="1" y1="14" x2="4" y2="14"/>
</g>
```

### 7. 内存与缓存 (`icon-memory`)
```xml
<g stroke="#B54B2A" stroke-width="1.8" fill="none" stroke-linecap="round" stroke-linejoin="round">
  <rect x="2" y="5" width="20" height="11" rx="2"/>
  <path d="M6 19v-3M10 19v-3M14 19v-3M18 19v-3"/>
</g>
```

### 8. 终端 / 代码执行 (`icon-terminal`)
```xml
<g stroke="#1A1917" stroke-width="1.8" fill="none" stroke-linecap="round" stroke-linejoin="round">
  <polyline points="4 17 10 11 4 5"/>
  <line x1="12" y1="19" x2="20" y2="19"/>
</g>
```

---

## 二、安全、协作与消息图标

### 9. 鉴权 / 加密锁 (`icon-lock`)
```xml
<g stroke="#2D6A4F" stroke-width="1.8" fill="none" stroke-linecap="round" stroke-linejoin="round">
  <rect x="3" y="11" width="18" height="11" rx="2"/>
  <path d="M7 11V7a5 5 0 0 1 10 0v4"/>
</g>
```

### 10. 用户 / 角色主体 (`icon-user`)
```xml
<g stroke="#66635C" stroke-width="1.8" fill="none" stroke-linecap="round" stroke-linejoin="round">
  <circle cx="12" cy="8" r="4"/>
  <path d="M4 20c0-3.5 3.6-6 8-6s8 2.5 8 6"/>
</g>
```

### 11. 文档 / 知识片段 (`icon-document`)
```xml
<g stroke="#244F7A" stroke-width="1.8" fill="none" stroke-linecap="round" stroke-linejoin="round">
  <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/>
  <polyline points="14 2 14 8 20 8"/>
  <line x1="8" y1="13" x2="16" y2="13"/>
  <line x1="8" y1="17" x2="14" y2="17"/>
</g>
```

### 12. 消息 / 事件通知 (`icon-message`)
```xml
<g stroke="#8A5309" stroke-width="1.8" fill="none" stroke-linecap="round" stroke-linejoin="round">
  <path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/>
</g>
```

---

## 三、通用教学、逻辑与状态图标

### 13. 检索 / 放大镜 (`icon-search`)
```xml
<g stroke="#244F7A" stroke-width="1.8" fill="none" stroke-linecap="round" stroke-linejoin="round">
  <circle cx="11" cy="11" r="7"/>
  <line x1="21" y1="21" x2="16.65" y2="16.65"/>
</g>
```

### 14. 核心洞察 / 灵感 (`icon-insight`)
```xml
<g stroke="#8A5309" stroke-width="1.8" fill="none" stroke-linecap="round" stroke-linejoin="round">
  <path d="M9 18h6M10 22h4"/>
  <path d="M15.09 14c.18-.98.65-1.74 1.41-2.5A4.65 4.65 0 0 0 18 8 6 6 0 0 0 6 8c0 1 .23 2.23 1.5 3.5A4.61 4.61 0 0 1 8.91 14"/>
</g>
```

### 15. 条件分支 / 路由 (`icon-branch`)
```xml
<g stroke="#B54B2A" stroke-width="1.8" fill="none" stroke-linecap="round" stroke-linejoin="round">
  <circle cx="6" cy="6" r="3"/>
  <circle cx="18" cy="6" r="3"/>
  <circle cx="6" cy="18" r="3"/>
  <path d="M6 9v6"/>
  <path d="M18 9c0 4.5-12 1.5-12 6"/>
</g>
```

### 16. 时钟 / 耗时与阶段 (`icon-clock`)
```xml
<g stroke="#66635C" stroke-width="1.8" fill="none" stroke-linecap="round" stroke-linejoin="round">
  <circle cx="12" cy="12" r="9"/>
  <polyline points="12 7 12 12 15.5 14"/>
</g>
```

### 17. 校验通过 (`icon-check`)
```xml
<g stroke="#2D6A4F" stroke-width="1.8" fill="none" stroke-linecap="round" stroke-linejoin="round">
  <circle cx="12" cy="12" r="9"/>
  <polyline points="8.5 12.5 11 15 16 9.5"/>
</g>
```

### 18. 告警 / 风险与瓶颈 (`icon-alert`)
```xml
<g stroke="#9F251B" stroke-width="1.8" fill="none" stroke-linecap="round" stroke-linejoin="round">
  <path d="M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/>
  <line x1="12" y1="9" x2="12" y2="13"/>
  <line x1="12" y1="17" x2="12.01" y2="17"/>
</g>
```

---

## 四、AI 与学科原理图标

### 19. AI 模型 / 智能体星标 (`icon-spark`)
```xml
<g stroke="#5B4B8A" stroke-width="1.8" fill="none" stroke-linecap="round" stroke-linejoin="round">
  <path d="M12 3l1.9 5.3L19 10.2l-5.1 1.9L12 17.5l-1.9-5.4L5 10.2l5.1-1.9z"/>
  <path d="M19 3v3M20.5 4.5h-3"/>
</g>
```

### 20. 转换 / 迭代闭环 (`icon-cycle`)
```xml
<g stroke="#B54B2A" stroke-width="1.8" fill="none" stroke-linecap="round" stroke-linejoin="round">
  <path d="M21 12a9 9 0 0 0-9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/>
  <polyline points="3 3 3 8 8 8"/>
  <path d="M3 12a9 9 0 0 0 9 9 9.75 9.75 0 0 0 6.74-2.74L21 16"/>
  <polyline points="16 16 21 16 21 21"/>
</g>
```
