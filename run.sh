#!/usr/bin/env bash
# AIassistantWGT v3.0 部署运行器：围绕 docker run 拼装全部运行时参数。
# 镜像不构建、不导入；改代码/改 .env 后重跑本脚本即可（整个项目目录挂到工作目录）。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="${PROJECT_ROOT:-$SCRIPT_DIR}"
WORKDIR="/app"
IMAGE="${IMAGE:-docker.io/library/aiassistantwgt-v3:latest}"
CONTAINER_NAME="${CONTAINER_NAME:-wgt3}"
DETACH="${DETACH:-1}"
STARTUP_CHECK_SECONDS="${STARTUP_CHECK_SECONDS:-30}"
HOST_UID="$(id -u)"
HOST_GID="$(id -g)"
TZ_VALUE="${TZ:-Asia/Shanghai}"
SECCOMP_OPT="${SECCOMP_OPT:-unconfined}"     # 0 关闭；其它值换成自定义 profile
LOG_MAX_LINES="${LOG_MAX_LINES:-2000}"
RUN_LOG="${PROJECT_ROOT}/log/run.log"
CMD=()
MODE="serve"
PORT_CLI=""

usage() {
  cat <<'EOF'
用法: ./run.sh [模式] [选项] [-- <一次性命令...>]

模式:
  serve                 常驻在线服务（默认；DETACH=1 后台，不加 --rm）
  selfcheck             一次性离线自检 python tests/selfcheck.py（前台、--rm）
  ro                    一次性只读任务 ./run.sh ro -- python -m knowledge --check
                        白名单: python -m knowledge --check / python -m req_log --check /
                                python tests/selfcheck.py
  interactive           前台交互运行镜像 Cmd（DETACH=0，-i [-t]，--rm）
  -h|--help             显示本帮助

选项:
  --port N              端口覆盖（命令行 > .env > 默认 7878）；会生成 .env.port-override
                         并以只读卷挂到 /app/.env，保证 -p 与进程监听同一解析值

环境变量:
  IMAGE                 镜像引用名，默认 docker.io/library/aiassistantwgt-v3:latest
  CONTAINER_NAME        容器名，默认 wgt3
  PROJECT_ROOT          项目根目录，默认 run.sh 所在目录（挂到 /app）
  DETACH                1 后台（默认）；0 前台（加 --rm -i [-t]）
  STARTUP_CHECK_SECONDS 启动后秒退自检窗口，默认 30
  SECCOMP_OPT           unconfined（默认）/ 0 关闭 / <自定义 profile 值>
  TZ                    容器时区，默认 Asia/Shanghai（以 -e TZ 注入）
  LOG_MAX_LINES         run.log 保留行数，默认 2000
EOF
}

# ---------- 参数解析 ----------
while [ "$#" -gt 0 ]; do
  case "$1" in
    serve|selfcheck|ro|interactive) MODE="$1"; shift ;;
    -h|--help) usage; exit 0 ;;
    --port) [ "$#" -ge 2 ] || { echo "[run.sh] --port 缺参数" >&2; exit 2; }; PORT_CLI="$2"; shift 2 ;;
    --) shift; CMD=("$@"); break ;;
    *) CMD=("$@"); break ;;
  esac
done

# ---------- 端口解析：命令行 > .env > 默认 ----------
DEFAULT_PORT=7878
port_from_env() {
  local f="${PROJECT_ROOT}/.env" v=""
  [ -f "$f" ] || { echo "$DEFAULT_PORT"; return; }
  v="$(grep -E '^[[:space:]]*WGT_PORT[[:space:]]*=' "$f" | tail -1 | cut -d= -f2- | tr -d '[:space:]' || true)"
  case "$v" in ''|*[!0-9]*) echo "$DEFAULT_PORT" ;; *) echo "$v" ;; esac
}
ENV_PORT="$(port_from_env)"
if [ -n "$PORT_CLI" ]; then PORT="$PORT_CLI"; else PORT="$ENV_PORT"; fi
case "$PORT" in ''|*[!0-9]*) echo "[run.sh] 端口非法: $PORT" >&2; exit 2 ;; esac
if [ "$PORT" -lt 1 ] || [ "$PORT" -gt 65535 ]; then echo "[run.sh] 端口越界: $PORT" >&2; exit 2; fi

