#!/bin/sh
set -eu

PUID="${PUID:-1000}"
PGID="${PGID:-1000}"
CONFIG_DIR="${CONFIG_DIR:-/config}"
LOCAL_LIBRARY_ROOT="${LOCAL_LIBRARY_ROOT:-/media}"

case "$PUID" in
  ''|*[!0-9]*) PUID=1000 ;;
esac
case "$PGID" in
  ''|*[!0-9]*) PGID=1000 ;;
esac

if ! getent group "$PGID" >/dev/null 2>&1; then
  groupadd -g "$PGID" drivearr
fi

GROUP_NAME="$(getent group "$PGID" | cut -d: -f1)"

if ! getent passwd "$PUID" >/dev/null 2>&1; then
  useradd -m -d "$CONFIG_DIR" -u "$PUID" -g "$GROUP_NAME" -s /bin/sh drivearr
fi

for dir_path in "$CONFIG_DIR" "$CONFIG_DIR/posters" "$CONFIG_DIR/rclone"; do
  if [ ! -d "$dir_path" ]; then
    if ! mkdir -p "$dir_path" 2>/dev/null; then
      echo "entrypoint: warning: unable to create $dir_path (read-only mount?)" >&2
    fi
  fi
done

if ! chown -R "$PUID:$PGID" "$CONFIG_DIR" >/dev/null 2>&1; then
  echo "entrypoint: warning: some paths under $CONFIG_DIR are read-only; skipping chown on read-only mounts" >&2
  find "$CONFIG_DIR" -exec chown "$PUID:$PGID" {} + >/dev/null 2>&1 || true
fi

if ! chown -R "$PUID:$PGID" /app >/dev/null 2>&1; then
  echo "entrypoint: warning: unable to chown some paths under /app" >&2
fi

if [ ! -d "$LOCAL_LIBRARY_ROOT" ]; then
  if mkdir -p "$LOCAL_LIBRARY_ROOT" 2>/dev/null; then
    chown "$PUID:$PGID" "$LOCAL_LIBRARY_ROOT" >/dev/null 2>&1 || true
  else
    echo "entrypoint: warning: unable to create $LOCAL_LIBRARY_ROOT" >&2
  fi
fi

export HOME="$CONFIG_DIR"
exec gosu "$PUID:$PGID" "$@"
