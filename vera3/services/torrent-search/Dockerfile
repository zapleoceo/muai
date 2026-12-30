FROM python:3.12-slim
WORKDIR /app
COPY shared/constraints/ /constraints/
RUN pip install --no-cache-dir -c /constraints/default.txt torrent-search-mcp==4.9.0 fastmcp httpx
COPY services/torrent-search/src/ ./
COPY services/torrent-search/smoke.py ./
RUN python -B smoke.py
USER 65534:65534
CMD ["python", "-B", "server.py"]
