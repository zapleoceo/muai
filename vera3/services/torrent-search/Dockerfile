FROM python:3.14-slim
WORKDIR /app
RUN pip install --no-cache-dir torrent-search-mcp==4.9.0
COPY services/torrent-search/src/ ./
COPY services/torrent-search/smoke.py ./
RUN python -B smoke.py
USER 65534:65534
CMD ["python", "-B", "server.py"]
