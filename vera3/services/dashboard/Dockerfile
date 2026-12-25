FROM python:3.12-slim
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates && rm -rf /var/lib/apt/lists/*
COPY shared/constraints/ /constraints/
COPY shared/ /tmp/shared/
RUN pip install --no-cache-dir -c /constraints/instagrapi.txt /tmp/shared && rm -rf /tmp/shared
# Запасной разбор входящих в пульте идёт тем же кодом, что и служба диспетчера.
COPY services/dispatcher/ /tmp/dispatcher/
RUN pip install --no-cache-dir -c /constraints/instagrapi.txt /tmp/dispatcher && rm -rf /tmp/dispatcher
COPY services/dashboard/pyproject.toml ./
# Правила триажа из кода пульт показывает только для чтения (prompt_code_rules.py).
COPY services/brain-triage/src/brain_triage/ ./src/brain_triage/
COPY services/dashboard/src/ ./src/
RUN pip install --no-cache-dir -c /constraints/instagrapi.txt -e .
EXPOSE 8000
# Непривилегированный пользователь. Раньше все контейнеры шли под root — на
# хосте с общим демоном и смонтированным docker.sock (контейнер prune) это
# лишняя ступень для эскалации. Ставится ПОСЛЕ pip install: установка пишет в
# системный site-packages.
RUN useradd --system --no-create-home --uid 10001 vera && chown -R vera /app
USER vera

HEALTHCHECK --interval=30s --timeout=5s CMD curl -fsS http://localhost:8000/healthz || exit 1
# /console/api/stream открыт, пока открыта вкладка пульта: без срока uvicorn ждёт её до SIGKILL,
# и lifespan не доходит до остановки. Срок должен быть меньше stop_grace_period в docker-compose.yml.
CMD ["uvicorn", "dashboard.app:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "8"]
