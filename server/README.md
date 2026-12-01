# Mentorly 后端服务 (`server/`)

Mentorly 后端基于 **Python 3.13+ · FastAPI · SQLModel (SQLAlchemy 2.0 Async) · MySQL (`aiomysql`)** 构建，提供用户认证、AI 辅导对话、多模态资源生成、学习路径规划、题库与错题本、7 维学习者画像、学习评估与混合检索知识库（RAG）服务。

> **架构设计原则**：
> 1. **Agent 运行时**：`TutorAgent` 采用无状态 DeepAgent 与块级增量事件；资源使用 `asyncio.TaskGroup` 调度，路径内容直接生成，课件与视频各自通过 LangGraph 编排验收和有限修复。
> 2. **清晰分层与单事务持久化**：每个业务模块遵循 `api.py`（HTTP/SSE 路由）→ `service.py`（业务编排与事务落库）→ `schemas.py`（Pydantic 契约）。
> 3. **领域边界隔离**：`resource`（独立资源生成）与 `path`（学习路径节点资源）复用 `shared` 中的底层 Agent 与工具基础设施，但拥有完全独立的数据表、API 与生命周期管理。

完整项目概览与前端说明请参见 [根目录 README](../README.md) 与 [前端 README](../src/README.md)。

---

## 技术栈

| 类别 | 技术选型 |
|------|----------|
| **Web 框架与 ORM** | FastAPI · SQLModel · SQLAlchemy 2.0 Async · Pydantic v2 |
| **数据库与驱动** | MySQL 8.0+ · `aiomysql`（测试环境支持 `aiosqlite`） |
| **鉴权与安全** | PyJWT（HS256）· Passlib (`bcrypt`) · 全局 `JWTMiddleware` |
| **大模型接入** | LangChain ChatOpenAI（`app/chat/model.py` 读取 `agent.llm` 配置） |
| **Agent 核心** | DeepAgents · LangGraph · Tutor/Explorer/Worker · SkillsMiddleware · TraceMiddleware |
| **课件与视频生产** | PptxGenJS · LibreOffice (`soffice`) · Poppler (`pdftoppm`) · HyperFrames CLI · Kokoro (本地 TTS) · FFmpeg / `ffprobe` · LangGraph |
| **测试工具** | `pytest` · `pytest-asyncio` |

---

## 目录结构

```text
server/
├── app/
│   ├── auth/                 # 用户注册、登录、JWT 鉴权、个人资料更新、头像上传
│   ├── chat/                 # AI 辅导对话模块（DeepAgents 多智能体）
│   │   ├── api.py            # HTTP 与 SSE 路由 (/api/v1/ai/chat/*)
│   │   ├── service.py        # 会话、运行、附件与产物编排
│   │   ├── agent/            # tutor/explorer/worker 显式装配，模型客户端跨轮复用
│   │   ├── context.py        # 本轮上下文准备与消息构建
│   │   ├── prompt.py         # 静态模板、动态 execution_paths 与消息构建
│   │   ├── workspace.py      # 会话工作区、只读附件/技能、Shell 执行与路径防护
│   │   ├── middleware/       # 文件、追踪、摘要、Token、工具守卫等中间件
│   │   ├── tools/            # 联网检索与 MCP 工具
│   │   └── prompts/          # agents/、middleware/、tasks/ 与公共 workspace.md
│   ├── profile/              # 学习者画像、onboarding 与个人资料接口
│   ├── middleware/           # JWTMiddleware
│   ├── config.py             # config.yaml 解析与路径辅助函数
│   ├── db.py                 # 数据库连接与会话生命周期
│   ├── models.py             # SQLModel 表定义
│   ├── logger.py             # Loguru 日志配置
│   ├── response.py           # HttpResponse 统一 JSON 响应封装
│   └── main.py               # FastAPI 应用入口与 lifespan 生命周期
├── models/
│   └── kokoro/               # 本地模型与音色（gitignored，由用户下载）
├── .agents/skills/           # Agent 技能包 (kokoro-tts / pptx / docx / pdf / xlsx / hyperframes / media-use / antv 等)
│   └── kokoro-tts/scripts/kokoro_tts.py  # 随技能分发的本地 Kokoro 推理脚本
├── tests/                    # pytest 测试套件
├── config.example.yaml       # 配置文件模板
├── docker-compose.yml        # 本地开发 MySQL 8.4 容器配置
└── pyproject.toml            # 项目依赖与 pytest 配置
```

