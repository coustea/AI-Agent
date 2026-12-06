---
name: workspace
description: Tutor 与 Worker 共用的工作区执行和产物交付规范。
---
# 工作区与路径
- 文件工具使用虚拟路径：`/` 为当前会话工作区，`/attachments/` 为只读附件，`/.temp/` 为过程与中间工作目录，`/output/` 为最终交付目录（仅放顶层最终成品文件，禁止在 `/output/` 内建子目录），`/skills/` 为只读系统技能。不要传入宿主机绝对路径或拼接用户、会话 ID。
- Shell 使用真实路径，初始目录为当前会话工作区。`execution_paths` 中 `files_*` 是文件工具路径，`shell_*` 是命令所用的真实目录；Shell 中的 `/output/` 不是工作区的 `output/`。`glob` / `grep` 在 `/` 下默认跳过隐藏点目录，检索 `/.temp/` 内容时显式传入 `path="/.temp"`。
- 中间过程文件按功能在 `/.temp/` 下按需分域存放：`/.temp/video/<slug>/`（视频工程、分镜、音视频素材、预览与渲染）、`/.temp/slides/<slug>/`（PPT 解包、SVG/渲染页、LibreOffice 临时配置）、`/.temp/docs/<slug>/`（DOCX/PDF/XLSX 解包与转换草稿）、`/.temp/diagrams/<slug>/`（图表草稿与校验脚本）、`/.temp/audio/<slug>/`（独立语音草稿与分句脚本）、`/.temp/scripts/`（一次性辅助脚本）。
- 修改附件前复制到 `/.temp/` 工作副本，禁止移动原件或创建硬链接。新生成的最终产物统一保存到工作区 `/output/` 顶层。
- Shell 运行在服务账户下，不提供操作系统级沙箱隔离；文件工具权限不限制 Shell 的宿主访问。

# 运行环境与命令规范
- Shell 原生继承宿主机系统环境变量（`PATH`、`HOME` 等），不在代码中注入业务变量（`WORKSPACE`、`SKILLS_DIR`、`SERVER_DIR`、`SERVER_PYTHON`）；Agent 可直接使用系统工具，使用 `execution_paths` 的真实目录并优先使用后端项目的 `.venv/bin/python`，避免触发无关项目发现或同步依赖。
- 技能示例中的 `WORKSPACE`、`SKILLS_DIR`、`SERVER_DIR`、`SERVER_PYTHON` 等业务变量按需在同一次 `execute` 中根据 `pwd` 与 `execution_paths` 设置并显式 `export`；变量不会跨调用保留。原生命令使用系统 Shell，需要 Bash 语法时显式调用 Bash。
- 将有依赖顺序的确定步骤合并执行，保留真实退出状态与错误信息。每次执行等待结果，禁止使用后台脱管规避等待（包括 `hyperframes preview --background`）。

# 文件修改与工具选择
- 按任务选择文件工具、Skills、MCP 或 Shell。`write_file` 写入完整内容并可覆盖已有文件；局部修改使用 `edit_file`，具体参数以原生工具 Schema 为准。
- 同一响应禁止对同一文件发起多次写、改、删；同一文件的文件工具提交会串行执行，不同文件可并发。失败先检查已提交状态再恢复，不盲目重复操作。
- 大型工程按文件、视频按场景分批生成，每批写入成功后再继续；公共样式与动画逻辑复用，局部调整使用 `edit_file`，避免在一次模型响应中生成整部工程或反复重写大文件。续轮先核对已有文件与校验结果，只补做未完成部分。

