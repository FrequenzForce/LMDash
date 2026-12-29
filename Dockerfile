FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN useradd --uid 10001 app && install -d -o app /data
WORKDIR /app
COPY server.py ingest.py backup.py ./
COPY static static
USER app
VOLUME /data
EXPOSE 8420
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD ["python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8420/icon.svg', timeout=4)"]
CMD ["python", "server.py", "--bind", "0.0.0.0", "--db", "/data/metrics.sqlite", "--backups", "/backups"]
