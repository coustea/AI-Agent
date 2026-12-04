#!/usr/bin/env bash
# Mentorly 外部依赖：macOS / Ubuntu / Debian / Fedora，Bash 3.2+。
# 直接运行；已有可用依赖跳过，不修改网络配置。
set -euo pipefail

OS=$(uname -s)
ARCH=$(uname -m)
ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
SERVER="$ROOT/server"
PYTHON="$SERVER/.venv/bin/python"
SA3="$SERVER/.tools/stable-audio-3"
BGM="$SA3/optimized/tflite"
BGM_PY="$BGM/.venv/bin/python"
KOKORO="$SERVER/models/kokoro"
NODE_DIR="$HOME/.local/share/mentorly/node22"
ANTV='@antv/mcp-server-chart@0.9.10'
FAILED=0
APT_UPDATED=0

unset VIRTUAL_ENV UV_PROJECT_ENVIRONMENT
export PATH="$HOME/.local/bin:$PATH"

log() { printf '\n==> %s\n' "$*"; }
fail() { printf '[失败] %s\n' "$*" >&2; FAILED=$((FAILED + 1)); }
has_cmd() { command -v "$1" >/dev/null 2>&1; }

# 统一检查、安装、复查；单项失败不影响其他独立依赖。
ensure() {
  local name="$1" check="$2" install="$3"
  shift 3
  if "$check" "$@" >/dev/null 2>&1; then
    printf '[跳过] %s\n' "$name"
  else
    printf '[安装] %s\n' "$name"
    if ! "$install" "$@"; then
      fail "${name}（安装失败）"
    elif "$check" "$@"; then
      printf '[完成] %s\n' "$name"
    else
      fail "${name}（验证失败）"
    fi
  fi
  return 0
}

as_root() {
  if [[ $EUID -eq 0 ]]; then "$@"; else sudo "$@"; fi
}

use_brew() {
  [[ "$OS" == Darwin ]] || return 0
  if ! has_cmd brew; then
    if [[ -x /opt/homebrew/bin/brew ]]; then export PATH="/opt/homebrew/bin:/opt/homebrew/sbin:$PATH"
    elif [[ -x /usr/local/bin/brew ]]; then export PATH="/usr/local/bin:/usr/local/sbin:$PATH"; fi
  fi
}
install_brew() {
  has_cmd curl || return 1
  # 官方安装器可能需要管理员权限与 Xcode Command Line Tools。
  local installer
  installer="$(mktemp)" || return 1
  if ! curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh -o "$installer"; then rm -f "$installer"; return 1; fi
  if ! NONINTERACTIVE=1 /bin/bash "$installer"; then rm -f "$installer"; return 1; fi
  rm -f "$installer"
  use_brew
}

# 仅系统软件包安装需要管理员权限。
setup_platform() {
  case "$OS" in
    Darwin)
      [[ $EUID -ne 0 ]] || { echo 'macOS 请勿使用 sudo 运行整个脚本。' >&2; return 1; }
      export HOMEBREW_NO_AUTO_UPDATE=1 HOMEBREW_NO_INSTALL_UPGRADE=1 HOMEBREW_NO_ASK=1 HOMEBREW_NO_INSTALL_CLEANUP=1
      use_brew
      ensure Homebrew has_cmd install_brew brew
      has_cmd brew || return 1
      PM=brew ;;
    Linux)
      if has_cmd apt-get; then PM=apt
      elif has_cmd dnf; then PM=dnf
      else echo '仅支持 APT 或 DNF 系列 Linux。' >&2; return 1; fi ;;
    *) echo "不支持的系统：$OS" >&2; return 1 ;;
  esac
}

install_package() {
  case "$PM" in
    brew) brew install "$1" ;;
    apt)
      if [[ $APT_UPDATED -eq 0 ]]; then
        as_root apt-get update || return 1
        APT_UPDATED=1
      fi
      as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y "$@" ;;
    dnf) as_root dnf install -y "$@" ;;
  esac
}

package_ready() {
  case "$PM" in
    brew) brew list --versions "$1" | grep -q . ;;
    apt) [[ "$(dpkg-query -W -f='${Status}' "$1" 2>/dev/null)" == 'install ok installed' ]] ;;
    dnf) rpm -q "$1" ;;
  esac
}

