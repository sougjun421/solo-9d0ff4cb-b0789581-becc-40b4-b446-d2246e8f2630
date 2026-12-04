FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    FLASH_DB=/data/flash.db

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py storage.py ./
COPY templates ./templates

RUN mkdir -p /data
VOLUME ["/data"]

EXPOSE 5000

# 单 worker + 多线程：进程内 threading.Lock 串行化写操作，
# SQLite WAL 保证跨重启持久化；切勿开多 worker（多进程会绕过锁）。
CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--workers", "1", "--threads", "8", "--timeout", "120", "app:app"]
