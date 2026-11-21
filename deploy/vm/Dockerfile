FROM python:3.12-slim@sha256:aa943ce411423c7582288f18707ff66eddcbaeb510502d747a72aeb34f30d159
WORKDIR /app
ENV PYTHONPATH=/app:/app/sdk/python PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements-role-b.txt .
RUN pip install --no-cache-dir -r requirements-role-b.txt
COPY --chown=1000:1000 . .
USER 1000:1000
