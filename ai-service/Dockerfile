# Production non-root container for SupportFlow AI API and durable RuntimeWorker.
FROM python:3.12-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=9100

RUN groupadd -r -g 10001 supportflow \
    && useradd -r -u 10001 -g supportflow -d /app -s /sbin/nologin supportflow

WORKDIR /app
COPY requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY ai ./ai
RUN chown -R 10001:10001 /app
USER 10001:10001
EXPOSE 9100

HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=5 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9100/api/ai/health/ready', timeout=3)" || exit 1

CMD ["uvicorn", "ai.main:app", "--host", "0.0.0.0", "--port", "9100"]