commands_ready() {
  shift
  local cmd
  for cmd in "$@"; do has_cmd "$cmd" || return 1; done
}

# 按实际命令检测工具；纯动态库、字体等按包检测。
install_tool() { install_package "$1"; }
tool() { ensure "$1" commands_ready install_tool "$@"; }
library() { ensure "$1" package_ready install_package "$1"; }

linux_cjk_ready() {
  package_ready google-noto-sans-cjk-fonts ||
    package_ready google-noto-sans-cjk-vf-fonts ||
    package_ready google-noto-sans-cjk-ttc-fonts
}
install_fedora_cjk() {
  install_package google-noto-sans-cjk-fonts || install_package google-noto-sans-cjk-vf-fonts || install_package google-noto-sans-cjk-ttc-fonts
}

cairo_library_ready() {
  local prefix
  prefix=$(brew --prefix cairo) || return 1
  [[ -r "$prefix/lib/libcairo.2.dylib" ]]
}
install_cairo_library() {
  if package_ready cairo; then brew reinstall cairo; else install_package cairo; fi
}
soffice_ready() {
  has_cmd soffice || [[ -x /Applications/LibreOffice.app/Contents/MacOS/soffice ||
    -x "$HOME/Applications/LibreOffice.app/Contents/MacOS/soffice" ]]
}
install_office() { brew install --cask libreoffice; }
font_ready() { brew list --cask --versions font-noto-sans-cjk-sc | grep -q .; }
install_font() { brew install --cask font-noto-sans-cjk-sc; }
ocr_ready() {
  local langs
  langs=$(tesseract --list-langs 2>/dev/null) || return 1
  grep -Fxq eng <<< "$langs" && grep -Fxq chi_sim <<< "$langs"
}
install_ocr() { install_package tesseract-lang; }

system_deps() {
  log '系统工具与库'
  tool git git
  tool curl curl
  tool zip zip
  tool qpdf qpdf
  tool pandoc pandoc
  case "$PM" in
    brew)
      tool ffmpeg ffmpeg ffprobe
      tool poppler pdftoppm pdftotext
      ensure Cairo cairo_library_ready install_cairo_library
      library libffi; library libsndfile
      tool pkg-config pkg-config
      ensure LibreOffice soffice_ready install_office
      ensure 'Noto CJK 字体' font_ready install_font
      tool tesseract tesseract
      ensure 'OCR 中英文语言包' ocr_ready install_ocr
      tool imagemagick magick ;;
    apt)
      library ca-certificates; tool xz-utils xz
      tool ffmpeg ffmpeg ffprobe
      tool poppler-utils pdftoppm pdftotext
      tool libreoffice soffice
      library fonts-noto-cjk; library libcairo2; library libffi-dev; library libsndfile1
      tool pkg-config pkg-config; tool fontconfig fc-cache
      tool tesseract-ocr tesseract
      library tesseract-ocr-chi-sim; library tesseract-ocr-eng
      tool imagemagick convert; tool antiword antiword ;;
    dnf)
      library ca-certificates; tool xz xz
      tool ffmpeg-free ffmpeg ffprobe
      tool poppler-utils pdftoppm pdftotext
      tool libreoffice soffice
      ensure 'Noto CJK 字体' linux_cjk_ready install_fedora_cjk
      library cairo; library libffi-devel; library libsndfile
      tool pkgconf-pkg-config pkg-config; tool fontconfig fc-cache
      tool tesseract tesseract
      library tesseract-langpack-chi_sim; library tesseract-langpack-eng
      tool ImageMagick convert; tool antiword antiword ;;
  esac
  if ! ocr_ready; then fail 'OCR 中英文语言包不可用'; fi
}

install_uv() {
  if [[ "$PM" == brew ]]; then install_package uv
  else curl -fsSL https://astral.sh/uv/install.sh | env UV_INSTALL_DIR="$HOME/.local/bin" UV_NO_MODIFY_PATH=1 sh; fi
}

