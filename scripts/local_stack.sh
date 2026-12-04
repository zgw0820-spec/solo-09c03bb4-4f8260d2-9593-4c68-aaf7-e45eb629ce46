#!/usr/bin/env bash
# =============================================================================
# 无 Docker 环境下的本地 PostgreSQL 16 主+流复制备库自测栈（与 docker-compose
# 同构、同端口约定）。使用从 PGDG 下载并解压的原生 PG16 二进制，不需要 root。
#
#   scripts/local_stack.sh init    # 初始化主库 + 流复制备库 + 建库 + 导入 SQL
#   scripts/local_stack.sh start   # 启动（init 后或重启机器后）
#   scripts/local_stack.sh stop
#   scripts/local_stack.sh status
#
# 可覆盖变量：PG_BIN / PG_LIB / DATA_ROOT / PRIMARY_PORT / REPLICA_PORT 等。
# 本脚本仅用于本机自测；交付给用户的标准运行方式仍是 docker compose up。
# =============================================================================
set -euo pipefail

PG_BIN="${PG_BIN:-/tmp/ie-pg16/usr/lib/postgresql/16/bin}"
PG_LIB="${PG_LIB:-/tmp/ie-pg16/usr/lib/x86_64-linux-gnu}"
DATA_ROOT="${DATA_ROOT:-/tmp/ie-data}"
SOCK_DIR="${SOCK_DIR:-$DATA_ROOT/socks}"
PRIMARY_DATA="$DATA_ROOT/primary"
REPLICA_DATA="$DATA_ROOT/replica"
PRIMARY_PORT="${PRIMARY_PORT:-15432}"
REPLICA_PORT="${REPLICA_PORT:-15433}"
DB_USER="${DB_USER:-inspection}"
DB_PASS="${DB_PASS:-inspection_pw}"
DB_NAME="${DB_NAME:-inspection}"
REPL_USER="${REPL_USER:-replicator}"
REPL_PASS="${REPL_PASS:-replicator_pw}"
REPL_SLOT="${REPL_SLOT:-ie_replica_slot}"
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

export LD_LIBRARY_PATH="$PG_LIB${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
export PGPASSWORD="$DB_PASS"

psql_p() { "$PG_BIN/psql" -h 127.0.0.1 -p "$PRIMARY_PORT" -U "$DB_USER" -d "$1" -v ON_ERROR_STOP=1 "$@"; }
psql_r() { "$PG_BIN/psql" -h 127.0.0.1 -p "$REPLICA_PORT" -U "$DB_USER" -d "$DB_NAME" -v ON_ERROR_STOP=1 "$@"; }
# 首次建密码前走 Unix socket（pg_hba 中 local 为 trust），避免 TCP scram 无密码可登。
psql_local() { "$PG_BIN/psql" -h "$SOCK_DIR" -p "$PRIMARY_PORT" -U "$DB_USER" -d postgres -v ON_ERROR_STOP=1 "$@"; }

wait_ready() {
  local port="$1" label="$2"
  for i in $(seq 1 60); do
    if "$PG_BIN/pg_isready" -h 127.0.0.1 -p "$port" -U "$DB_USER" >/dev/null 2>&1; then
      echo "[local-stack] $label ready on port $port"
      return 0
    fi
    sleep 1
  done
  echo "[local-stack] $label never became ready" >&2
  return 1
}

write_hba() {
  local dir="$1"
  cat > "$dir/pg_hba.conf" <<EOF
local   all             all                                     trust
host    all             all                     127.0.0.1/32            scram-sha-256
host    all             all                     ::1/128                 scram-sha-256
host    replication     $REPL_USER              127.0.0.1/32            scram-sha-256
host    all             all                     0.0.0.0/0               scram-sha-256
EOF
}

