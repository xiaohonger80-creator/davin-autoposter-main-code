FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1

RUN pip install --no-cache-dir \
    "fastapi>=0.115" "uvicorn>=0.30" "httpx>=0.27" \
    "pydantic>=2.9" "pydantic-settings>=2.5" \
    "cryptography>=43.0" "python-multipart>=0.0.12"

COPY cloud_app/auth_server ./cloud_app/auth_server
COPY cloud_app/__init__.py ./cloud_app/__init__.py

RUN mkdir -p /data
VOLUME ["/data"]
EXPOSE 8780

CMD ["python", "-m", "cloud_app.auth_server"]