Tutor 负责目标理解、任务拆分与验收，Explorer 使用只读文件后端和搜索工具，Worker 使用工作区文件工具、Bash、动态 MCP 工具及独立的 SkillsMiddleware。仅 Tutor 加载长期记忆、管理 Todo 并捕获跨轮上下文；子代理文件后端不挂载记忆目录，普通与思考客户端跨轮复用，摘要始终使用非思考客户端。

提示词以 YAML Frontmatter 保存名称和描述，Markdown 正文保存行为规则；`prompt.py` 校验元数据和动态模板变量，不兼容旧路径。独立任务通过同一响应中的多个 `task` 调用，交给 LangGraph 原生异步工具节点并行执行；不额外实现调度器。文件工具按同一物理路径加锁，并校验创建冲突、追加字节位置及精确编辑。MCP Schema 仍只提供给 Worker；当前 Spark 未启用供应商专属的延迟工具搜索，也不额外增加模型调用来猜测筛选工具。

---

## 快速启动

```bash
cd server

# 1. 同步 Python 依赖（需 Python >= 3.13；会更新 uv.lock）
uv sync

# 2. 复制并编辑配置文件
cp config.example.yaml config.yaml
# 必填项：database.url、jwt.secret_key、agent.llm

# 3. 下载本地 Kokoro 模型与音色（仅启用语音/视频时需要）
mkdir -p models/kokoro
HF_ENDPOINT=https://hf-mirror.com \
  uv run hf download hexgrad/Kokoro-82M-v1.1-zh \
  --revision 01e7505bd6a7a2ac4975463114c3a7650a9f7218 \
  --include "config.json" "kokoro-v1_1-zh.pth" "voices/*.pt" \
  --local-dir models/kokoro

# 4. 启动 MySQL（可选用内置 docker compose）
docker compose up -d mysql

# 5. 启动后端服务（单进程，无文件监听；host/port 读取 config.yaml，默认 9999）
source .venv/bin/activate
python -m app.main
```

服务不会监听源码或工作区文件变化；修改代码后请手动停止并重启。Agent 在工作区内写文件或使用后端共享解释器不会影响服务进程。Agent 优先复用系统已有依赖、模型和工具；缺少时按实际环境处理并说明变更。

模型仅由开发者在 `config.yaml` 的 `agent.llm` / `agent.vision` 中配置，修改后重启生效。所有账号与会话共用该配置，不保存用户模型密钥、不提供用户模型管理或切换接口。普通请求使用 `agent.llm.extra_body`，开启思考时用 `thinking_extra_body` 覆盖同名顶层键。文本输出字段填写 `max_tokens` 或 `max_completion_tokens`，只选一个。

### 通用 Agent 运行与产物生成

文档、课件、图解和视频均由同一个 Agent 按需加载技能，通过文件工具与 `execute` 完成，不提供专用视频执行服务。技能目录只读；优先复用部署者已安装的工具、依赖和模型，确实缺少时才考虑安装并说明变更，不因查找失败就创建新环境。

