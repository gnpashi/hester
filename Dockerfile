# Hester on a server: the admin page runs every agent's bot from /data
# (admin password hash + one folder per agent). See docker-compose.yml and README.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONIOENCODING=utf-8

RUN pip install --no-cache-dir "pyyaml>=6,<7" \
 && useradd --create-home --uid 10001 hester \
 && mkdir /data && chown hester /data

WORKDIR /app
# The code and the default rules/categories `init` copies from. No secrets,
# no personal config: those live only in each person's /data.
COPY agent/ /app/agent/
COPY rules/ /app/rules/
COPY categories.yaml /app/categories.yaml

USER hester
VOLUME /data
ENTRYPOINT ["python", "-m", "agent"]
CMD ["admin", "serve", "--home", "/data", "--host", "0.0.0.0", "--port", "8080"]
EXPOSE 8080
