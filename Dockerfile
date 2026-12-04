FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# 先装依赖，利用 Docker 层缓存。
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 应用代码、SQL 初始化脚本与演示脚本（demo_conflict.py 在容器内可直接编排冲突）。
COPY app ./app
COPY sql ./sql
COPY scripts ./scripts

RUN chmod +x /app/scripts/*.sh 2>/dev/null || true

EXPOSE 8000

# 容器内健康检查也可直接访问 /healthz。
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
