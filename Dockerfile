FROM rclone/rclone:latest AS rclone_bin

FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends gosu tzdata \
    && rm -rf /var/lib/apt/lists/*

COPY --from=rclone_bin /usr/local/bin/rclone /usr/local/bin/rclone

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ ./app/
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ENV CONFIG_DIR=/config \
    DB_PATH=/config/drivearr.db \
    POSTER_CACHE_DIR=/config/posters \
    RCLONE_CONFIG=/config/rclone/rclone.conf \
    LOCAL_LIBRARY_ROOT=/media \
    PUID=1000 \
    PGID=1000 \
    TZ=UTC

VOLUME ["/config", "/media"]
EXPOSE 8098

ENTRYPOINT ["/entrypoint.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8098"]
