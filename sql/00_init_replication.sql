-- 00: 创建流复制账号（主库初始化时由 docker-entrypoint-initdb.d 自动执行一次）。
-- 与 docker-compose.yml 中 REPLICATION_USER / REPLICATION_PASSWORD 默认值保持一致。
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'replicator') THEN
        CREATE ROLE replicator WITH LOGIN REPLICATION PASSWORD 'replicator_pw';
    END IF;
END
$$;

-- 允许复制账号从 Compose 网络连接（pg_hba.conf 中也有对应规则）。
SELECT 'replication role ensured' AS status;