node_ready() {
  local version major
  has_cmd node && has_cmd npm && has_cmd npx || return 1
  version="$(node -v)" || return 1
  major="${version#v}"; major="${major%%.*}"
  [[ "$major" =~ ^[0-9]+$ && "$major" -ge 22 ]]
}
use_brew_node() {
  local prefix
  has_cmd brew || return 0
  prefix="$(brew --prefix node@22 2>/dev/null)" || return 0
  if [[ -x "$prefix/bin/node" ]]; then export PATH="$prefix/bin:$PATH"; fi
}
use_local_node() {
  if [[ -x "$NODE_DIR/bin/node" ]]; then export PATH="$NODE_DIR/bin:$PATH"; fi
}
install_node_runtime() {
  if [[ "$OS" == Darwin ]]; then
    install_package node@22 || return 1
    use_brew_node
  else
    # 官方 Node 22 LTS 二进制，校验 SHA256；不添加系统软件源。
    local arch
    case "$ARCH" in x86_64) arch=x64 ;; aarch64|arm64) arch=arm64 ;; *) return 1 ;; esac
    (
      local tmp archive base
      tmp="$(mktemp -d)" || exit 1
      trap 'rm -rf "$tmp"' EXIT
      cd "$tmp" || exit 1
      base=https://nodejs.org/dist/latest-v22.x
      curl -fsSL "$base/SHASUMS256.txt" -o SHASUMS256.txt || exit 1
      archive="$(awk -v a="$arch" '$2 ~ ("^node-v[0-9.]+-linux-" a "\\.tar\\.xz$") {print $2; exit}' SHASUMS256.txt)"
      [[ -n "$archive" ]] || exit 1
      curl -fsSL "$base/$archive" -o "$archive" || exit 1
      awk -v f="$archive" '$2==f' SHASUMS256.txt > checksum
      sha256sum -c checksum || exit 1
      mkdir -p "$tmp/node" "$(dirname "$NODE_DIR")" || exit 1
      tar -xJf "$archive" --strip-components=1 -C "$tmp/node" || exit 1
      # 新目录完整解压后才移入；不覆盖既有的用户 Node 安装。
      if [[ -e "$NODE_DIR" ]]; then
        mv "$NODE_DIR" "${NODE_DIR}.backup.$(date +%s).$$" || exit 1
      fi
      mv "$tmp/node" "$NODE_DIR" || exit 1
    ) || return 1
    use_local_node
    # 用户级入口，不覆盖已有文件或链接；npm 的相对链接依赖原始目录。
    mkdir -p "$HOME/.local/bin" || return 1
    local cmd
    for cmd in node npm npx; do
      if [[ ! -e "$HOME/.local/bin/$cmd" && ! -L "$HOME/.local/bin/$cmd" ]]; then
        ln -s "$NODE_DIR/bin/$cmd" "$HOME/.local/bin/$cmd" || return 1
      fi
    done
  fi
}

python_ready() { [[ -x "$PYTHON" ]] && (cd "$SERVER" && uv sync --offline --locked --inexact --check); }
install_python() { (cd "$SERVER" && uv sync --locked --inexact); }
module_ready() { "$PYTHON" -c "import $1"; }
install_module() { uv pip install --python "$PYTHON" "$2"; }

# 保留 macOS Cairo 动态库修复，否则已安装 CairoSVG 仍可能无法使用。
cairosvg_ready() {
  "$PYTHON" - <<'PYEOF'
import cairosvg
cairosvg.svg2png(bytestring=b'<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"/>')
PYEOF
}
install_cairosvg() {
  install_module cairosvg cairosvg || return 1
  if cairosvg_ready >/dev/null 2>&1; then return 0; fi
  [[ "$OS" == Darwin ]] || return 1
  local prefix
  prefix=$(brew --prefix cairo) || return 1
  [[ -r "$prefix/lib/libcairo.2.dylib" ]] || return 1
  "$PYTHON" - "$prefix/lib" <<'PYEOF' || return 1
import sys, sysconfig
from pathlib import Path
site = Path(sysconfig.get_path('purelib'))
assert site.is_relative_to(Path(sys.prefix))
lib = sys.argv[1]
(site / 'mentorly_macos_cairo.pth').write_text(
    f"import os; os.environ['DYLD_FALLBACK_LIBRARY_PATH'] = ':'.join(dict.fromkeys([{lib!r}] + [x for x in os.environ.get('DYLD_FALLBACK_LIBRARY_PATH', '').split(':') if x] + [os.path.expanduser('~/lib'), '/usr/local/lib', '/usr/lib']))\n")
PYEOF
  cairosvg_ready
}

