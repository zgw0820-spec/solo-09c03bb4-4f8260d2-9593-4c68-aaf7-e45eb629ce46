"""FastAPI 应用：巡检明细 CSV 导出接口。

启动（容器内）：uvicorn app.main:app --host 0.0.0.0 --port 8000
本地自测：  PYTHONPATH=/tmp/ie-pylibs uvicorn app.main:app --port 8000
"""
from __future__ import annotations

import logging
from datetime import date
from urllib.parse import quote

import psycopg
from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response

from .config import load_settings
from .diagnose import DiagnosticError, diagnose_replication
from .errors import ExportError
from .export import export_inspection_csv

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("ie.api")

app = FastAPI(
    title="巡检明细导出 API",
    description=(
        "值班员按设备号 + 日期导出巡检明细。正常从 PostgreSQL 16 流复制备库取数；"
        "仅当查询被备库 WAL 回放取消时，在请求总时限内重跑。"
        "成功返回单个快照下的完整 CSV（含取数库与重试次数标记）；失败返回 JSON 错误。"
        "另提供只读的 WAL 复制延迟诊断接口 /api/v1/diagnostics/replication，"
        "区分 WAL 未到备库磁盘与已到未回放。"
    ),
    version="1.1.0",
)

settings = load_settings()


@app.exception_handler(ExportError)
async def export_error_handler(_request: Request, exc: ExportError) -> JSONResponse:
    logger.warning(
        "export request failed: code=%s status=%s attempts=%s retries=%s msg=%s",
        exc.code,
        exc.status_code,
        exc.attempts,
        exc.retries,
        exc.message,
    )
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "error": {
                "code": exc.code,
                "message": exc.message,
                "attempts": exc.attempts,
                "retries": exc.retries,
            }
        },
    )


@app.exception_handler(DiagnosticError)
async def diagnostic_error_handler(
    _request: Request, exc: DiagnosticError
) -> JSONResponse:
    logger.warning(
        "diagnostic request failed to start: code=%s status=%s msg=%s",
        exc.code,
        exc.status_code,
        exc.message,
    )
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": exc.code, "message": exc.message}},
    )


@app.exception_handler(RequestValidationError)
async def validation_error_handler(
    _request: Request, exc: RequestValidationError
) -> JSONResponse:
    return JSONResponse(
        status_code=400,
        content={
            "error": {
                "code": "invalid_request",
                "message": "参数校验失败：device_id 为必填设备号；date 必须是 YYYY-MM-DD 格式的日期。",
                "details": exc.errors(),
            }
        },
    )


@app.get("/", tags=["meta"])
def root() -> dict:
    return {
        "service": "inspection-detail-export",
        "version": app.version,
        "endpoints": {
            "export": "/api/v1/inspections/export?device_id=<设备号>&date=YYYY-MM-DD",
            "diagnose_replication": (
                "/api/v1/diagnostics/replication?timeout=<秒>&interval=<秒>"
            ),
            "health": "/healthz",
            "docs": "/docs",
        },
    }


