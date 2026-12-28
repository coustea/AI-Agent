#!/usr/bin/env bash
# 本地三服务统一启停脚本：ModelGate(9998) → Mentorly 后端(9999) → Vite 前端(5173)。
# 职责边界：按服务依赖顺序启动并等待健康检查，按逆序停止，重启前统一校验前提；
# 以端口监听进程和仓库归属识别服务，不信任陈旧或失配的 pidfile，绝不终止仓库外进程。
# 副作用：构建 .dev-services/modelgate、写 logs/pids 目录并启动/停止本仓库服务进程；
# 启动网关需 MySQL/Redis、Go 与网关环境变量，启动后端只需 MySQL 与 server/myvenv，
# 启动前端只需 Vite 与已就绪后端；已运行服务在幂等 start 时不重复校验启动前提。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUNTIME_DIR="$ROOT/.dev-services"
LOG_DIR="$RUNTIME_DIR/logs"
PID_DIR="$RUNTIME_DIR/pids"
GATEWAY_PORT=9998
BACKEND_PORT=9999
FRONTEND_PORT=5173
SERVICES=(gateway backend frontend)

mkdir -p "$LOG_DIR" "$PID_DIR" "$RUNTIME_DIR/go-cache"

info() { printf '[dev] %s\n' "$*"; }
warn() { printf '[dev] WARN %s\n' "$*" >&2; }
die() { printf '[dev] ERROR %s\n' "$*" >&2; exit 1; }

# 返回指定服务对应的监听端口。
service_port() {
    case "$1" in
        gateway) printf '%s' "$GATEWAY_PORT" ;;
        backend) printf '%s' "$BACKEND_PORT" ;;
        frontend) printf '%s' "$FRONTEND_PORT" ;;
        *) return 1 ;;
    esac
}

# 返回指定服务的健康检查 URL；后端使用就绪探针，避免前端连到未完成初始化的后端。
service_health_url() {
    case "$1" in
        gateway) printf 'http://127.0.0.1:%s/health' "$GATEWAY_PORT" ;;
        backend) printf 'http://127.0.0.1:%s/readyz' "$BACKEND_PORT" ;;
        frontend) printf 'http://localhost:%s/' "$FRONTEND_PORT" ;;
        *) return 1 ;;
    esac
}

# 列出端口上的全部监听 PID，按数值去重排序，避免双栈或子进程监听漏判。
listener_pids() {
    lsof -nP -iTCP:"$1" -sTCP:LISTEN -t 2>/dev/null | grep -E '^[0-9]+$' | sort -n -u || true
}

# 读取进程工作目录；进程退出或无权限时返回空值。
cwd_of() {
    lsof -a -p "$1" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p' | head -n 1 || true
}