chromium_ready() {
  [[ -x "$PYTHON" ]] || return 1
  "$PYTHON" - <<'PY'
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    browser = p.chromium.launch(timeout=15000)
    browser.close()
PY
}
install_chromium() {
  [[ -x "$PYTHON" ]] || return 1
  if [[ "$OS" == Linux && "$PM" == apt ]]; then
    # Playwright 官方系统依赖安装；仅在 Chromium 启动失败时执行。
    DEBIAN_FRONTEND=noninteractive "$PYTHON" -m playwright install-deps chromium || return 1
  elif [[ "$OS" == Linux && "$PM" == dnf ]]; then
    install_package nss nspr atk at-spi2-core cups-libs libdrm libX11 libXcomposite libXdamage libXext libXfixes libXrandr libxcb mesa-libgbm pango alsa-lib gtk3 libxkbcommon || return 1
  fi
  "$PYTHON" -m playwright install chromium
}

node_deps_ready() {
  (cd "$ROOT" && npm ls --all --include=dev --offline >/dev/null && node - <<'JS'
const manifest = require('./package.json');
const lock = require('./package-lock.json').packages[''];
for (const field of ['dependencies', 'devDependencies', 'optionalDependencies', 'peerDependencies']) {
  const a = manifest[field] || {}, b = lock[field] || {};
  if (Object.keys(a).length !== Object.keys(b).length || Object.keys(a).some(k => a[k] !== b[k])) process.exit(1);
}
for (const name of ['pptxgenjs', 'react-icons', 'sharp']) require.resolve(name);
require('sharp');
JS
  )
}
install_node_deps() {
  (cd "$ROOT" && npm install --include=dev --include=optional --package-lock=true --no-audit --no-fund)
}

# 检查 npm exec 已缓存的 MCP 版本，不启动 MCP 服务。
antv_ready() {
  local cache
  cache=$(npm config get cache) || return 1
  node - "$ROOT" "$cache" <<'JS'
const fs = require('fs'), path = require('path');
const [root, cache] = process.argv.slice(2);
const npx = path.join(cache, '_npx');
const dirs = [root, ...(fs.existsSync(npx) ? fs.readdirSync(npx).map(d => path.join(npx, d)) : [])];
for (const dir of dirs) {
  try {
    const base = path.join(dir, 'node_modules/@antv/mcp-server-chart');
    const pkg = require(path.join(base, 'package.json'));
    const bins = typeof pkg.bin === 'string' ? [pkg.bin] : Object.values(pkg.bin || {});
    if (pkg.version === '0.9.10' && bins.length && bins.every(b => fs.existsSync(path.join(base, b)))) process.exit(0);
  } catch (_) {}
}
process.exit(1);
JS
}
install_antv() { (cd "$ROOT" && npm exec --yes --package="$ANTV" -- node -e ''); }

kokoro_ready() {
  [[ -s "$KOKORO/config.json" && -s "$KOKORO/kokoro-v1_1-zh.pth" && -d "$KOKORO/voices" ]] || return 1
  local count
  count="$(find "$KOKORO/voices" -type f -name '*.pt' -size +0c | wc -l | tr -d '[:space:]')" || return 1
  [[ "$count" -ge 103 && -s "$KOKORO/voices/zf_001.pt" && -s "$KOKORO/voices/af_sol.pt" ]]
}
install_kokoro() {
  [[ -x "$SERVER/.venv/bin/hf" ]] || return 1
  mkdir -p "$KOKORO" || return 1
  "$SERVER/.venv/bin/hf" download hexgrad/Kokoro-82M-v1.1-zh \
    --include 'config.json' 'kokoro-v1_1-zh.pth' 'voices/*.pt' --local-dir "$KOKORO"
}

