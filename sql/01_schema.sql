-- 巡检明细表（值班员按设备号 + 日期导出的业务表）。
CREATE TABLE IF NOT EXISTS inspection_records (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    device_id     text        NOT NULL,
    inspect_date  date        NOT NULL,
    item_code     text        NOT NULL,
    item_name     text        NOT NULL,
    result        text        NOT NULL CHECK (result IN ('pass', 'warning', 'fail')),
    value         numeric(12, 3),
    inspector     text,
    remark        text,
    created_at    timestamptz NOT NULL DEFAULT now(),
    -- 同一设备同一天同一巡检项唯一，保证种子/演示脚本可幂等重跑。
    CONSTRAINT uq_inspection_device_date_item UNIQUE (device_id, inspect_date, item_code)
);

-- 导出查询的主过滤索引：device_id + inspect_date。
CREATE INDEX IF NOT EXISTS idx_inspection_device_date
    ON inspection_records (device_id, inspect_date);

COMMENT ON TABLE inspection_records IS '巡检明细：值班员按设备号和日期导出';