- `POST /api/v1/conversations/{id}/runs` 返回 `202` 和运行标识；传 `content` 启动提问，省略 `content` 重新生成最后一轮。
- `GET /api/v1/conversations/{id}/runs/latest` 恢复最近任务；`GET /api/v1/runs/{id}` 查询状态。
- `GET /api/v1/runs/{id}/events?after=cursor` 订阅并补发持久事件。关闭页面或断开连接不会停止任务；前端依据每帧 `cursor` 去重。
- `POST /api/v1/runs/{id}/cancel` 显式停止，并等待进程组清理和结果保存。
- `GET /api/v1/executions/{id}/logs?offset=字节位置` 读取最多 64 KiB 的日志；返回下一次读取位置。完整日志保存在会话 `.executions/`，模型仅接收有界摘要。

`agent.execution.shell_timeout` 默认 7200 秒，`agent.execution.run_timeout` 默认 14400 秒。`agent.llm.timeout` 限制每次模型请求尝试从建连到流结束的总时间，HTTP 连接和读写等待时限单独配置；`agent.llm.stream_chunk_timeout` 单独限制等待下一个流式分片的时间（默认 120 秒）。模型请求失败后的最大重试次数由 `agent.llm.max_retries` 指定，SDK 不再叠加重试。一次 Bash 调用异步等待最终结果，等待期间不会调用模型轮询。前端记录连接恢复游标，刷新后通过最近运行重建展示。

部署使用单个应用进程。正常停止和优雅关闭会清理进程组；服务重启将遗留记录标记为 `interrupted`，不自动重放命令。不提供跨重启续跑、分布式调度或服务被强制杀死后的孤儿进程回收。中断后应先检查文件与日志，再继续任务。

真实执行数据、验证范围与 STAR 素材见 [项目成果记录](docs/项目成果记录.md)。

- Swagger UI 文档：<http://127.0.0.1:9999/docs>
- 生产环境启动：激活已有 `.venv` 后执行 `python -m app.main`；将 `config.yaml` 的 `app.host` 设为 `0.0.0.0` 并按需调整 `app.port`，进程数固定为 1。

---

## 系统工具链复用、Kokoro 与 HyperFrames

Agent 保留后端启动进程的完整 PATH 顺序，使用服务账户真实 HOME，复用已配置的 Node、Go、CMake、C/C++、Python 等工具链、用户配置和缓存。后端不逐语言发现或管理环境。Python 可直接复用已有的 `server/.venv`（依赖由 `pyproject.toml`、`uv.lock` 管理），不创建会话级虚拟环境。工作目录仍为 `server/workspace/chat/{user_id}/{conversation_id}/`，临时文件留在会话 `.tmp/`，交付物写入 `output/`。

先在启动服务的账户下准备工具链环境，再激活已有 `.venv` 并启动。Shell 不加载 `.bashrc`、`.profile` 等启动脚本；若使用进程管理器，应显式配置相同的 PATH、HOME，不能假定它会继承交互终端设置。只填写 Python 解释器绝对路径而未配置 PATH，不能保证其他命令会找到同一环境。

PATH、HOME 与区域设置默认传递；其他工具链变量按名称在 `config.yaml` 中显式允许，值取自服务启动环境。例如：

```yaml
agent:
  execution:
    shell_env_passthrough: [TOOLCHAIN_ROOT, CMAKE_PREFIX_PATH]
```

该列表默认 `[]`，未定义的变量不传递；会话工作目录和临时目录变量始终由后端设置。只列出确实需要的变量，不放入服务凭据或启动脚本变量。PATH 只解决命令查找，包、头文件和库仍遵循相应工具的加载规则；例如全局 npm 包不一定能从会话脚本直接导入，CommonJS 的 `NODE_PATH` 也不适用于 ESM。查找失败时先检查已有依赖位置，不自动切换版本、下载运行时或新建环境。

### 1. 平台与验证状态

只支持 macOS 与 Linux。没有实测的能力不标记为已验证。

