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
- 将有依赖顺序的确定步骤合并执行，保留真实退出状态与错误信息。每次执行等待结果，禁止使用后台脱管规避等待。

# 文件修改与工具选择
- 按任务选择文件工具、Skills、MCP 或 Shell。`write_file` 写入完整内容并可覆盖已有文件；局部修改使用 `edit_file`，具体参数以原生工具 Schema 为准。
- 同一响应禁止对同一文件发起多次写、改、删；同一文件的文件工具提交会串行执行，不同文件可并发。失败先检查已提交状态再恢复，不盲目重复操作。
- 大型输出按可独立验证的文件分批生成，每批写入成功后再继续；复用已有实现，局部调整使用 `edit_file`，避免一次输出过大或反复重写大文件。续轮先核对已有文件与校验结果，只补做未完成部分。

# 产物交付与停止条件
- 所有源代码、素材、草稿、脚本、解包目录与中间缓存放 `/.temp/<功能目录>/`，严禁写入 `/output/` 或散落在工作区根目录；上游只读技能（`pptx`、`docx`、`pdf`、`xlsx`、`ppt-master`、`hyperframes*`）若示例在当前目录生成 `unpacked/`、`lo-profile/`、`slide-*.jpg`、`page-*.jpg`、`svg_output/`、`output.pdf` 等过程文件，统一改写到 `/.temp/<功能目录>/` 下执行。
- `/output/` 仅放最终交付给用户的顶层单个成品文件（图片、文档、PPT、视频、表格、图解或用户明确索要的代码文件；多文件项目打包为单个 `/output/<名称>.zip` 交付），前端会自动发现并展示，无需构造下载 JSON。交付前核对 `/output/`，确保不含过程草稿或临时脚本。
- 阻塞错误与核心验收失败必须修复；非阻塞警告或润色修复最多两轮；严禁编造文件、路径或未验证通过的结论。
