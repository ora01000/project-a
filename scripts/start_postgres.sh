#!/usr/bin/env bash
set -euo pipefail

# 로컬 개발용 PostgreSQL. 데이터는 named volume 에 보존되므로 컨테이너를 지우지 않고 재기동한다.
CONTAINER_NAME="${POSTGRES_CONTAINER_NAME:-project-a-postgres}"
IMAGE="${POSTGRES_IMAGE:-postgres:16-alpine}"
HOST_PORT="${POSTGRES_HOST_PORT:-5432}"
VOLUME="${POSTGRES_VOLUME:-project-a-pgdata}"
DB_USER="${POSTGRES_USER:-axit}"
DB_NAME="${POSTGRES_DB:-axit}"
DB_PASSWORD="${POSTGRES_PASSWORD:-axit-local}"

if ! command -v docker >/dev/null 2>&1; then
  echo "docker 가 필요합니다." >&2
  exit 1
fi

if docker ps --format '{{.Names}}' | grep -qx "$CONTAINER_NAME"; then
  echo "PostgreSQL 이미 실행 중: $CONTAINER_NAME"
elif docker ps -a --format '{{.Names}}' | grep -qx "$CONTAINER_NAME"; then
  echo "기존 PostgreSQL 컨테이너 시작: $CONTAINER_NAME"
  docker start "$CONTAINER_NAME" >/dev/null
else
  docker run -d \
    --name "$CONTAINER_NAME" \
    -p "127.0.0.1:${HOST_PORT}:5432" \
    -e POSTGRES_USER="$DB_USER" \
    -e POSTGRES_PASSWORD="$DB_PASSWORD" \
    -e POSTGRES_DB="$DB_NAME" \
    -e TZ=Asia/Seoul \
    -v "${VOLUME}:/var/lib/postgresql/data" \
    "$IMAGE" >/dev/null
fi

for _ in $(seq 1 30); do
  if docker exec "$CONTAINER_NAME" pg_isready -U "$DB_USER" -d "$DB_NAME" >/dev/null 2>&1; then
    echo "PostgreSQL 기동 완료: localhost:${HOST_PORT}/${DB_NAME} (container=$CONTAINER_NAME)"
    exit 0
  fi
  sleep 1
done

echo "PostgreSQL 기동 대기 시간 초과: $CONTAINER_NAME" >&2
exit 1
