#!/usr/bin/env bash
# 本地三服务统一启停：ModelGate(9998) → 后端(9999) → 前端(5173)。
# 依赖 MySQL(3306) 与 Redis(6379) 需提前就绪；ModelGate 与 Mentorly 使用同一 MySQL schema，
# 默认 Key 由 ModelGate 签发、加密保存并解密返回，需为网关设置 MODELGATE_KEY_ENCRYPTION_KEY（至少 32 字节）；
# 可导出 MENTORLY_JWT_SECRET / MODELGATE_JWT_SECRET（用于后端登录及网关管理接口验签）。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUNTIME_DIR="$ROOT/.dev-services"
LOG_DIR="$RUNTIME_DIR/logs"
PID_DIR="$RUNTIME_DIR/pids"
GATEWAY_PORT=9998
BACKEND_PORT=9999
FRONTEND_PORT=5173

mkdir -p "$LOG_DIR" "$PID_DIR" "$RUNTIME_DIR/go-cache"

info() { printf '[dev] %s\n' "$*"; }
warn() { printf '[dev] WARN %s\n' "$*" >&2; }
die() { printf '[dev] ERROR %s\n' "$*" >&2; exit 1; }

port_pid() {
    lsof -nP -iTCP:"$1" -sTCP:LISTEN -t 2>/dev/null | head -n 1 || true
}

cwd_of() {
    lsof -a -p "$1" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p' | head -n 1 || true
}