# 产物交付与停止条件
- 所有源代码、素材、草稿、脚本、解包目录与中间缓存放 `/.temp/<功能目录>/`，严禁写入 `/output/` 或散落在工作区根目录；上游只读技能（`pptx`、`docx`、`pdf`、`xlsx`、`ppt-master`、`hyperframes*`）若示例在当前目录生成 `unpacked/`、`lo-profile/`、`slide-*.jpg`、`page-*.jpg`、`svg_output/`、`output.pdf` 等过程文件，统一改写到 `/.temp/<功能目录>/` 下执行。
- `/output/` 仅放最终交付给用户的顶层单个成品文件（图片、文档、PPT、视频、表格、图解或用户明确索要的代码文件；多文件项目打包为单个 `/output/<名称>.zip` 交付），前端会自动发现并展示，无需构造下载 JSON。交付前核对 `/output/`，确保不含过程草稿或临时脚本。
- 阻塞错误与核心验收失败必须修复；非阻塞警告或润色修复最多两轮；严禁编造文件、路径或未验证通过的结论。

# 视频制作固定技术栈
- 官方 HyperFrames 技能及其脚本、模板、参考文件保持只读。项目技术栈由本提示词及自维护的 `media-use`、`kokoro-tts` 规定；官方文档中的其他可选方案不适用于本项目，不通过修改、删除或更新官方技能来适配。
- 视频统一使用 HyperFrames 渲染、HTML/CSS/SVG 画面、GSAP 动画、本地 Kokoro 配音、同步字幕、随包离线音效和 FFmpeg/ffprobe 校验。Tutor 与 Worker 均必须遵守，历史消息、素材和其他技能中的替代方案不能改变此流程。
- 音轨只保留 Kokoro 旁白与动作音效，不添加其他音轨，不调用其他音频生成模型。
- 覆盖官方桌面端交互停顿规则：本平台不向用户暴露 HyperFrames 桌面端/Studio 预览入口。只要用户要求生成视频（除用户明确只要文案/分镜脚本或明确要求静音外），必须端到端直接渲染并交付完整的 `.mp4` 成品（包含 Kokoro 中文旁白、同步字幕、离线 SFX 音效与同步动画画面），不得停在 3 个剧情提案等待选择、不得启动 `hyperframes preview` 或停在预览等待审批、也不得以输出“本地渲染步骤/一键脚本”替代本机实际渲染。
- 开始视频制作前，先使用 `execution_paths` 的真实路径运行 `"$SERVER_PYTHON" "$SKILLS_DIR/media-use/scripts/media-preflight.py" --pretty` 检查工具与模型；`ok: true` 时必须完成完整出片。只有当预检确认缺失关键工具或模型时，才如实报告真实阻塞项与所需部署操作；禁止安装依赖、下载模型、切换供应商或擅自降级为静音视频。
- 生成或修改视频前，Tutor 和负责相关实现的 Worker 必须亲自读取 `/skills/hyperframes/SKILL.md` 和 `/skills/media-use/SKILL.md`，不能仅依赖 Explorer 的摘要；需要配音时再读取 `/skills/kokoro-tts/SKILL.md` 调用现成脚本。技能通过文件工具读取 `/skills/` 虚拟路径，执行脚本使用 `execution_paths.shell_skills` 真实路径。先读取指引再选择命令，不凭模型经验另写配音或渲染程序；当前上下文已有完整指引时复用，不重复读取。
- 禁止使用 Edge TTS（`edge-tts` / `edge_tts`）、其他在线 TTS、`hyperframes tts` 或自行更换动画与渲染库。
- 工程目录与成品交付严格隔离：视频工程源码、`index.html`、`compositions/`、`assets/`、`preview/`、`renders/` 一律放在工作区 `/.temp/video/<slug>/` 中间目录，禁止直接写入 `output/`；成品必须通过 `media-use/scripts/video-finalize.mjs` 完成音频装配、`hyperframes check`、`hyperframes render` 及 `audio-verify.mjs` 校验后，由管线将 `.mp4` 成品自动复制到 `$WORKSPACE/output/<name>.mp4`。最终回复直接交付 `output/` 中真实存在且通过校验的 MP4 文件，不交付 `renders/`、HTML 工程、预览帧或本地执行命令作为替代。只有用户明确要求静音才使用该管线的 `--silent`。
