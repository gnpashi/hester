# Hester on a server: one container runs your bot from /data (config, rules,
# keys and memory). See docker-compose.single.yml, install.sh and the README.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONIOENCODING=utf-8

RUN pip install --no-cache-dir "pyyaml>=6,<7" "anthropic>=2,<3" tzdata "cryptography>=44" \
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
CMD ["serve", "--home", "/data", "--host", "0.0.0.0", "--port", "8765"]
EXPOSE 8765
