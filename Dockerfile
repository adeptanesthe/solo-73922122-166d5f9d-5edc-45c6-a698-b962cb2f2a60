# APNG 倒放 API —— 纯 Python 标准库实现，无需 pip 安装任何依赖。
FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    APNG_REVERSE_HOST=0.0.0.0 \
    APNG_REVERSE_PORT=8080

WORKDIR /app

# 先拷贝包与样片/示例/测试（.dockerignore 已排除 .git 与缓存）
COPY apng_reverse/ ./apng_reverse/
COPY samples/ ./samples/
COPY examples/ ./examples/
COPY tests/ ./tests/
COPY README.md ./README.md
COPY requirements.txt ./requirements.txt

# 非 root 运行；/tmp 可写（合成帧落盘目录）
RUN useradd --create-home --uid 10001 appuser \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 8080

HEALTHCHECK --interval=10s --timeout=5s --start-period=5s --retries=5 \
    CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3); sys.exit(0 if r.status==200 else 1)"

# 监听地址/端口可用环境变量覆盖：APNG_REVERSE_HOST / APNG_REVERSE_PORT
CMD ["python", "-m", "apng_reverse.server"]
