FROM python:3.12-slim
WORKDIR /app
COPY shared/constraints/ /constraints/
COPY shared/ /tmp/shared/
RUN pip install --no-cache-dir -c /constraints/default.txt /tmp/shared && rm -rf /tmp/shared
COPY services/dashboard/ /tmp/dashboard/
RUN pip install --no-cache-dir -c /constraints/default.txt /tmp/dashboard && rm -rf /tmp/dashboard
COPY services/dispatcher/pyproject.toml ./
COPY services/dispatcher/src/ ./src/
COPY services/dispatcher/bootstrap.py ./bootstrap.py
RUN pip install --no-cache-dir -c /constraints/default.txt -e .
# Непривилегированный пользователь — см. комментарий в services/gateway/Dockerfile.
RUN useradd --system --no-create-home --uid 10001 vera && chown -R vera /app
USER vera

HEALTHCHECK --interval=60s --timeout=5s --start-period=30s --retries=3 \
    CMD find /tmp/dispatcher-alive -mmin -3 | grep -q .
CMD ["python", "/app/bootstrap.py"]