cmd_init() {
  command -v "$PG_BIN/initdb" >/dev/null || { echo "PG_BIN 无效：$PG_BIN" >&2; exit 2; }
  mkdir -p "$SOCK_DIR" "$DATA_ROOT"

  if [ ! -s "$PRIMARY_DATA/PG_VERSION" ]; then
    echo "[local-stack] initdb primary -> $PRIMARY_DATA"
    "$PG_BIN/initdb" -D "$PRIMARY_DATA" -U "$DB_USER" \
      -E UTF8 --locale=C.UTF-8 --auth-local=trust --auth-host=scram-sha-256
    write_hba "$PRIMARY_DATA"
    cat >> "$PRIMARY_DATA/postgresql.conf" <<EOF

# ---- local self-test overrides ----
listen_addresses = '127.0.0.1'
port = $PRIMARY_PORT
unix_socket_directories = '$SOCK_DIR'
wal_level = replica
max_wal_senders = 10
max_replication_slots = 10
hot_standby = on
EOF
  else
    echo "[local-stack] primary data exists, skip initdb"
  fi

  start_primary

  echo "[local-stack] configure role/database/schema on primary (via local socket)"
  psql_local -c "ALTER ROLE $DB_USER WITH PASSWORD '$DB_PASS';"
  psql_local -c "DO \$\$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='$REPL_USER') THEN CREATE ROLE $REPL_USER WITH LOGIN REPLICATION PASSWORD '$REPL_PASS'; END IF; END \$\$;"
  if ! psql_local -tAc "SELECT 1 FROM pg_database WHERE datname='$DB_NAME'" | grep -q 1; then
    psql_local -c "CREATE DATABASE $DB_NAME OWNER $DB_USER;"
  fi
  PGPASSWORD="$DB_PASS" "$PG_BIN/psql" -h 127.0.0.1 -p "$PRIMARY_PORT" -U "$DB_USER" -d "$DB_NAME" \
    -v ON_ERROR_STOP=1 -f "$ROOT_DIR/sql/01_schema.sql"
  PGPASSWORD="$DB_PASS" "$PG_BIN/psql" -h 127.0.0.1 -p "$PRIMARY_PORT" -U "$DB_USER" -d "$DB_NAME" \
    -v ON_ERROR_STOP=1 -f "$ROOT_DIR/sql/02_seed.sql"

  if [ ! -s "$REPLICA_DATA/PG_VERSION" ]; then
    echo "[local-stack] pg_basebackup replica -> $REPLICA_DATA"
    rm -rf "$REPLICA_DATA"
    PGPASSWORD="$REPL_PASS" "$PG_BIN/pg_basebackup" \
      -h 127.0.0.1 -p "$PRIMARY_PORT" -U "$REPL_USER" \
      -D "$REPLICA_DATA" -Fp -Xs -P -R -C -S "$REPL_SLOT"
    # 用显式 primary_conninfo 替换 -R 生成的行。
    if [ -f "$REPLICA_DATA/postgresql.auto.conf" ]; then
      grep -v '^[[:space:]]*primary_conninfo' "$REPLICA_DATA/postgresql.auto.conf" > "$REPLICA_DATA/postgresql.auto.conf.tmp" || true
      mv "$REPLICA_DATA/postgresql.auto.conf.tmp" "$REPLICA_DATA/postgresql.auto.conf"
    fi
    cat >> "$REPLICA_DATA/postgresql.auto.conf" <<EOF
primary_conninfo = 'host=127.0.0.1 port=$PRIMARY_PORT user=$REPL_USER password=$REPL_PASS application_name=ie-replica'
port = $REPLICA_PORT
listen_addresses = '127.0.0.1'
unix_socket_directories = '$SOCK_DIR'
max_standby_streaming_delay = 0
hot_standby = on
hot_standby_feedback = off
EOF
    write_hba "$REPLICA_DATA"
  else
    echo "[local-stack] replica data exists, skip basebackup"
  fi

  start_replica
  echo "[local-stack] init complete."
  cmd_status
}

start_primary() {
  if "$PG_BIN/pg_ctl" -D "$PRIMARY_DATA" status >/dev/null 2>&1; then
    echo "[local-stack] primary already running"
  else
    mkdir -p "$SOCK_DIR"
    "$PG_BIN/pg_ctl" -D "$PRIMARY_DATA" -l "$DATA_ROOT/primary.log" -w start
    wait_ready "$PRIMARY_PORT" primary
  fi
}

start_replica() {
  if "$PG_BIN/pg_ctl" -D "$REPLICA_DATA" status >/dev/null 2>&1; then
    echo "[local-stack] replica already running"
  else
    "$PG_BIN/pg_ctl" -D "$REPLICA_DATA" -l "$DATA_ROOT/replica.log" -w start
    wait_ready "$REPLICA_PORT" replica
    # 确认处于恢复模式并已连上主库。
    for i in $(seq 1 30); do
      in_rec=$(PGPASSWORD="$DB_PASS" "$PG_BIN/psql" -h 127.0.0.1 -p "$REPLICA_PORT" -U "$DB_USER" -d "$DB_NAME" -tAc "SELECT pg_is_in_recovery();" 2>/dev/null || echo f)
      [ "$in_rec" = "t" ] && { echo "[local-stack] replica in recovery (streaming)"; break; }
      sleep 1
    done
  fi
}

cmd_start() { start_primary; start_replica; cmd_status; }

cmd_stop() {
  for d in "$REPLICA_DATA" "$PRIMARY_DATA"; do
    if "$PG_BIN/pg_ctl" -D "$d" status >/dev/null 2>&1; then
      "$PG_BIN/pg_ctl" -D "$d" stop -m fast || true
    fi
  done
  echo "[local-stack] stopped"
}

cmd_status() {
  echo "--- primary :$PRIMARY_PORT ---"
  "$PG_BIN/pg_ctl" -D "$PRIMARY_DATA" status 2>&1 || true
  PGPASSWORD="$DB_PASS" "$PG_BIN/psql" -h 127.0.0.1 -p "$PRIMARY_PORT" -U "$DB_USER" -d "$DB_NAME" \
    -c "SELECT pg_is_in_recovery() AS primary_is_recovery;" 2>&1 || true
  echo "--- replica :$REPLICA_PORT ---"
  "$PG_BIN/pg_ctl" -D "$REPLICA_DATA" status 2>&1 || true
  PGPASSWORD="$DB_PASS" "$PG_BIN/psql" -h 127.0.0.1 -p "$REPLICA_PORT" -U "$DB_USER" -d "$DB_NAME" \
    -c "SELECT pg_is_in_recovery() AS replica_is_recovery, pg_last_wal_receive_lsn() AS receive_lsn, pg_last_wal_replay_lsn() AS replay_lsn;" 2>&1 || true
  echo "--- replication slots ---"
  PGPASSWORD="$DB_PASS" "$PG_BIN/psql" -h 127.0.0.1 -p "$PRIMARY_PORT" -U "$DB_USER" -d postgres \
    -c "SELECT slot_name, slot_type, active FROM pg_replication_slots;" 2>&1 || true
}

case "${1:-status}" in
  init) cmd_init ;;
  start) cmd_start ;;
  stop) cmd_stop ;;
  status) cmd_status ;;
  *) echo "usage: $0 {init|start|stop|status}"; exit 2 ;;
esac
