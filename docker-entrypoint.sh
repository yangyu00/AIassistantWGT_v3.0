#!/bin/sh
# 容器入口：只读校验 / 按需全量重灌后 exec 在线进程。
# 与在线进程 lifespan 的「启动同步」构成幂等双保险：这里先给出清晰的诊断日志，
# 运行时 Excel 变更由 knowledge/sync.py 的轮询负责，不再需要人工重灌。
# 库路径取与在线侧相同的 app_config 装配结果，避免 KNOWLEDGE_DB_ROOT / FILENAME 改后漂移。
# 一次性只读任务（run.sh 的 ro 模式）所有卷只读，跳过下面的检查/重灌直接执行命令。
set -e
cd /app

if [ "${WGT_READONLY_TASK:-0}" = "1" ]; then
  exec "$@"
fi

DB_PATH="$(python -c 'from app_config import load_settings; print(load_settings()["services"]["KNOWLEDGE_DB_PATH"])')"

if [ ! -f "$DB_PATH" ]; then
  echo "[entrypoint] 首次启动，执行 python -m knowledge --db $DB_PATH"
  python -m knowledge --db "$DB_PATH"
else
  if ! check_output="$(python -m knowledge --check --db "$DB_PATH" 2>&1)"; then
    echo "[entrypoint] 知识库水位/列声明/同批次/源文件哈希校验未通过，原因："
    printf '%s\n' "$check_output"
    echo "[entrypoint] 执行全量重灌"
    python -m knowledge --db "$DB_PATH"
  else
    # 校验通过时也保留水位与数据质量告警，便于启动日志直接看出批次与冲突
    [ -z "$check_output" ] || printf '%s\n' "$check_output"
  fi
fi

exec "$@"