| 平台 / 能力 | 本次状态 |
|---|---|
| macOS arm64 + CPU（uv 环境、脚本参数、路径校验） | 已在本机验证 |
| macOS arm64 + MPS | 未验证（本机检查时 PyTorch 尚未安装） |
| macOS Intel | 未验证 |
| Linux x86_64 / ARM64 | 未验证 |
| NVIDIA CUDA | 未验证 |
| FFmpeg VideoToolbox 编码器 | 本机存在 `h264_videotoolbox`；HyperFrames `--gpu` 未实测 |
| Kokoro 实际音频、HyperFrames 实际渲染 | 未验证（依赖与模型需用户安装） |

### 2. Python 环境

以下 uv 命令用于部署和手动操作。Agent 的 Python 任务优先使用现有项目环境：从会话目录调用 `uv run --no-sync --project "$SERVER_DIR" python ...`，也可复用已确认的 `$SERVER_PYTHON`。

```bash
cd server
uv python install 3.13
uv sync                       # 安装/更新 pyproject.toml 与 uv.lock 中的依赖
uv run --no-sync python -V    # 应与 pyproject.toml 的 >=3.13 一致
```

不要为 Kokoro、PPT 或视频创建独立虚拟环境。`uv run --no-sync` 使用现有环境，不会自动同步依赖或下载 Python。

### 3. macOS 系统依赖

```bash
brew install uv espeak-ng libsndfile ffmpeg
node --version                # HyperFrames 需要 Node.js
```

### 4. Ubuntu / Debian 系统依赖

```bash
sudo apt update
sudo apt install -y curl espeak-ng libsndfile1 ffmpeg
curl -LsSf https://astral.sh/uv/install.sh | sh
```

### 5. Fedora 系统依赖

```bash
sudo dnf install -y curl espeak-ng libsndfile ffmpeg-free
```

`ffmpeg-free` 可能缺少部分编码器；需要完整编码能力时改用发行版或官方提供的完整 FFmpeg。

### 6. GPU

- CPU 可运行已验证的模型功能，不强制安装 CUDA。
- NVIDIA 用户按实际驱动安装对应 CUDA 版 PyTorch；安装后验证：
  ```bash
  uv run --no-sync python -c 'import torch; print(torch.cuda.is_available(), torch.cuda.get_device_name(0) if torch.cuda.is_available() else "")'
  ```
- macOS MPS 由 Kokoro 脚本按 `auto` 探测；只有实际算子兼容且确有收益时使用，自动模式失败会回退 CPU 一次。显式 `--device mps` 不可用时直接报错。

### 7. Kokoro 模型

模型固定为 `hexgrad/Kokoro-82M-v1.1-zh`，本地目录：

```text
server/models/kokoro/
├── config.json
├── kokoro-v1_1-zh.pth
└── voices/*.pt
```

用户手动下载（本仓库不提供自动下载）：

```bash
cd server
mkdir -p models/kokoro
HF_ENDPOINT=https://hf-mirror.com \
  uv run hf download hexgrad/Kokoro-82M-v1.1-zh \
  --revision 01e7505bd6a7a2ac4975463114c3a7650a9f7218 \
  --include "config.json" "kokoro-v1_1-zh.pth" "voices/*.pt" \
  --local-dir models/kokoro
```

约 344 MiB。推理脚本显式加载本地 `config.json`、`.pth` 和 `voices/*.pt`，并设置 `HF_HUB_OFFLINE=1`，正常任务不会访问 Hugging Face。`misaki[zh]` 提供中文 G2P；`pyproject.toml` 通过固定 URL 声明 `en_core_web_sm` 3.8.0，用于中英文混合的英文 G2P；espeak-ng 提供 OOV 后备。脚本在缺少 `en_core_web_sm` 时直接报错，不会触发运行时下载。

### 8. Kokoro 使用

从 `server/` 运行（输出路径必须位于当前工作目录内）：

