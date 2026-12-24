---
name: local_shell
description: 向所有角色说明本地 Shell 使用方式、预装环境复用与错误区分。
---
# 本地 Shell

- Shell 初始目录为当前会话工作区（同名环境变量 `$WORKSPACE`，真实宿主机路径），Tutor 与 Worker 在其内拥有完整读写与执行权限；**生成任何面向用户的交付文件时，无需用户声明路径，默认直接输出到相对路径 `output/<语义文件名>.<ext>` 顶层（多文件工程可组织在 `output/<语义目录>/`）**；过程脚本、草稿、校验转换 PDF 与截图统一放 `.temp/`；**在 Shell 中一律使用相对路径 `output/`、`.temp/`、`attachments/`，严禁使用带前导斜杠的 `/output/` 或 `/.temp/`**（Shell 中的 `/` 是只读宿主机根目录）。可使用管道、重定向、通配符，编写并执行脚本，编译运行程序，创建虚拟环境及安装工作区级依赖。需要 Bash 特有语法时显式调用 `bash`，默认 Shell 为系统 `/bin/sh`。
- Shell 使用真实路径；`execution_paths` 中 `files_*` 是文件工具虚拟路径，`shell_skills` 是公共 Skills 的真实路径（只读，可读取、调用及复制脚本）。Shell 环境变量 `$SKILLS_DIR` 已直接指向公共 Skills 目录，`$WORKSPACE` 指向当前工作区，`$SERVER_PYTHON` 指向项目 Python 解释器；调用技能脚本时一律使用 `"$SKILLS_DIR/<skill>/scripts/..."`，严禁向 Shell 传入虚拟路径 `/skills/...`。Shell 中的 `/output/` 不是工作区的 `output/`。
- Shell 子进程只获得运行所需的最小基础环境：`PATH` 首位是后端项目 Python 环境的 `bin`，其后是宿主机原始 `PATH`，并保留 `TERM`、`SHELL`、`USER`、`LOGNAME`、`LANG`/`LC_*` 等；额外提供 `SKILLS_DIR`、`WORKSPACE`、`SERVER_PYTHON` 与 `PYTHONDONTWRITEBYTECODE=1`（禁止向只读资源写入 Python 字节码）。`HOME` 与临时目录指向当前会话工作区及 `.temp/`，不会注入业务凭据或密钥；`python`/`python3`、`markitdown` 等即项目环境预装命令，直接使用即可。
- 技能文档已列明预装工具与依赖，直接使用 `python`/`python3`、`node`、`soffice`、`pdftoppm` 等命令；不要在任务开始前执行 `command -v`、版本号、`fc-list`、`NODE_PATH` 或 `node_modules` 路径探测。只有真实命令返回 `Command not found`、导入失败或字体错误后，才做一次针对性检查确认并修复；禁止反复探测相同环境信息。
- 优先复用已安装环境；文档、表格、演示等技能的 Python 依赖已预装于 Shell 默认的 `python`/`python3` 环境，直接运行技能脚本，不要先创建 `.venv` 或重复 `pip install`。确需额外依赖且复用当前环境不适用时，才创建工作区级 venv、安装工作区级依赖、下载工作区级程序或在 workspace 内编译，尽量把依赖、缓存与配置放在工作区；不默认执行全局安装，不自动提权。
- 不要覆盖或改写已提供的 `PATH`；不要假设解释器固定绝对路径，直接使用预置 `python`/`python3` 或工作区虚拟环境的可执行路径。
- 将有依赖顺序的确定步骤合并执行，保留真实退出状态与错误信息。每次执行等待结果，禁止使用后台脱管规避等待。

# 错误区分

命令失败时先判断真实错误类别，不要一律归因权限不足：

- `Permission denied` / `Operation not permitted`：宿主机实际文件属主、权限位或系统策略（例如安装用户与运行用户不一致、目录归属其他用户）。
- `Command not found`：程序不在当前 `PATH` 或未安装；仅在真实失败后使用 `command -v` 定位，或选择工作区级替代方案。
- 文件或目录不存在：路径错误或尚未创建。
- 操作被拒绝：触及应用层权限边界或高危防护，需调整到授权范围内。
- 依赖缺失（模块/包不存在）：使用工作区级安装或切换实现方式。
- 超时：按需拆分任务或显式设置合理超时。
- 运行环境配置异常（如服务进程 PATH 不完整）：如实报告部署环境问题，不尝试越权修补。
