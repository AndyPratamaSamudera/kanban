# Kanban AI Worker in a container, so AI-written code does not run directly on the host.
#   docker build -t kanban-worker worker/
#   docker run -d --restart unless-stopped --name kanban-worker \
#     -v $PWD/worker.toml:/app/worker.toml:ro --network host kanban-worker
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir aider-chat
WORKDIR /app
COPY worker.py /app/worker.py
ENTRYPOINT ["python", "/app/worker.py", "--config", "/app/worker.toml"]
