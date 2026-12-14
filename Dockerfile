FROM ghcr.io/astral-sh/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 AS uv
FROM python:3.12.12-slim@sha256:f3fa41d74a768c2fce8016b98c191ae8c1bacd8f1152870a3f9f87d350920b7c
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UV_PYTHON_DOWNLOADS=never PATH="/app/.venv/bin:$PATH"
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
COPY app ./app
RUN uv sync --locked --no-dev --no-editable && \
    groupadd --gid 10001 ota && useradd --uid 10001 --gid ota ota && \
    mkdir -p /data/firmware /data/tmp && chown -R 10001:10001 /data
USER 10001:10001
EXPOSE 8000
ENTRYPOINT ["ota-server"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
