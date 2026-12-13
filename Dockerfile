# Stage 1: Dependency Builder
FROM python:3.12-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /build
COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt

# Stage 2: Hardened Non-Root Runtime
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src

RUN groupadd --gid 10001 shopbridge && \
    useradd --uid 10001 --gid shopbridge --shell /usr/sbin/nologin --create-home shopbridge

WORKDIR /app
COPY --from=builder /install /usr/local
COPY src/ /app/src/

RUN mkdir -p /app/data && chown -R shopbridge:shopbridge /app

USER shopbridge
EXPOSE 8090

HEALTHCHECK --interval=15s --timeout=5s --start-period=5s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8090/health', timeout=3)"

CMD ["uvicorn", "shopbridge.api.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8090"]
