FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HTTP_PORT=8000 \
    TCP_PORT=9000 \
    UDP_PORT=0 \
    WEB_DIR=/app/web

WORKDIR /app

COPY nettool_ingest ./nettool_ingest
COPY server ./server
COPY web ./web

EXPOSE 8000 9000

CMD ["python", "-m", "server"]
