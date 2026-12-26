# syntax=docker/dockerfile:1.7
# SPL + two Hugging Face chat assistants.
# Build the application image once; docker-compose.yml selects the command per service.

FROM python:3.12-slim@sha256:aa943ce411423c7582288f18707ff66eddcbaeb510502d747a72aeb34f30d159 AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
COPY requirements-role-b.txt /tmp/requirements.txt
RUN /opt/venv/bin/pip install --no-cache-dir -r /tmp/requirements.txt


FROM python:3.12-slim@sha256:aa943ce411423c7582288f18707ff66eddcbaeb510502d747a72aeb34f30d159 AS runtime

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONPATH="/app:/app/sdk/python" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SERVICE_PORT=8091
WORKDIR /app
COPY --from=builder /opt/venv /opt/venv
COPY --chown=1000:1000 . .
RUN mkdir -p /app/work/chat-demo/documents /app/work/chat-demo/journals \
    && chown -R 1000:1000 /app/work
USER 1000:1000
EXPOSE 8091 8092
HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
  CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/health' % os.environ.get('SERVICE_PORT', '8091'), timeout=2)"
CMD ["python", "-m", "uvicorn", "services.chat_demo.docs_app:app", "--host", "0.0.0.0", "--port", "8091"]
