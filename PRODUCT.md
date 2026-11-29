# Product

## Register

product

## Users

高校计算机与理工科学生、自学者及备考学习者。主要在桌面端高专注环境中阅读学科推导、代码实现、课件与知识图谱，需要清晰、安静、零干扰的 AI Agent 学习工作台。

## Product Purpose

多智能体个性化学习资源与智能辅导平台（Mentorly）。通过三层记忆架构、7 维动态学习者画像、知识检索以及多智能体协作管线（AI 导师对话、独立资源生成、个性化学习路径规划、专项题库与学情评估），为学习者提供因材施教的深度讲解、实时透明的 Agent 执行过程与多模态教学产物（图解、PPT 课件、教学视频、测验）。

## Brand Personality

笃定、澄澈、精密高效（Composed, Lucid, Precision-Workspace）。以 Pure White（`#FFFFFF`）纯白工作台画布、Zinc 中性灰阶（`#FAFAFA` / `#F4F4F5` / `#09090B`）与 Cobalt Blue（`#2563EB`）构建高可读、低干扰的专业 AI 学习工作空间。

## Anti-references

- 拒绝花哨渐变文字、霓虹发光阴影、厚重毛玻璃堆砌及模板化 `01 ·` 装饰编号 / 大写追踪标签。
- 拒绝同质化小卡片与“卡片套卡片（Nested Cards）”的臃肿边框嵌套。
- 拒绝冗余静态时钟、装饰性百分比胶囊与多套互相冲突的 UI 库混合。

## Design Principles

1. **过程透明，内容至上（Transparent Reasoning, Content First）**：Agent 规划、阶段流转与工具调用实时清晰可观测，完成后收拢为克制摘要，视觉重心让位于知识与产物本身。
2. **工作台聚焦与全高画布（Full-Viewport Workspace）**：采用可折叠左侧 Workspace 导航栏与主工作区双层结构，对话流与学习视图充分享有 `100dvh` 空间。
3. **单一强调与极细框线（Cobalt Accent & Hairline）**：Chrome 保持纯白中性，仅以 Cobalt `#2563EB` 与 `rgba(9,9,11,0.09)` 1px 框线区分交互与层次。
4. **物理级克制动效（Tactile Restraint）**：仅过渡 `transform`、`opacity`、颜色与边框（`150-200ms cubic-bezier(0.23, 1, 0.32, 1)`），按下提供 `0.97` 缩放反馈，完整支持 `prefers-reduced-motion`。

## Accessibility & Inclusion

遵循 WCAG AA 对比度标准（正文对比度 ≥ 10:1，辅助文本 ≥ 4.5:1），所有交互按钮具备明确键盘焦点环（`:focus-visible`）、ARIA 状态与 Esc 关闭能力，支持 `prefers-reduced-motion: reduce`。
