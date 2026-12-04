#!/usr/bin/env bash
# PostgreSQL 16 流复制备库引导脚本（Docker Compose 演示用）。
#
# 首次启动（数据卷为空）：
#   1. 等待主库可连接；
#   2. 用 replicator 账号 pg_basebackup 拉取基础备份（-R 生成 standby.signal
#      与 primary_conninfo，-C -S 创建并复用复制槽）；
#   3. 显式写入带密码与 application_name 的 primary_conninfo；
#   4. 放入演示用 pg_hba.conf 并修正属主。
# 之后每次启动直接用官方镜像 entrypoint 拉起 postgres（hot_standby=on）。
set -euo pipefail

PGDATA="${PGDATA:-/var/lib/postgresql/data}"
PRIMARY_HOST="${PRIMARY_HOST:-pg-primary}"
PRIMARY_PORT="${PRIMARY_PORT:-5432}"
REPLICATION_USER="${REPLICATION_USER:-replicator}"
REPLICATION_PASSWORD="${REPLICATION_PASSWORD:-replicator_pw}"
REPLICATION_SLOT="${REPLICATION_SLOT:-ie_replica_slot}"
# 0 = 回放遇到冲突立即取消冲突查询，便于演示；生产可设为如 30s。
MAX_STANDBY_STREAMING_DELAY="${MAX_STANDBY_STREAMING_DELAY:-0}"
HBA_FILE="${HBA_FILE:-/etc/postgresql/pg_hba.conf}"

if [ ! -s "$PGDATA/PG_VERSION" ]; then
  echo "[replica] PGDATA empty -> pg_basebackup from ${PRIMARY_HOST}:${PRIMARY_PORT}"
  mkdir -p "$PGDATA"

  for i in $(seq 1 90); do
    if PGPASSWORD="$REPLICATION_PASSWORD" pg_isready \
        -h "$PRIMARY_HOST" -p "$PRIMARY_PORT" -U "$REPLICATION_USER" >/dev/null 2>&1; then
      echo "[replica] primary is ready"
      break
    fi
    echo "[replica] waiting for primary (attempt ${i}/90)..."
    sleep 2
  done

  rm -rf "${PGDATA:?}/"
  PGPASSWORD="$REPLICATION_PASSWORD" pg_basebackup \
    -h "$PRIMARY_HOST" -p "$PRIMARY_PORT" \
    -U "$REPLICATION_USER" \
    -D "$PGDATA" \
    -Fp -Xs -P -R -C -S "$REPLICATION_SLOT"

  # 替换 -R 生成的 primary_conninfo（补上密码与稳定的 application_name）。
  if [ -f "$PGDATA/postgresql.auto.conf" ]; then
    grep -v '^[[:space:]]*primary_conninfo' "$PGDATA/postgresql.auto.conf" \
      > "$PGDATA/postgresql.auto.conf.tmp" || true
    mv "$PGDATA/postgresql.auto.conf.tmp" "$PGDATA/postgresql.auto.conf"
  else
    : > "$PGDATA/postgresql.auto.conf"
  fi
  cat >> "$PGDATA/postgresql.auto.conf" <<EOF
primary_conninfo = 'host=${PRIMARY_HOST} port=${PRIMARY_PORT} user=${REPLICATION_USER} password=${REPLICATION_PASSWORD} application_name=ie-replica'
EOF

  cp "$HBA_FILE" "$PGDATA/pg_hba.conf"
  chown -R postgres:postgres "$PGDATA"
  chmod 0700 "$PGDATA"
  echo "[replica] base backup and standby configuration complete"
else
  echo "[replica] existing PGDATA detected, skipping base backup"
fi

# 交给官方 postgres 镜像的 entrypoint（处理 gosu 降权与启动）。
exec docker-entrypoint.sh postgres \
  -c hba_file="$HBA_FILE" \
  -c max_standby_streaming_delay="${MAX_STANDBY_STREAMING_DELAY}ms" \
  -c hot_standby=on \
  -c hot_standby_feedback=off