# 判断进程是否属于当前仓库；外部或无法读取工作目录的进程一律视为非本仓库进程。
pid_in_root() {
    local cwd
    cwd="$(cwd_of "$1")"
    case "$cwd" in
        "$ROOT"|"$ROOT"/*) return 0 ;;
        *) return 1 ;;
    esac
}

# 校验 pidfile 记录的进程命令行确实是该服务的启动命令，防止 PID 复用误杀同仓库其他进程。
service_matches_command() {
    local name="$1" pid="$2" cmd
    cmd="$(ps -ww -p "$pid" -o command= 2>/dev/null || true)"
    case "$name" in
        gateway) [[ "$cmd" == *"$RUNTIME_DIR/modelgate"* ]] ;;
        backend) [[ "$cmd" == *"$ROOT/server/myvenv/bin/python"* && "$cmd" == *"-m app.main"* ]] ;;
        frontend) [[ "$cmd" == *"$ROOT/node_modules/.bin/vite"* ]] ;;
        *) return 1 ;;
    esac
}

# 读取 pidfile 中仍存活、属于仓库且命令行匹配该服务的 PID；无效或已退出时输出空。
verified_pidfile_pid() {
    local name="$1" pidfile="$PID_DIR/$1.pid" pid
    [ -f "$pidfile" ] || return 0
    pid="$(tr -d '[:space:]' < "$pidfile" 2>/dev/null || true)"
    case "$pid" in
        ''|*[!0-9]*) return 0 ;;
    esac
    kill -0 "$pid" 2>/dev/null || return 0
    pid_in_root "$pid" || return 0
    service_matches_command "$name" "$pid" || return 0
    printf '%s\n' "$pid"
}

# 列出端口上属于本仓库的监听 PID（去重），这些进程才是 stop 可终止的对象。
owned_listener_pids() {
    local port pid
    port="$(service_port "$1")"
    for pid in $(listener_pids "$port"); do
        if pid_in_root "$pid"; then
            printf '%s\n' "$pid"
        fi
    done
}

# 列出端口上的非本仓库监听 PID；调用方用空值判断端口是否被外部进程占用。
external_listener_pids() {
    local port pid
    port="$(service_port "$1")"
    for pid in $(listener_pids "$port"); do
        if ! pid_in_root "$pid"; then
            printf '%s\n' "$pid"
        fi
    done
}

# 将逐行 PID 合并为逗号分隔文本，用于日志与错误提示。
join_lines() {
    awk 'NR == 1 { printf "%s", $0; next } { printf ",%s", $0 }'
}

# 返回首个本仓库监听 PID，作为幂等确认和 pidfile 对齐的权威值。
first_owned_listener() {
    owned_listener_pids "$1" | sed -n '1p'
}

# 收集停止该服务应发送信号的 PID：本仓库监听进程 + 命令行匹配的 pidfile 进程。
service_stop_pids() {
    local name="$1" pidfile_pid
    pidfile_pid="$(verified_pidfile_pid "$name")"
    {
        [ -n "$pidfile_pid" ] && printf '%s\n' "$pidfile_pid"
        owned_listener_pids "$name"
    } | sort -n -u || true
}

# 轮询健康检查端点，直到返回成功或超时退出；超时视为启动失败。
wait_http() {
    local url="$1" name="$2" timeout="$3" i=0
    while [ "$i" -lt "$timeout" ]; do
        if curl -fs --max-time 2 -o /dev/null "$url"; then
            info "$name 就绪：$url"
            return 0
        fi
        sleep 1
        i=$((i + 1))
    done
    die "$name 在 ${timeout}s 内未通过健康检查：$url"
}

# 校验指定服务的健康检查端点是否可达。
service_healthy() {
    curl -fs --max-time 2 -o /dev/null "$(service_health_url "$1")"
}

# 确认所需本地数据服务端口已监听；参数为 1 时同时要求 ModelGate 使用的 Redis。
require_data_services() {
    local need_redis="${1:-0}" pair port name
    local pairs=("3306:MySQL")
    if [ "$need_redis" = "1" ]; then
        pairs+=("6379:Redis")
    fi
    for pair in "${pairs[@]}"; do
        port="${pair%%:*}"
        name="${pair##*:}"
        nc -z 127.0.0.1 "$port" >/dev/null 2>&1 \
            || die "${name} 未监听 127.0.0.1:${port}，请先启动 docker compose 中的 mysql/redis"
    done
}

# 校验配置文件中 ${NAME} 形式引用的环境变量均已设置；只报告变量名，不输出任何配置值。
require_env_references() {
    local file="$1" label="$2" ref name
    while IFS= read -r ref; do
        [ -n "$ref" ] || continue
        name="${ref:2:$(( ${#ref} - 3 ))}"
        if [ -z "$(printenv "$name" 2>/dev/null || true)" ]; then
            die "${label} 引用环境变量 \${${name}}，请先导出 ${name}"
        fi
    done < <(grep -Ev '^[[:space:]]*#' "$file" \
        | grep -oE '\$\{[A-Za-z_][A-Za-z0-9_]*\}' \
        | sort -u || true)
}

# 仅校验 model.json 实际声明的活跃厂商在 provider.json 中引用的 ${NAME} 环境变量；只报告变量名，不输出任何配置值。
require_active_provider_envs() {
    local model_file="$1" provider_file="$2" name
    while IFS= read -r name; do
        [ -n "$name" ] || continue
        if [ -z "$(printenv "$name" 2>/dev/null || true)" ]; then
            die "活跃厂商配置引用环境变量 \${${name}}，请先导出 ${name}"
        fi
    done < <(python3 - "$model_file" "$provider_file" <<'PY'
import json, re, sys

with open(sys.argv[1], encoding="utf-8") as mf:
    models = json.load(mf)
with open(sys.argv[2], encoding="utf-8") as pf:
    providers = json.load(pf)

active = {str(k).strip() for k in (models.get("providers") or {})}
env_names = set()
pattern = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
for raw_name, cfg in providers.items():
    if str(raw_name).strip() not in active or not isinstance(cfg, dict):
        continue
    for field in ("base_url", "api_key"):
        value = cfg.get(field)
        if isinstance(value, str):
            env_names.update(pattern.findall(value))
for env_name in sorted(env_names):
    print(env_name)
PY
)
}

# 校验默认 Key 加密密钥已注入且不少于 32 字节；错误信息不回显密钥内容。
require_encryption_key() {
    local key="${MODELGATE_KEY_ENCRYPTION_KEY:-}" bytes
    [ -n "$key" ] \
        || die "未设置 MODELGATE_KEY_ENCRYPTION_KEY；请生成至少 32 字节的随机密钥并注入 ModelGate 环境"
    bytes="$(printf '%s' "$key" | LC_ALL=C wc -c | tr -d '[:space:]')"
    [ "$bytes" -ge 32 ] \
        || die "MODELGATE_KEY_ENCRYPTION_KEY 长度不足 32 字节"
}

# 校验单个服务自身启动所需的静态前提；不检查其他服务当前是否在线。
check_service_prerequisites() {
    local name="$1"
    case "$name" in
        gateway)
            require_data_services 1
            command -v go >/dev/null 2>&1 || die "缺少 go 命令"
            [ -f "$ROOT/model-gate/config.yaml" ] || die "缺少 model-gate/config.yaml"
            [ -f "$ROOT/model-gate/provider.json" ] || die "缺少 model-gate/provider.json，请先准备供应商配置"
            grep -q "port: $GATEWAY_PORT" "$ROOT/model-gate/config.yaml" \
                || die "model-gate/config.yaml 未将端口设为 $GATEWAY_PORT"
            require_env_references "$ROOT/model-gate/config.yaml" "model-gate/config.yaml"
            require_active_provider_envs "$ROOT/model-gate/model.json" "$ROOT/model-gate/provider.json"
            require_encryption_key
            ;;
        backend)
            require_data_services 0
            [ -x "$ROOT/server/myvenv/bin/python" ] || die "缺少 server/myvenv/bin/python，请先执行 UV_PROJECT_ENVIRONMENT=myvenv uv sync"
            [ -f "$ROOT/server/config.yaml" ] || die "缺少 server/config.yaml"
            grep -q "base_url:.*127.0.0.1:$GATEWAY_PORT" "$ROOT/server/config.yaml" \
                || die "server/config.yaml 的 model_gate.base_url 未指向 127.0.0.1:$GATEWAY_PORT"
            ;;
        frontend)
            command -v node >/dev/null 2>&1 || die "缺少 node 命令"
            [ -x "$ROOT/node_modules/.bin/vite" ] || die "缺少 node_modules/.bin/vite，请先执行 npm install"
            ;;
    esac
}

# 校验未随本次操作重启的上游服务当前健康，避免停掉下游后才发现上游不可用。
require_dependency_health() {
    local name="$1" upstream_service upstream_name upstream
    case "$name" in
        backend)
            upstream_service="gateway"
            upstream_name="ModelGate"
            upstream="$(service_health_url gateway)"
            ;;
        frontend)
            upstream_service="backend"
            upstream_name="后端"
            upstream="$(service_health_url backend)"
            ;;
        *) return 0 ;;
    esac
    curl -fs --max-time 2 -o /dev/null "$upstream" \
        || die "${upstream_name} 未就绪（${upstream}），请先启动或修复 ${upstream_service}"
}

# 构建 ModelGate 二进制到 .dev-services，供 start/restart 启动使用。
build_gateway() {
    info "构建 ModelGate 二进制…"
    (cd "$ROOT/model-gate" && GOCACHE="$RUNTIME_DIR/go-cache" go build -o "$RUNTIME_DIR/modelgate" ./cmd/server)
}

# 启动指定服务并等待健康检查通过；调用方须已完成前提与依赖校验。
launch_service() {
    local name="$1" pidfile="$PID_DIR/$1.pid"
    case "$name" in
        gateway)
            build_gateway
            info "启动 ModelGate（:${GATEWAY_PORT}）…"
            (
                cd "$ROOT/model-gate"
                # 移除不兼容的 socks ALL_PROXY，HTTP(S)_PROXY 仍可供外部上游使用。
                nohup env -u ALL_PROXY -u all_proxy GOCACHE="$RUNTIME_DIR/go-cache" "$RUNTIME_DIR/modelgate" \
                    >> "$LOG_DIR/gateway.log" 2>&1 &
                echo $! > "$pidfile"
            )
            wait_http "$(service_health_url gateway)" "ModelGate" 60
            ;;
        backend)
            info "启动后端（:${BACKEND_PORT}）…"
            (
                cd "$ROOT/server"
                # httpx 初始化时会解析 ALL_PROXY 且不接受 socks:// 方案，需在本地启动前移除。
                nohup env -u ALL_PROXY -u all_proxy \
                    NO_PROXY="127.0.0.1,localhost,::1" \
                    no_proxy="127.0.0.1,localhost,::1" \
                    "$ROOT/server/myvenv/bin/python" -m app.main \
                    >> "$LOG_DIR/backend.log" 2>&1 &
                echo $! > "$pidfile"
            )
            wait_http "http://127.0.0.1:$BACKEND_PORT/healthz" "后端 /healthz" 60
            wait_http "$(service_health_url backend)" "后端 /readyz" 30
            ;;
        frontend)
            info "启动前端 Vite（:${FRONTEND_PORT}）…"
            (
                cd "$ROOT"
                nohup env VITE_API_TARGET="http://127.0.0.1:$BACKEND_PORT" \
                    "$ROOT/node_modules/.bin/vite" \
                    >> "$LOG_DIR/frontend.log" 2>&1 &
                echo $! > "$pidfile"
            )
            wait_http "$(service_health_url frontend)" "前端 Vite" 60
            ;;
    esac
}

# 幂等启动单个服务：已运行则只确认健康并校正 pidfile；否则校验前提后启动。
start_service() {
    local name="$1" port ext owned recorded
    port="$(service_port "$name")"

    # 外部进程占用端口时不能启动，也不能把它当成本仓库服务。
    ext="$(external_listener_pids "$name" | join_lines)"
    if [ -n "$ext" ]; then
        die "端口 ${port} 已被外部进程 PID ${ext} 占用，请先手动关闭该进程"
    fi

    owned="$(first_owned_listener "$name")"
    if [ -n "$owned" ]; then
        if service_healthy "$name"; then
            # pidfile 只是辅助记录；发现多个仓库监听进程时以实际监听 PID 对齐。
            printf '%s\n' "$owned" > "$PID_DIR/$name.pid"
            info "${name} 已在运行（PID ${owned}）"
            return 0
        fi
        die "${name} 由仓库进程 PID ${owned} 占用端口 ${port}，但健康检查失败；请执行 $0 restart ${name}"
    fi

    # pidfile 记录的服务进程仍存活却未监听端口，说明处于异常半启动状态，禁止叠加第二个实例。
    recorded="$(verified_pidfile_pid "$name")"
    if [ -n "$recorded" ]; then
        die "${name} 记录的进程 PID ${recorded} 仍存活但未监听端口 ${port}，请先执行 $0 stop ${name}"
    fi

    check_service_prerequisites "$name"
    require_dependency_health "$name"
    launch_service "$name"
}

# 停止单个服务：只终止本仓库监听进程和命令行匹配的 pidfile 进程，清理 pidfile 并保留外部进程。
stop_service() {
    local name="$1" port pid pids remaining ext i=0 alive
    port="$(service_port "$name")"
    pids="$(service_stop_pids "$name")"
    if [ -z "$pids" ]; then
        ext="$(external_listener_pids "$name" | join_lines)"
        [ -z "$ext" ] || warn "端口 ${port} 被外部进程 PID ${ext} 占用，未处理"
        rm -f "$PID_DIR/$name.pid"
        info "${name} 未在运行"
        return 0
    fi

    for pid in $pids; do
        info "停止 ${name}（PID ${pid}）…"
        kill -TERM "$pid" 2>/dev/null || true
    done

    # 等待优雅退出，避免立即强杀导致数据落盘或端口释放竞态。
    while [ "$i" -lt 10 ]; do
        alive=0
        for pid in $pids; do
            if kill -0 "$pid" 2>/dev/null; then
                alive=1
                break
            fi
        done
        [ "$alive" -eq 0 ] && break
        sleep 1
        i=$((i + 1))
    done

    # 重新按端口与命令行收集残留 PID，确保等待期间新派生或忽略 TERM 的进程仍被清理。
    remaining="$(service_stop_pids "$name")"
    for pid in $remaining; do
        info "强制结束 ${name}（PID ${pid}）…"
        kill -KILL "$pid" 2>/dev/null || true
    done

    ext="$(external_listener_pids "$name" | join_lines)"
    [ -z "$ext" ] || warn "端口 ${port} 仍被外部进程 PID ${ext} 占用，未强制结束"
    rm -f "$PID_DIR/$name.pid"
}

# 重启前统一预检：校验全部目标服务的静态前提，并确认不会被重启的上游当前健康。
preflight_restart() {
    local name
    for name in "${SERVICES[@]}"; do
        if target_selected "$name"; then
            check_service_prerequisites "$name"
        fi
    done
    # 仅重启单个下游服务时，其上游不在重启序列内，必须先确认上游可用再停止下游。
    if [ "$TARGET" != "all" ]; then
        case "$TARGET" in
            backend|frontend) require_dependency_health "$TARGET" ;;
        esac
    fi
}

# 输出单个服务的 PID、监听与 HTTP 健康状态；不修改任何进程或文件。
status_one() {
    local name="$1" port pidfile_display="-" listeners listener_display="-" health="FAIL"
    port="$(service_port "$name")"
    if [ -f "$PID_DIR/$name.pid" ]; then
        pidfile_display="$(tr -d '[:space:]' < "$PID_DIR/$name.pid" 2>/dev/null || true)"
        [ -n "$pidfile_display" ] || pidfile_display="-"
    fi
    listeners="$(listener_pids "$port")"
    if [ -n "$listeners" ]; then
        listener_display="$(printf '%s\n' "$listeners" | join_lines)"
    fi
    if service_healthy "$name"; then
        health="OK"
    fi
    printf '%-10s port=%-5s pid=%-12s listener=%-16s http=%s\n' \
        "$name" "$port" "$pidfile_display" "$listener_display" "$health"
}

usage() {
    cat <<'EOF'
用法: script/dev-services.sh {start|stop|restart|status} [gateway|backend|frontend]
  start    按 gateway → backend → frontend 顺序幂等启动并等待健康检查
  stop     按 frontend → backend → gateway 顺序停止本仓库服务
  restart  先统一校验静态前提与未重启上游健康，再按序停止并启动目标服务
  status   查看服务的 pidfile、端口监听 PID 与 HTTP 健康状态
不带第二个参数时操作全部三个服务。日志与 PID 位于 .dev-services/。
已运行服务执行 start 时跳过启动前提检查，不会因缺少启动环境变量而报错。
EOF
}

# 判断某服务是否在本次操作目标范围内（all 或精确名称）。
target_selected() {
    [ "$TARGET" = "all" ] || [ "$TARGET" = "$1" ]
}

TARGET="${2:-all}"
case "$TARGET" in
    all|gateway|backend|frontend) ;;
    *) usage; exit 1 ;;
esac

case "${1:-}" in
    start)
        for name in "${SERVICES[@]}"; do
            if target_selected "$name"; then
                start_service "$name"
            fi
        done
        info "启动完成"
        ;;
    stop)
        # 逆序停止避免前端继续代理已退出的后端或网关。
        for ((i=${#SERVICES[@]}-1; i>=0; i--)); do
            name="${SERVICES[i]}"
            if target_selected "$name"; then
                stop_service "$name"
            fi
        done
        info "停止完成"
        ;;
    restart)
        preflight_restart
        for ((i=${#SERVICES[@]}-1; i>=0; i--)); do
            name="${SERVICES[i]}"
            if target_selected "$name"; then
                stop_service "$name"
            fi
        done
        for name in "${SERVICES[@]}"; do
            if target_selected "$name"; then
                start_service "$name"
            fi
        done
        info "重启完成"
        ;;
    status)
        for name in "${SERVICES[@]}"; do
            if target_selected "$name"; then
                status_one "$name"
            fi
        done
        ;;
    *)
        usage
        exit 1
        ;;
esac
