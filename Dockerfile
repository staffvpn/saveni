FROM node:22-bookworm-slim AS node
FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
COPY --from=node /usr/local/bin/node /usr/local/bin/node
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py media.py music_catalog.py webapp.py ./
COPY webapp ./webapp
RUN useradd --system --create-home saveni && mkdir /data && chown saveni /data
USER saveni
ENV DATA_DIR=/data
CMD ["python", "bot.py"]
