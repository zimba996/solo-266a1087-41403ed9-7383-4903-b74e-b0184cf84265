FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# 先装依赖，利用 Docker 层缓存
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 复制应用与内置样例（样例也可从页面下载 / 直接运行）
COPY app ./app
COPY samples ./samples

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=5s --start-period=5s --retries=12 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3).status == 200 else 1)"

# 单 worker：下载令牌保存在进程内存中；多线程处理请求
CMD ["gunicorn", "-w", "1", "--threads", "4", "--bind", "0.0.0.0:8000", "app.server:app"]
