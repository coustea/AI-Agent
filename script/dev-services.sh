#!/usr/bin/env bash
# 本地 Mentorly 双服务统一启停脚本：FastAPI 后端(9999) → Vite 前端(5173)。
# 外部独立的 ModelGate 网关由其独立仓库自行启动，后端通过 server/config.yaml 的 model_gate.base_url + api_key 连接。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUNTIME_DIR="$ROOT/.dev-services"
LOG_DIR="$RUNTIME_DIR/logs"
PID_DIR="$RUNTIME_DIR/pids"
BACKEND_PORT=9999
FRONTEND_PORT=5173
SERVICES=(backend frontend)

mkdir -p "$LOG_DIR" "$PID_DIR"

info() { printf '[dev] %s\n' "$*"; }
warn() { printf '[dev] WARN %s\n' "$*" >&2; }
die() { printf '[dev] ERROR %s\n' "$*" >&2; exit 1; }

service_port() {
    case "$1" in
        backend) printf '%s' "$BACKEND_PORT" ;;
        frontend) printf '%s' "$FRONTEND_PORT" ;;
        *) return 1 ;;
    esac
}

service_health_url() {
    case "$1" in
        backend) printf 'http://127.0.0.1:%s/readyz' "$BACKEND_PORT" ;;
        frontend) printf 'http://localhost:%s/' "$FRONTEND_PORT" ;;
        *) return 1 ;;
    esac
}

listener_pids() {
    lsof -nP -iTCP:"$1" -sTCP:LISTEN -t 2>/dev/null | grep -E '^[0-9]+$' | sort -n -u || true
}

cwd_of() {
    lsof -a -p "$1" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p' | head -n 1 || true
}

