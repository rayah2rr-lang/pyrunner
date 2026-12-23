FROM python:3.11-slim

# tini reaps orphaned children; bubblewrap gives each run a namespace when the
# host allows unprivileged user namespaces (the bot detects it at startup and
# falls back to rlimits when it cannot).
RUN apt-get update \
 && apt-get install -y --no-install-recommends tini bubblewrap \
 && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    PYRUN_DATA=/data \
    PYRUN_TIME_LIMIT=60 \
    PYRUN_CPU_LIMIT=60 \
    PYRUN_MEM_MB=512 \
    PYRUN_FILE_MB=10 \
    PYRUN_MAX_OUTPUT=3200 \
    PYRUN_QUOTA_HOUR=60 \
    PYRUN_PUBLIC=0 \
    PYRUN_SANDBOX=auto \
    PYRUN_LLM_ORDER=openrouter,cloudflare,huggingface,gemini,groq

WORKDIR /app
COPY pyrunner.py webui.py store.py telegram_toolkit.py /app/
RUN mkdir -p /data

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python3", "-u", "/app/pyrunner.py"]