# 公开的 TFLite 优化版：Medium + SAME-L，不安装旧 PyTorch 环境。
bgm_source_ready() {
  [[ -s "$BGM/requirements.txt" && -s "$BGM/scripts/sa3_tflite.py" &&
     -s "$BGM/scripts/weights.py" && -s "$BGM/models/tokenizer.model" ]] &&
    grep -q 'def enc_rel(' "$BGM/scripts/weights.py" &&
    grep -q '"w8a8"' "$BGM/scripts/weights.py"
}
install_bgm_source() {
  mkdir -p "$(dirname "$SA3")" || return 1
  if [[ -d "$SA3/.git" ]]; then
    local changes
    changes=$(git -C "$SA3" status --porcelain --untracked-files=no) || return 1
    [[ -z "$changes" ]] || { echo 'Stable Audio 3 有本地修改，请先处理。' >&2; return 1; }
    git -C "$SA3" pull --ff-only
  else
    git clone --depth 1 https://github.com/Stability-AI/stable-audio-3.git "$SA3"
  fi
}
bgm_env_ready() {
  bgm_source_ready && [[ -x "$BGM_PY" ]] || return 1
  uv pip check --python "$BGM_PY" || return 1
  "$BGM_PY" - "$BGM/requirements.txt" <<'PYEOF' || return 1
from importlib.metadata import version
from packaging.requirements import Requirement
import sys
assert version("backports-strenum") == "1.2.8", "需要兼容版本 backports-strenum==1.2.8"
for raw in open(sys.argv[1]):
    line = raw.split('#', 1)[0].strip()
    if line:
        req = Requirement(line)
        if req.marker is None or req.marker.evaluate():
            assert req.specifier.contains(version(req.name), prereleases=True), str(req)
from ai_edge_litert import interpreter
import numpy, sentencepiece, soundfile, huggingface_hub
PYEOF
  (cd "$BGM" && "$BGM_PY" scripts/sa3_tflite.py --help >/dev/null)
}
install_bgm_env() {
  bgm_source_ready || return 1
  [[ -x "$BGM_PY" ]] || uv venv --python 3.11 "$BGM/.venv" || return 1
  uv pip install --python "$BGM_PY" -r "$BGM/requirements.txt" packaging \
    "backports-strenum==1.2.8"
}
# 使用官方公开 HTTPS 地址下载；已有本地权重或 HF 缓存优先复用。
bgm_weights() {
  "$BGM_PY" - "$BGM" "$SERVER/models/hf/hub" "$1" <<'PYEOF'
import subprocess
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile
from huggingface_hub import try_to_load_from_cache

root, cache = map(Path, sys.argv[1:3])
check = sys.argv[3] == 'check'
sys.path.insert(0, str(root / 'scripts'))
from weights import dit_rel, enc_rel, dec_rel, SHARED, FLAT_MANIFEST, REPO_ID

def valid(p):
    try:
        with p.open('rb') as f:
            return p.stat().st_size > 1024 and f.read(8)[4:] == b'TFL3'
    except OSError:
        return False

files = [dit_rel('medium', 'w8a8'), enc_rel('same-l', 'w8a8'),
         dec_rel('same-l', 'w8a8'), *(r for r, _ in SHARED)]
for rel in files:
    target = root / rel
    if valid(target):
        continue
    if check:
        sys.exit(f'缺失或无效：{rel}')
    if target.exists() and not target.is_symlink():
        sys.exit(f'请移走无效文件后重试：{target}')
    file = FLAT_MANIFEST[rel]
    target.parent.mkdir(parents=True, exist_ok=True)
    # 复用此前安装器保存的缓存及 Hugging Face 默认缓存，不访问网络。
    for cache_dir in (cache, None):
        cached = try_to_load_from_cache(REPO_ID, file, cache_dir=cache_dir)
        if isinstance(cached, str) and valid(Path(cached)):
            if target.is_symlink():
                target.unlink()
            target.symlink_to(Path(cached).resolve())
            break
    else:
        print(f'下载 {file}', flush=True)
        url = f'https://huggingface.co/{REPO_ID}/resolve/main/{file}'
        # 普通 HTTPS GET；不指定代理、镜像、TLS 版本或认证信息。
        with NamedTemporaryFile(dir=target.parent, prefix='.download-', delete=False) as f:
            temp = Path(f.name)
        try:
            subprocess.run(['curl', '--fail', '--location', '--retry', '2',
                            '--output', str(temp), url], check=True)
            if not valid(temp):
                sys.exit(f'下载文件不是有效的 TFLite 模型：{file}')
            temp.replace(target)
        except subprocess.CalledProcessError as exc:
            sys.exit(f'模型下载失败：{file}（curl exit {exc.returncode}）')
        finally:
            temp.unlink(missing_ok=True)
PYEOF
}
bgm_model_ready() { bgm_weights check; }
install_bgm_model() { bgm_weights install; }

