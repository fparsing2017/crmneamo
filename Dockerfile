FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

EXPOSE 8090
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import ssl,urllib.request; urllib.request.urlopen('https://127.0.0.1:8090/health', context=ssl._create_unverified_context())"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8090", "--ssl-keyfile", "/certs/key.pem", "--ssl-certfile", "/certs/cert.pem", "--no-server-header"]