```bash
# 中文
uv run --no-sync python .agents/skills/kokoro-tts/scripts/kokoro_tts.py \
  --text "今天我们来学习 Go 语言中的 Worker Pool。" \
  --output workspace/demo-zh.wav --voice zf_001

# 英文
uv run --no-sync python .agents/skills/kokoro-tts/scripts/kokoro_tts.py \
  --text "Kokoro runs locally without network access." \
  --output workspace/demo-en.wav

# 中英文混合、指定语速与音色
uv run --no-sync python .agents/skills/kokoro-tts/scripts/kokoro_tts.py \
  --text "通过 Goroutine 和 Channel 实现并发调度。" \
  --output workspace/demo-mixed.wav --voice zm_010 --speed 1.1

# 自动设备 / 显式设备
uv run --no-sync python .agents/skills/kokoro-tts/scripts/kokoro_tts.py \
  --text-file workspace/narration.txt --output workspace/demo.wav --device auto
uv run --no-sync python .agents/skills/kokoro-tts/scripts/kokoro_tts.py \
  --text-file workspace/narration.txt --output workspace/demo-cpu.wav --device cpu

# 查看本地真实音色
uv run --no-sync python .agents/skills/kokoro-tts/scripts/kokoro_tts.py --list-voices
```

输出为 24 kHz、PCM 16-bit、单声道 WAV。stdout 返回 JSON（`path`、真实 `duration`、`sample_rate`、`voice`、`device`、`format`、逐句 `segments`），日志写入 stderr。需要 MP3 等格式时先用脚本生成 WAV，再用 FFmpeg 转码。Agent 从会话目录使用项目环境时需显式指定 `--project "$SERVER_DIR" --no-sync`，避免发现其他项目或自动同步依赖。

### 9. Agent 执行方式

Agent 的 cwd 是会话工作区。各工具链复用服务 PATH；Python 优先使用 uv 显式选择现有项目，也可使用已确认的 `$SERVER_PYTHON`。按任务检查命令位置、版本及依赖并复用结果。

```bash
# 使用后端共享解释器
"$SERVER_PYTHON" generate.py

# 使用同一共享环境运行预置 Kokoro 脚本
"$SERVER_PYTHON" "$SKILLS_DIR/kokoro-tts/scripts/kokoro_tts.py" \
  --text-file assets/narration/scene_01.txt \
  --output assets/audio/scene_01.wav
```

不要为选择依赖而 `cd` 到 server 根目录，也不要为每个会话创建虚拟环境。从会话目录使用 uv 时显式选择项目，保持业务 cwd：

```bash
uv run --no-sync --project "$SERVER_DIR" python "$SKILLS_DIR/kokoro-tts/scripts/kokoro_tts.py" \
  --text-file assets/narration/scene_01.txt \
  --output assets/audio/scene_01.wav
```

`execution_paths` 每个角色只注入一份，包含操作系统、架构、CPU 逻辑核心数、工作区、附件、output、技能及项目路径；只有 Tutor 获得记忆路径和 MemoryMiddleware。Shell 另提供 `$WORKSPACE`、`$SKILLS_DIR`、`$SERVER_DIR`、`$SERVER_PYTHON`。详细环境按需查询，不全量打印环境变量。Shell 使用服务账户权限，不提供宿主机沙箱隔离。

仅查询任务所需依赖，例如：

```bash
"$SERVER_PYTHON" -c 'from importlib.metadata import version; print(version("kokoro"))'
```

如果环境中已有可用的 `uv pip list` / `uv pip show kokoro`，也可作为查询替代。

`pyproject.toml` 是声明依赖，`uv.lock` 是锁定结果，实际能否导入以当前环境为准；缺少依赖时先检查已有替代方案，仍需要时按实际环境处理并说明变更。

### 10. HyperFrames

官方 Skills 位于 `.agents/skills/hyperframes*`、`media-use`、`video-aesthetics`，保留上游内容；项目只覆盖 TTS 规则。当前本机验证到 `hyperframes 0.9.70`：

```bash
hyperframes --version
npx hyperframes --version
hyperframes --help
ffmpeg -version
ffmpeg -encoders | grep -E 'nvenc|videotoolbox|vaapi|qsv'
```

带配音视频流程：

