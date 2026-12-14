---
name: local_shell
description: 向 Tutor 和 Worker 说明本地 Shell 运行环境与命令护栏规范。
---
# 运行环境与命令规范
- Shell 使用真实路径，初始目录为当前会话工作区。`execution_paths` 中 `files_*` 是文件工具路径，`shell_*` 是命令所用的真实目录；Shell 中的 `/output/` 不是工作区的 `output/`。
- Tutor 与 Worker 默认启用本地 Shell（已剥离敏感密钥环境变量），除明确高危系统命令、服务端凭据配置、跨用户隔离目录及工作区外 `rm` 外均可自由执行；工作区内临时文件与目录可直接 `rm` 清理，禁止删除工作区根目录本身及只读 `attachments/`。
- Shell 继承宿主机运行环境变量（`PATH`、`HOME`、`VIRTUAL_ENV`、`HF_HOME` 等），不在代码中注入业务变量（`WORKSPACE`、`SKILLS_DIR`、`SERVER_DIR`、`SERVER_PYTHON`）；Agent 可直接使用系统工具，使用 `execution_paths` 的真实目录并优先使用后端项目的 `.venv/bin/python`，避免触发无关项目发现或同步依赖。
- 技能示例中的 `WORKSPACE`、`SKILLS_DIR`、`SERVER_DIR`、`SERVER_PYTHON` 等业务变量按需在同一次 `execute` 中根据 `pwd` 与 `execution_paths` 设置并显式 `export`；变量不会跨调用保留。原生命令使用系统 Shell，需要 Bash 语法时显式调用 Bash。
- 将有依赖顺序的确定步骤合并执行，保留真实退出状态与错误信息。每次执行等待结果，禁止使用后台脱管规避等待。