# 应用只读 .env 文件、不读系统环境变量：命令行覆盖端口时生成只读覆盖文件，
# 作为嵌套卷挂到 /app/.env，使 -p 映射与 uvicorn 监听取到同一个解析值。
OVERRIDE=""
if [ "$PORT" != "$ENV_PORT" ]; then
  OVERRIDE="${PROJECT_ROOT}/.env.port-override"
  if [ -f "${PROJECT_ROOT}/.env" ]; then
    sed -E "s/^[[:space:]]*WGT_PORT[[:space:]]*=.*/WGT_PORT=${PORT}/" "${PROJECT_ROOT}/.env" > "$OVERRIDE"
  else
    printf 'WGT_PORT=%s\n' "$PORT" > "$OVERRIDE"
  fi
  if ! grep -q "^WGT_PORT=${PORT}$" "$OVERRIDE"; then printf 'WGT_PORT=%s\n' "$PORT" >> "$OVERRIDE"; fi
fi

# ---------- 公共 DOCKER_ARGS（后台/前台/一次性任务都生效） ----------
DOCKER_ARGS=(--pull=never
             --user "${HOST_UID}:${HOST_GID}"
             -e "TZ=${TZ_VALUE}"
             -v "${PROJECT_ROOT}:${WORKDIR}")
SECCOMP_EFFECTIVE="(关闭)"
if [ "$SECCOMP_OPT" != "0" ]; then
  DOCKER_ARGS+=(--security-opt "seccomp=${SECCOMP_OPT}")
  SECCOMP_EFFECTIVE="seccomp=${SECCOMP_OPT}"
fi
if [ -n "$OVERRIDE" ]; then
  DOCKER_ARGS+=(-v "${OVERRIDE}:/app/.env:ro")
fi
if [ "$MODE" = "ro" ] || [ "$MODE" = "selfcheck" ]; then
  DOCKER_ARGS+=(-e "WGT_READONLY_TASK=1")
fi

# ---------- 日志归档（落挂载卷，容器删掉数据不丢） ----------
trim_run_log() {
  [ -f "$RUN_LOG" ] || return 0
  local tmp="${RUN_LOG}.tmp"
  tail -n "$LOG_MAX_LINES" "$RUN_LOG" > "$tmp" 2>/dev/null || true
  mv "$tmp" "$RUN_LOG" 2>/dev/null || true
}
archive_logs() {
  mkdir -p "${PROJECT_ROOT}/log"
  docker logs --timestamps "$CONTAINER_NAME" >> "$RUN_LOG" 2>&1 || true
  trim_run_log
}

# ---------- 容器名处理 ----------
prepare_name() {
  local st
  st="$(docker inspect -f '{{.State.Running}}' "$CONTAINER_NAME" 2>/dev/null || true)"
  if [ "$st" = "true" ]; then
    echo "[run.sh] 拒绝启动：容器 $CONTAINER_NAME 正在运行；先 docker stop $CONTAINER_NAME 再重跑" >&2
    exit 3
  fi
  if [ "$st" = "false" ]; then
    archive_logs
    docker rm "$CONTAINER_NAME" >/dev/null 2>&1 || true
  fi
}

# ---------- 启动后自检 ----------
startup_check() {
  local st rc
  sleep "$STARTUP_CHECK_SECONDS"
  st="$(docker inspect -f '{{.State.Running}}' "$CONTAINER_NAME" 2>/dev/null || true)"
  rc="$(docker inspect -f '{{.RestartCount}}' "$CONTAINER_NAME" 2>/dev/null || echo 0)"
  echo "[run.sh] ${STARTUP_CHECK_SECONDS}s 秒退自检: Running=${st:-unknown} RestartCount=${rc:-0}"
  if [ "${rc:-0}" -gt 0 ] 2>/dev/null; then
    echo "[run.sh] 告警：RestartCount=${rc}，疑似崩溃循环，请查 docker logs --timestamps $CONTAINER_NAME 与 log/run.log" >&2
  fi
  [ "$st" = "true" ] || { echo "[run.sh] 自检未通过：容器未处于 Running" >&2; return 1; }
}

# ---------- 前置 ----------
if [ ! -f "${PROJECT_ROOT}/requirements.txt" ]; then
  echo "[run.sh] 项目根目录不对：$PROJECT_ROOT 缺 requirements.txt" >&2; exit 2