owner_in_root() {
    local pid cwd
    pid="$(port_pid "$1")"
    [ -n "$pid" ] || return 1
    cwd="$(cwd_of "$pid")"
    case "$cwd" in
        "$ROOT"|"$ROOT"/*) printf '%s' "$pid"; return 0 ;;
        *) return 1 ;;
    esac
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

check_prerequisites() {
    local port name
    for pair in "3306:MySQL" "6379:Redis"; do
        port="${pair%%:*}"
        name="${pair##*:}"
        nc -z 127.0.0.1 "$port" >/dev/null 2>&1 || die "${name} 未监听 127.0.0.1:${port}，请先启动 docker compose 中的 mysql/redis"
    done
    [ -x "$ROOT/server/.venv/bin/python" ] || die "缺少 server/.venv/bin/python，请先执行 uv sync"
    [ -x "$ROOT/node_modules/.bin/vite" ] || die "缺少 node_modules/.bin/vite，请先执行 npm install"
    command -v go >/dev/null 2>&1 || die "缺少 go 命令"
    grep -q "port: $GATEWAY_PORT" "$ROOT/model-gate/config.yaml" || die "model-gate/config.yaml 未将端口设为 $GATEWAY_PORT"
    grep -q "base_url:.*127.0.0.1:$GATEWAY_PORT" "$ROOT/server/config.yaml" || die "server/config.yaml 的 model_gate.base_url 未指向 127.0.0.1:$GATEWAY_PORT"
    if grep -q 'MODELGATE_JWT_SECRET' "$ROOT/model-gate/config.yaml" && [ -z "${MODELGATE_JWT_SECRET:-}" ]; then
        die "model-gate/config.yaml 使用 \${MODELGATE_JWT_SECRET} 占位，请先导出 MODELGATE_JWT_SECRET"
    fi
    [ -n "${MODELGATE_KEY_ENCRYPTION_KEY:-}" ] \
        || die "未设置 MODELGATE_KEY_ENCRYPTION_KEY；请生成至少 32 字节的随机密钥并注入 ModelGate 环境"
}

build_gateway() {
    info "构建 ModelGate 二进制…"
    (cd "$ROOT/model-gate" && GOCACHE="$RUNTIME_DIR/go-cache" go build -o "$RUNTIME_DIR/modelgate" ./cmd/server)
}

start_gateway() {
    local pidfile="$PID_DIR/gateway.pid" owner
    owner="$(port_pid "$GATEWAY_PORT")"
    if [ -n "${owner}" ]; then
        if [ -f "$pidfile" ] && [ "$(cat "$pidfile")" = "${owner}" ]; then
            info "ModelGate 已在运行（PID ${owner}）"
            return
        fi
        die "端口 ${GATEWAY_PORT} 已被 PID ${owner} 占用，请先执行 stop 或手动关闭该进程"
    fi
    build_gateway
    info "启动 ModelGate（:${GATEWAY_PORT}）…"
    (
        cd "$ROOT/model-gate"
        nohup env GOCACHE="$RUNTIME_DIR/go-cache" "$RUNTIME_DIR/modelgate" \
            >> "$LOG_DIR/gateway.log" 2>&1 &
        echo $! > "$pidfile"
    )
    wait_http "http://127.0.0.1:$GATEWAY_PORT/health" "ModelGate" 60
}

start_backend() {
    local pidfile="$PID_DIR/backend.pid" owner
    owner="$(port_pid "$BACKEND_PORT")"
    if [ -n "${owner}" ]; then
        if [ -f "$pidfile" ] && [ "$(cat "$pidfile")" = "${owner}" ]; then
            info "后端已在运行（PID ${owner}）"
            return
        fi
        die "端口 ${BACKEND_PORT} 已被 PID ${owner} 占用，请先执行 stop 或手动关闭该进程"
    fi
    curl -fs --max-time 2 -o /dev/null "http://127.0.0.1:$GATEWAY_PORT/health" \
        || die "ModelGate 未就绪，请先启动 gateway"
    info "启动后端（:${BACKEND_PORT}）…"
    (
        cd "$ROOT/server"
        nohup env \
            NO_PROXY="127.0.0.1,localhost,::1" \
            no_proxy="127.0.0.1,localhost,::1" \
            "$ROOT/server/.venv/bin/python" -m app.main \
            >> "$LOG_DIR/backend.log" 2>&1 &
        echo $! > "$pidfile"
    )
    wait_http "http://127.0.0.1:$BACKEND_PORT/healthz" "后端 /healthz" 60
    wait_http "http://127.0.0.1:$BACKEND_PORT/readyz" "后端 /readyz" 30
}

start_frontend() {
    local pidfile="$PID_DIR/frontend.pid" owner
    owner="$(port_pid "$FRONTEND_PORT")"
    if [ -n "${owner}" ]; then
        if [ -f "$pidfile" ] && [ "$(cat "$pidfile")" = "${owner}" ]; then
            info "前端已在运行（PID ${owner}）"
            return
        fi
        die "端口 ${FRONTEND_PORT} 已被 PID ${owner} 占用，请先执行 stop 或手动关闭该进程"
    fi
    curl -fs --max-time 2 -o /dev/null "http://127.0.0.1:$BACKEND_PORT/healthz" \
        || die "后端未就绪，请先启动 backend"
    info "启动前端 Vite（:${FRONTEND_PORT}）…"
    (
        cd "$ROOT"
        nohup env VITE_API_TARGET="http://127.0.0.1:$BACKEND_PORT" \
            "$ROOT/node_modules/.bin/vite" \
            >> "$LOG_DIR/frontend.log" 2>&1 &
        echo $! > "$pidfile"
    )
    wait_http "http://localhost:${FRONTEND_PORT}/" "前端 Vite" 60
}

stop_one() {
    local name="$1" port="$2" pidfile="$PID_DIR/$1.pid" pid="" owner="" i=0
    if [ -f "$pidfile" ]; then
        pid="$(cat "$pidfile")"
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            info "停止 ${name}（PID ${pid}）…"
            kill -TERM "$pid" 2>/dev/null || true
        fi
    fi
    if owner="$(owner_in_root "$port")"; then
        if [ -n "${owner}" ] && [ "${owner}" != "${pid}" ]; then
            info "停止 ${name} 占用的残留进程（PID ${owner}）…"
            kill -TERM "${owner}" 2>/dev/null || true
        fi
    fi
    while [ "$i" -lt 10 ] && [ -n "$(port_pid "$port")" ]; do
        sleep 1
        i=$((i + 1))
    done
    if [ -n "$(port_pid "$port")" ]; then
        for p in $(lsof -nP -iTCP:"$port" -sTCP:LISTEN -t 2>/dev/null || true); do
            case "$(cwd_of "$p")" in
                "$ROOT"|"$ROOT"/*) kill -KILL "$p" 2>/dev/null || true ;;
                *) warn "端口 $port 仍被外部 PID $p 占用，未强制结束" ;;
            esac
        done
    fi
    rm -f "$pidfile"
}

status_one() {
    local name="$1" port="$2" pidfile="$PID_DIR/$1.pid" pid="-" owner health="-"
    if [ -f "$pidfile" ]; then
        pid="$(cat "$pidfile")"
        kill -0 "$pid" 2>/dev/null || pid="$pid(已退出)"
    fi
    owner="$(port_pid "$port")"
    case "$name" in
        gateway) health="http://127.0.0.1:$port/health" ;;
        backend) health="http://127.0.0.1:$port/readyz" ;;
        frontend) health="http://localhost:${port}/" ;;
    esac
    if curl -fs --max-time 2 -o /dev/null "$health"; then
        health="OK"
    else
        health="FAIL"
    fi
    printf '%-10s port=%-5s pid=%-12s listener=%-8s http=%s\n' \
        "$name" "$port" "$pid" "${owner:--}" "$health"
}

usage() {
    cat <<'EOF'
用法: script/dev-services.sh {start|stop|restart|status} [gateway|backend|frontend]
  start    按 gateway → backend → frontend 顺序启动并等待健康检查
  stop     按 frontend → backend → gateway 顺序停止
  restart  先 stop 再 start
  status   查看三个服务的 PID、监听与 HTTP 健康状态
不带第二个参数时操作全部三个服务。日志与 PID 位于 .dev-services/。
EOF
}

TARGET="${2:-all}"
case "$TARGET" in
    all|gateway|backend|frontend) ;;
    *) usage; exit 1 ;;
esac

case "${1:-}" in
    start)
        check_prerequisites
        case "$TARGET" in
            all|gateway) start_gateway ;;
        esac
        case "$TARGET" in
            all|backend) start_backend ;;
        esac
        case "$TARGET" in
            all|frontend) start_frontend ;;
        esac
        info "启动完成"
        ;;
    stop)
        case "$TARGET" in
            all|frontend) stop_one frontend "$FRONTEND_PORT" ;;
        esac
        case "$TARGET" in
            all|backend) stop_one backend "$BACKEND_PORT" ;;
        esac
        case "$TARGET" in
            all|gateway) stop_one gateway "$GATEWAY_PORT" ;;
        esac
        info "停止完成"
        ;;
    restart)
        $0 stop "$TARGET"
        $0 start "$TARGET"
        ;;
    status)
        case "$TARGET" in
            all|gateway) status_one gateway "$GATEWAY_PORT" ;;
        esac
        case "$TARGET" in
            all|backend) status_one backend "$BACKEND_PORT" ;;
        esac
        case "$TARGET" in
            all|frontend) status_one frontend "$FRONTEND_PORT" ;;
        esac
        ;;
    *)
        usage
        exit 1
        ;;
esac