1. 写 `assets/narration/scene_XX.txt`；
2. 用第 8 节 Kokoro 命令生成 `assets/audio/scene_XX.wav`；
3. 用返回的真实 `duration` / `segments` 写 `index.html` 时间轴和字幕；
4. 通过 `npx hyperframes check --json` 与预览校验；
5. 选择渲染参数并渲染，最终 MP4 放入 `output/`。

渲染优先使用官方自动能力：`--workers auto`（默认）、`--browser-gpu` 自动、默认 `--quality looks`。只有确认当前 FFmpeg 与 HyperFrames 版本支持硬件编码时才加 `--gpu`；它只影响 FFmpeg 编码，不等同于 Chrome/WebGL 的 `--browser-gpu`。硬件只决定执行策略，不降低用户指定的分辨率、帧率或质量。具体参数以 `npx hyperframes render --help` 为准，不编造 CLI 参数。

### 11. 常见问题

- **Python 3.13 依赖兼容**：先看 `uv sync` 的真实解析错误；不要擅自降级整个项目 Python 版本。
- **解释器或环境识别错误**：先执行 `"$SERVER_PYTHON" -c 'import sys; print(sys.executable)'` 确认真实解释器；若改用 uv，可使用 `uv run --no-sync --project "$SERVER_DIR" python -c '...'` 并核对是否为同一环境。
- **依赖未安装**：`"$SERVER_PYTHON" -c 'import kokoro'` 报 `ModuleNotFoundError` 时，在 server 目录执行 `uv sync`（或按项目实际环境安装）；仍缺包再报告用户手动处理。
- **模型缺失**：脚本会报告缺少的路径与 `hf download` 命令；确认 `models/kokoro/config.json`、`kokoro-v1_1-zh.pth` 和 `voices/*.pt`。
- **音色缺失**：`--list-voices` 查看真实文件；音色必须位于 `models/kokoro/voices`。
- **中文词典 / 英文 G2P 资源缺失**：重新 `uv sync` 安装 `misaki[zh]` 与 `en_core_web_sm`，并确认系统有 `espeak-ng`；可用 `uv run python -c 'import spacy; print(spacy.util.is_package("en_core_web_sm"))'` 检查英文模型。若无法访问 GitHub，请通过可用的代理或镜像取得同版本 wheel，并在 server 目录执行 `uv add ./en_core_web_sm-3.8.0-py3-none-any.whl`，让依赖继续由 uv 管理，避免下次 `uv sync` 删除。
- **CUDA 不可用**：用第 6 节命令确认 PyTorch 构建与驱动；否则使用 `--device cpu`。
- **MPS 算子不兼容**：脚本只在 `auto` 下回退 CPU 一次；持续失败改用 `--device cpu`。
- **FFmpeg 缺失**：`ffmpeg -version` 与 `ffprobe -version` 必须可用。
- **HyperFrames 浏览器异常**：先跑 `hyperframes --help` / `hyperframes doctor`（以实际版本为准），再检查 Chrome/Chromium 与 Node.js。
- **渲染资源不足**：保留用户指定质量，报告内存/显存/磁盘限制；可先用 `--quality draft` 做小样。

### 12. 安全边界

- Agent 的 Shell 使用后端服务账户权限运行，**没有操作系统级沙箱**；文件工具会限制在会话工作区，但 Shell 命令防护不是完整沙箱。
- 命令环境默认只传递 PATH、真实 HOME、区域设置和会话路径，额外变量由 `agent.execution.shell_env_passthrough` 按名称允许，不整包继承服务环境。真实 HOME 使命令能访问服务账户的用户配置与缓存；这适用于个人 Agent，不提供用户目录隔离，也不应透传数据库密码、API Key 等服务凭据。
- `execute` 只严格拒绝明显高危命令（如提权、根目录删除/搜索、设备写入）；普通命令（包括依赖安装、环境调整、模型下载等）可以执行。Agent 应先检查系统已有能力并优先复用，避免重复安装或多套环境。
- 普通任务仍应避免无必要地修改 `app/`、`.venv/`、`pyproject.toml`、`uv.lock`、`models/`、`scripts/` 和其他用户会话；这是行为约定，不是内核隔离。服务账户对 `.venv` 仍可写，部署时应使用专用低权限账户。
- 路径穿越、符号链接越界和只读附件/技能由现有文件后端校验；不要声称已实现跨用户安全隔离。