@app.get("/healthz", tags=["meta"])
def healthz() -> JSONResponse:
    """检查备库可达性与恢复状态（不做导出、不占用主库）。"""
    try:
        with psycopg.connect(
            settings.dsn,
            application_name="ie-export-health",
            connect_timeout=5,
        ) as conn:
            row = conn.execute(
                "SELECT 1, pg_is_in_recovery(), version()"
            ).fetchone()
        return JSONResponse(
            status_code=200,
            content={
                "status": "ok",
                "database_reachable": True,
                "in_recovery": bool(row[1]),
                "source_role": settings.source_role,
                "source_label": settings.source_label,
                "server_version": row[2],
            },
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("healthz check failed: %s", exc)
        return JSONResponse(
            status_code=503,
            content={
                "status": "unavailable",
                "source_label": settings.source_label,
                "error": str(exc),
            },
        )


@app.get("/api/v1/inspections/export", tags=["export"])
def export_inspections(
    device_id: str = Query(
        ..., min_length=1, max_length=64, description="设备号，例如 DEV-1001"
    ),
    date: date = Query(..., description="巡检日期，格式 YYYY-MM-DD，例如 2026-12-03"),
) -> Response:
    """导出指定设备、指定日期的全部巡检明细 CSV。

    成功响应：``text/csv`` 完整文件；响应头 ``X-Export-Source`` /
    ``X-Export-Source-Database`` / ``X-Export-Attempts`` /
    ``X-Export-Retry-Count`` / ``X-Export-Snapshot`` 标明取数库与重试情况；
    CSV 末两列同样写入 ``source_database`` 与 ``retry_count``。
    """
    device_id = device_id.strip()
    logger.info(
        "export requested: device_id=%s date=%s source=%s label=%s total_timeout=%ss",
        device_id,
        date.isoformat(),
        settings.source_role,
        settings.source_label,
        settings.total_timeout_seconds,
    )

    result = export_inspection_csv(
        settings=settings,
        device_id=device_id,
        inspect_date=date,
    )

    # RFC 5987 同时给出 ASCII filename 与 UTF-8 filename*，兼容中文/特殊字符。
    encoded_filename = quote(result.filename)
    headers = {
        "Content-Disposition": (
            f'attachment; filename="{result.filename}"; '
            f"filename*=UTF-8''{encoded_filename}"
        ),
        "X-Export-Source": result.source_role,
        "X-Export-Source-Database": result.source_label,
        "X-Export-Attempts": str(result.attempts),
        "X-Export-Retry-Count": str(result.retries),
        "X-Export-Snapshot": result.snapshot,
        "X-Export-Row-Count": str(result.row_count),
        "Cache-Control": "no-store",
        "Pragma": "no-cache",
    }
    return Response(
        content=result.csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers=headers,
    )


@app.get("/api/v1/diagnostics/replication", tags=["diagnostics"])
def diagnose_replication_endpoint(
    timeout: float | None = Query(
        None,
        ge=0.1,
        le=settings.diag_max_timeout_seconds,
        description=(
            "本次诊断总时限（秒），默认 DIAG_TIMEOUT_SECONDS（10），"
            f"上限 DIAG_MAX_TIMEOUT_SECONDS（{settings.diag_max_timeout_seconds:g}）。"
            "每次请求独立计时，断线重连不重置。"
        ),
    ),
    interval: float | None = Query(
        None,
        ge=0.02,
        le=10.0,
        description="备库取样间隔（秒），默认 DIAG_POLL_INTERVAL_SECONDS（0.25）。",
    ),
) -> JSONResponse:
    """诊断“主库已提交但备库导出看不到”的 WAL 复制延迟。

    流程：开始时向主库取一次 ``pg_current_wal_flush_lsn()`` 作为**固定目标**
    （后续写入不抬高目标），然后轮询现有备库的 ``pg_last_wal_receive_lsn()``
    （落盘）与 ``pg_last_wal_replay_lsn()``（回放），分别记录首次确认到达
    目标的耗时；回放确认即返回。到期未确认则按末次取样给出
    ``received_not_replayed`` / ``not_received`` / ``undetermined`` 结论。

    全程只读状态函数，不写库、不影响导出。HTTP 状态恒为 200（诊断完成并给出
    结论）；仅当无法取得主库目标或观察对象不是备库时返回 503 JSON 错误。
    """
    logger.info(
        "diagnosis requested: timeout=%s interval=%s replica=%s primary=%s",
        timeout,
        interval,
        settings.source_label,
        settings.diag_primary_label,
    )
    result = diagnose_replication(
        settings=settings,
        timeout_seconds=timeout,
        poll_interval_seconds=interval,
    )
    return JSONResponse(
        status_code=200,
        content=result.to_dict(),
        headers={
            "X-Diagnosis-Status": result.status,
            "Cache-Control": "no-store",
            "Pragma": "no-cache",
        },
    )
