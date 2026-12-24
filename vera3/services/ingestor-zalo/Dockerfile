FROM node:24-bookworm-slim
WORKDIR /app
COPY services/ingestor-zalo/package*.json ./
RUN npm ci --omit=dev --ignore-scripts --no-audit --no-fund && npm cache clean --force
COPY services/ingestor-zalo/*.mjs ./
COPY services/ingestor-zalo/tests/ tests/
RUN mkdir -p /run/zalo /run/zalo-send /data /key && chown 10001:10001 /run/zalo /run/zalo-send /data /key && chmod 700 /run/zalo /run/zalo-send /data /key
USER 10001:10001
RUN node --test tests/*.test.mjs
HEALTHCHECK --interval=25s --timeout=5s CMD ["node","-e","require('node:http').request({socketPath:'/run/zalo/control.sock',path:'/status',method:'POST'},r=>process.exit(r.statusCode===200?0:1)).end('{}')"]
CMD ["node","index.mjs"]