---

## 数据库与会话约定

- **唯一权威模型**：当前 SQLModel 表定义在 [`app/models.py`](app/models.py)，包含通用运行、持久事件和命令执行记录。
- **自动建表说明**：应用启动时 `init_db()` 执行 `SQLModel.metadata.create_all` 创建缺失表，但**不会修改已有表结构**。开发期调整字段后需重建数据库。
- **会话使用模式**：
  - 路由请求级依赖注入使用 `Depends(get_session)`（`expire_on_commit=False`）。
  - 后台任务与独立事务块使用 `async with session_scope() as db:`（自动提交/回滚）。
  - 认证统一由 `JWTMiddleware` 全局拦截与注入，接口内部通过免参的 `get_current_user()` 读取 `UserClaims` 上下文。

---

## 测试

```bash
cd server

# 运行全部测试
uv run pytest

# 遇到首个失败即停止
uv run pytest -x

# 运行指定模块测试（如 chat 中间件）
uv run pytest tests/test_chat_middleware.py -q

# Kokoro 脚本参数、分段、路径与资源校验（不加载模型）
uv run pytest tests/test_kokoro_tts.py -q
```

实际音频/视频测试需要先完成依赖安装与模型下载，命令见上文 Kokoro 使用示例；未安装时相关集成能力不会被标记为已验证。

### MCP 与正式产物

应用启动时读取 `config/mcp.json`，由 LangChain 官方 `MCPAdapter` 自动发现工具并管理 Stdio / Streamable HTTP 连接；配置或连接失败会阻止启动。退出前先清理 Agent 任务，再释放 MCP 连接。当前固定 `@antv/mcp-server-chart@0.9.10`；新增普通 Server 只需修改 `mcpServers` 并重启。

```json
{"mcpServers":{"remote":{"url":"https://example.com/mcp","transport":"streamable-http","headers":{"Authorization":"Bearer ${MCP_TOKEN}"}}}}
```

凭据通过启动环境注入，`${VAR}` 缺失即报错，不把密钥写入配置。AntV 默认将图表数据发送到外部渲染服务，不提交未经授权的敏感数据；图表工具只返回图片链接，后端不再代为下载。

所有本地成品统一放在会话工作区的 `output/`（可建子目录），中间脚本、附件副本与草稿放在会话根目录或 `.tmp/`。后端直接列举并下载 `output/` 内的文件：不复制、不登记、不做内容校验，也没有发布工具；文件被修改或删除即时生效，便于基于旧成品继续迭代。仅列出非隐藏、非符号链接的常规文件，单个文件最大 128 MiB。

- `GET /api/v1/conversations/{id}/outputs`：`output/` 内成品列表（`name`、`path`、`size`、`modified_at`、`download_url`）。
- `GET /api/v1/conversations/{id}/outputs/{path}`：鉴权下载与预览，支持视频 Range；非法路径返回 400，缺失文件返回 404。

聊天与右侧产物面板都以该目录列表为唯一数据源，历史消息不再内联产物卡片。MCP 工具只绑定到 `worker` 子代理，主代理委派图表任务，避免每次模型请求携带全部外部工具 Schema；图表工具仍可用，但后端不再下载图片：需要随交付保留时，由模型把工具返回的图片下载到 `output/`。

验证：`uv run pytest`；真实 AntV 测试用 `RUN_MCP_INTEGRATION=1 uv run pytest tests/test_mcp_tools.py -q`。
