FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py batch_runner.py config.py prompt.txt ./
COPY services ./services

# Cloud Run Service default. The Cloud Run Job overrides this with: python batch_runner.py
# TODO: Deploy the Cloud Run Job with --task-timeout=10800 (3 hours) instead of 3600.
# Batches can exceed 60 minutes, and billing is per actual runtime, so a higher cap costs nothing extra.
CMD ["sh", "-c", "exec uvicorn main:app --host 0.0.0.0 --port ${PORT:-8080}"]
