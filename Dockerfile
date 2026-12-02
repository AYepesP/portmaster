FROM python:3.12-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1

# Install the package into the image. Do not copy .env, the SQLite snapshot,
# or a host virtualenv; those are mounted or injected at runtime.
COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install --no-cache-dir .

EXPOSE 8765

CMD ["python", "-m", "portmaster.mcp_server"]