fi

# ---------- 入口脚本执行位 ----------
# codeload 包体内的 docker-entrypoint.sh 无执行位（664），且 run.sh 把整个项目目录
# 挂到 /app 覆盖了镜像层，Dockerfile 里的 RUN chmod +x 对实际入口不生效；
# ENTRYPOINT ["./docker-entrypoint.sh"] 要求宿主侧文件可执行，故每次启动前补齐。
ENTRYPOINT_SH="${PROJECT_ROOT}/docker-entrypoint.sh"
if [ ! -f "$ENTRYPOINT_SH" ]; then
  echo "[run.sh] 项目根目录不对：$PROJECT_ROOT 缺 docker-entrypoint.sh" >&2; exit 2
fi
if ! chmod +x "$ENTRYPOINT_SH"; then
  echo "[run.sh] 无法为 docker-entrypoint.sh 添加执行位，请检查 $PROJECT_ROOT 的写权限" >&2; exit 2
fi

if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
  echo "[run.sh] 镜像 $IMAGE 不存在，请先 docker load -i aiassistantwgt-v3-selfcontained.tar 或 docker build" >&2
  exit 2
fi

echo "[run.sh] 用户 : ${HOST_UID}:${HOST_GID}（非 root，与当前终端一致）"
echo "[run.sh] seccomp : ${SECCOMP_EFFECTIVE}"
echo "[run.sh] 挂载 : ${PROJECT_ROOT} -> ${WORKDIR} （整个项目）"
echo "[run.sh] 端口 : ${PORT}:${PORT}（命令行 > .env > 默认；-p 与进程监听同一解析值）"
echo "[run.sh] 时区 : -e TZ=${TZ_VALUE}；镜像 : ${IMAGE}；容器名 : ${CONTAINER_NAME}"

case "$MODE" in
  ro|selfcheck)
    if [ "$MODE" = "selfcheck" ]; then CMD=(python tests/selfcheck.py); fi
    [ "${#CMD[@]}" -gt 0 ] || { echo "[run.sh] ro 模式需 -- <命令>" >&2; exit 2; }
    case "${CMD[*]}" in
      "python -m knowledge --check"|"python -m req_log --check"|"python tests/selfcheck.py") ;;
      *) echo "[run.sh] 一次性只读任务白名单外命令被拒绝：${CMD[*]}" >&2; exit 2 ;;
    esac
    echo "[run.sh] 模式 : 一次性只读任务（前台、--rm）"
    echo "[run.sh] docker run 参数 : ${DOCKER_ARGS[*]} --rm ${IMAGE} ${CMD[*]}"
    exec docker run "${DOCKER_ARGS[@]}" --rm "$IMAGE" "${CMD[@]}"
    ;;
  interactive)
    DETACH=0
    echo "[run.sh] 模式 : 交互前台（--rm -i [-t]）"
    if [ -t 0 ] && [ -t 1 ]; then DOCKER_ARGS+=(-t); fi
    echo "[run.sh] docker run 参数 : ${DOCKER_ARGS[*]} --rm -i ${IMAGE}"
    exec docker run "${DOCKER_ARGS[@]}" --rm -i "$IMAGE"
    ;;
  serve)
    prepare_name
    if [ "$DETACH" = "1" ]; then
      DOCKER_ARGS+=(-d --name "$CONTAINER_NAME" --restart unless-stopped
                    --log-opt max-size=10m --log-opt max-file=3
                    --cpus=2 -p "${PORT}:${PORT}")
    else
      DOCKER_ARGS+=(--rm -i -p "${PORT}:${PORT}")
      [ -t 0 ] && [ -t 1 ] && DOCKER_ARGS+=(-t)
    fi
    echo "[run.sh] 模式 : 常驻在线服务（DETACH=${DETACH}）"
    echo "[run.sh] docker run 参数 : ${DOCKER_ARGS[*]} ${IMAGE}"
    if [ "$DETACH" = "1" ]; then
      docker run "${DOCKER_ARGS[@]}" "$IMAGE"
      echo "[run.sh] 容器 $CONTAINER_NAME 已启动：http://127.0.0.1:${PORT}/api/chat_agent"
      startup_check
    else
      exec docker run "${DOCKER_ARGS[@]}" "$IMAGE"
    fi
    ;;
esac