hyperframes_cmd() {
  if [[ -x "$ROOT/node_modules/.bin/hyperframes" ]]; then
    "$ROOT/node_modules/.bin/hyperframes" "$@"
  elif has_cmd hyperframes; then
    hyperframes "$@"
  else
    return 1
  fi
}
hyperframes_ready() { hyperframes_cmd --version; }
install_hyperframes() {
  node_ready || return 1
  # 保留原脚本的全局 CLI 安装方式，不覆盖项目中已有可用的版本。
  npm install --global --prefix "$HOME/.local" hyperframes --no-audit --no-fund
}
video_browser_ready() {
  local browser
  browser="$(hyperframes_cmd browser path 2>/dev/null)" || return 1
  [[ -x "$browser" ]]
}
install_video_browser() { hyperframes_cmd browser ensure; }

main() {
  [[ $# -eq 0 ]] || { echo '直接运行脚本，无需参数。' >&2; return 2; }
  [[ -f "$SERVER/pyproject.toml" && -f "$SERVER/uv.lock" && -f "$ROOT/package.json" ]] || {
    echo '请将脚本放在项目 script/ 目录下。' >&2; return 1;
  }
  case "$OS/$ARCH" in
    Darwin/arm64|Darwin/x86_64|Linux/x86_64|Linux/aarch64|Linux/arm64) ;;
    *) echo "不支持的平台：$OS/$ARCH" >&2; return 1 ;;
  esac
  log "$OS $ARCH / $ROOT"
  setup_platform || return 1
  system_deps

  log '基础运行时'
  ensure uv has_cmd install_uv uv
  if ! node_ready; then
    if [[ "$PM" == brew ]]; then use_brew_node; else use_local_node; fi
  fi
  ensure 'Node.js >=22' node_ready install_node_runtime

  log 'Python 与 PPT 依赖'
  ensure '后端 Python 环境' python_ready install_python
  ensure skia-pathops module_ready install_module pathops skia-pathops
  ensure uharfbuzz module_ready install_module uharfbuzz uharfbuzz
  ensure CairoSVG cairosvg_ready install_cairosvg
  ensure edge-tts module_ready install_module edge_tts edge-tts
  ensure 'Playwright Chromium' chromium_ready install_chromium

  log 'Node.js 与 MCP'
  ensure 'Node 项目依赖' node_deps_ready install_node_deps
  ensure 'AntV MCP' antv_ready install_antv

  log '音频模型'
  ensure 'Kokoro TTS' kokoro_ready install_kokoro
  ensure 'Stable Audio 3 源码' bgm_source_ready install_bgm_source
  local before_bgm=$FAILED
  ensure 'Stable Audio 3 TFLite 环境' bgm_env_ready install_bgm_env
  if [[ $FAILED -eq $before_bgm ]]; then
    ensure 'Medium + SAME-L 权重' bgm_model_ready install_bgm_model
  else
    echo '[跳过] BGM 权重：TFLite 环境尚未就绪'
  fi

  log '视频渲染'
  ensure HyperFrames hyperframes_ready install_hyperframes
  ensure 'HyperFrames 浏览器' video_browser_ready install_video_browser

  log '安装结果'
  if [[ $FAILED -gt 0 ]]; then
    printf '失败：%s 项。处理上方错误后重新运行即可。\n' "$FAILED" >&2
    return 1
  fi
  echo '全部外部依赖已就绪。'
  if [[ "$OS" == Darwin ]] && ! has_cmd soffice; then
    echo '如后端无法找到 soffice，请将 LibreOffice.app/Contents/MacOS 加入 PATH。'
  fi
  echo '启动服务时请确保 uv、node、npm、hyperframes 位于 PATH。'
  if [[ "$PM" == brew && -x "$(brew --prefix node@22 2>/dev/null)/bin/node" ]]; then
    echo "Homebrew Node 路径：$(brew --prefix node@22)/bin"
  elif [[ "$OS" == Linux && -x "$NODE_DIR/bin/node" ]]; then
    echo "Node 路径：$NODE_DIR/bin"
  fi
}

main "$@"
