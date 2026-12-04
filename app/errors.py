"""导出流程的业务异常；由 FastAPI 异常处理器转成统一 JSON 错误响应。"""
from __future__ import annotations


class ExportError(Exception):
    """导出失败。status_code 决定 HTTP 状态码；任何情况下都不会返回半份 CSV。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 500,
        attempts: int = 0,
        retries: int = 0,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.attempts = attempts
        self.retries = retries