pid_in_root() {
    local cwd
    cwd="$(cwd_of "$1")"
    case "$cwd" in
        "$ROOT"|"$ROOT"/*) return 0 ;;
        *) return 1 ;;
    esac
}

service_matches_command() {
    local name="$1" pid="$2" cmd
    cmd="$(ps -ww -p "$pid" -o command= 2>/dev/null || true)"
    case "$name" in
        backend) [[ "$cmd" == *"-m app.main"* ]] ;;
        frontend) [[ "$cmd" == *"$ROOT/node_modules/.bin/vite"* ]] ;;
        *) return 1 ;;
    esac
}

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

owned_listener_pids() {
    local port pid
    port="$(service_port "$1")"
    for pid in $(listener_pids "$port"); do
        if pid_in_root "$pid"; then
            printf '%s\n' "$pid"
        fi
    done
}

external_listener_pids() {
    local port pid
    port="$(service_port "$1")"
    for pid in $(listener_pids "$port"); do
        if ! pid_in_root "$pid"; then
            printf '%s\n' "$pid"
        fi
    done
}

join_lines() {
    awk 'NR == 1 { printf "%s", $0; next } { printf ",%s", $0 }'
}

first_owned_listener() {
    owned_listener_pids "$1" | sed -n '1p'
}

service_stop_pids() {
    local name="$1" pidfile_pid
    pidfile_pid="$(verified_pidfile_pid "$name")"
    {
        [ -n "$pidfile_pid" ] && printf '%s\n' "$pidfile_pid"
        owned_listener_pids "$name"
    } | sort -n -u || true
}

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

service_healthy() {
    curl -fs --max-time 2 -o /dev/null "$(service_health_url "$1")"
}

python_bin() {
    if [ -x "$ROOT/server/.venv/bin/python" ]; then
        printf '%s' "$ROOT/server/.venv/bin/python"
    elif [ -x "$ROOT/server/myvenv/bin/python" ]; then
        printf '%s' "$ROOT/server/myvenv/bin/python"
    else
        die "缺少 server/.venv/bin/python 或 server/myvenv/bin/python，请先执行 uv sync"
    fi
}

check_service_prerequisites() {
    local name="$1"
    case "$name" in
        backend)
            nc -z 127.0.0.1 3306 >/dev/null 2>&1 || die "MySQL 未监听 127.0.0.1:3306"
            python_bin >/dev/null
            [ -f "$ROOT/server/config.yaml" ] || die "缺少 server/config.yaml"
            ;;
        frontend)
            command -v node >/dev/null 2>&1 || die "缺少 node 命令"
            [ -x "$ROOT/node_modules/.bin/vite" ] || die "缺少 node_modules/.bin/vite，请先执行 npm install"
            ;;
    esac
}

require_dependency_health() {
    local name="$1"
    if [ "$name" = "frontend" ]; then
        local upstream
        upstream="$(service_health_url backend)"
        curl -fs --max-time 2 -o /dev/null "$upstream" \
            || die "后端未就绪（${upstream}），请先启动 backend"
    fi
}

launch_service() {
    local name="$1" pidfile="$PID_DIR/$1.pid" py
    case "$name" in
        backend)
            py="$(python_bin)"
            info "启动后端（:${BACKEND_PORT}）…"
            (
                cd "$ROOT/server"
                nohup env -u ALL_PROXY -u all_proxy \
                    NO_PROXY="127.0.0.1,localhost,::1" \
                    no_proxy="127.0.0.1,localhost,::1" \
                    "$py" -m app.main \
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

start_service() {
    local name="$1" port ext owned recorded
    port="$(service_port "$name")"
    ext="$(external_listener_pids "$name" | join_lines)"
    [ -z "$ext" ] || die "端口 ${port} 已被外部进程 PID ${ext} 占用"

    owned="$(first_owned_listener "$name")"
    if [ -n "$owned" ]; then
        if service_healthy "$name"; then
            printf '%s\n' "$owned" > "$PID_DIR/$name.pid"
            info "${name} 已在运行（PID ${owned}）"
            return 0
        fi
        die "${name} 占用端口 ${port} 但健康检查失败；请执行 $0 restart ${name}"
    fi
    recorded="$(verified_pidfile_pid "$name")"
    [ -z "$recorded" ] || die "${name} 记录进程 PID ${recorded} 未监听端口 ${port}，请先 stop"

    check_service_prerequisites "$name"
    require_dependency_health "$name"
    launch_service "$name"
}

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
    while [ "$i" -lt 10 ]; do
        alive=0
        for pid in $pids; do
            if kill -0 "$pid" 2>/dev/null; then alive=1; break; fi
        done
        [ "$alive" -eq 0 ] && break
        sleep 1
        i=$((i + 1))
    done
    remaining="$(service_stop_pids "$name")"
    for pid in $remaining; do
        info "强制结束 ${name}（PID ${pid}）…"
        kill -KILL "$pid" 2>/dev/null || true
    done
    rm -f "$PID_DIR/$name.pid"
}

status_one() {
    local name="$1" port pidfile_display="-" listeners listener_display="-" health="FAIL"
    port="$(service_port "$name")"
    [ -f "$PID_DIR/$name.pid" ] && pidfile_display="$(tr -d '[:space:]' < "$PID_DIR/$name.pid" 2>/dev/null || printf '-')"
    listeners="$(listener_pids "$port")"
    [ -n "$listeners" ] && listener_display="$(printf '%s\n' "$listeners" | join_lines)"
    service_healthy "$name" && health="OK"
    printf '%-10s port=%-5s pid=%-12s listener=%-16s http=%s\n' "$name" "$port" "$pidfile_display" "$listener_display" "$health"
}

usage() {
    cat <<'EOF'
用法: script/dev-services.sh {start|stop|restart|status} [backend|frontend]
注意: ModelGate 已分离为独立项目，请先启动独立 ModelGate 并在 server/config.yaml 配置 model_gate.base_url 与 api_key。
EOF
}

TARGET="${2:-all}"
case "$TARGET" in
    all|backend|frontend) ;;
    *) usage; exit 1 ;;
esac

target_selected() { [ "$TARGET" = "all" ] || [ "$TARGET" = "$1" ]; }

case "${1:-}" in
    start)
        for name in "${SERVICES[@]}"; do target_selected "$name" && start_service "$name"; done
        info "启动完成"
        ;;
    stop)
        for ((i=${#SERVICES[@]}-1; i>=0; i--)); do target_selected "${SERVICES[i]}" && stop_service "${SERVICES[i]}"; done
        info "停止完成"
        ;;
    restart)
        for name in "${SERVICES[@]}"; do target_selected "$name" && check_service_prerequisites "$name"; done
        [ "$TARGET" = "frontend" ] && require_dependency_health frontend
        for ((i=${#SERVICES[@]}-1; i>=0; i--)); do target_selected "${SERVICES[i]}" && stop_service "${SERVICES[i]}"; done
        for name in "${SERVICES[@]}"; do target_selected "$name" && start_service "$name"; done
        info "重启完成"
        ;;
    status)
        for name in "${SERVICES[@]}"; do target_selected "$name" && status_one "$name"; done
        ;;
    *) usage; exit 1 ;;
esac
