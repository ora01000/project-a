#!/bin/sh
set -eu

HOST="${BACKEND_HOST:-0.0.0.0}"
PORT="$(python -c 'from backend.app.config import resolve_backend_listen_port; print(resolve_backend_listen_port())')"
ROLE="$(python -c 'from backend.app.config import load_backend_role; print(load_backend_role())')"

if [ "${ROLE}" = "worker" ]; then
  set -- uvicorn backend.app.worker:app --host "$HOST" --port "$PORT"
else
  set -- uvicorn backend.app.main:app --host "$HOST" --port "$PORT"
fi

# WhaTap APM: ConfigMap(whatap.conf)이 마운트된 경우에만 에이전트로 기동한다. 없으면 연동하지 않는다.
# ConfigMap 볼륨은 읽기 전용이고 에이전트는 $WHATAP_HOME/logs 에 써야 하므로 쓰기 가능한 경로로 복사한다.
WHATAP_CONF_SOURCE="${WHATAP_CONF_SOURCE:-/etc/whatap/whatap.conf}"

# conf 의 key=value 값(앞뒤 공백 제거). whatap 파서와 같이 '=' 형식만 인정한다.
whatap_conf_value() {
  sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*\\([^[:space:]]*\\)[[:space:]]*\$/\\1/p" "$WHATAP_CONF_SOURCE" | tail -n 1 | tr -d '\r'
}

if [ -s "$WHATAP_CONF_SOURCE" ]; then
  # whatap-python 2.3.0 은 license 를 못 읽으면 sitecustomize 에서
  # "AttributeError: 'NoneType' object has no attribute 'split'" 로 계측 없이 진행한다.
  # 필수 값이 없으면 원인을 남기고 연동을 건너뛴다.
  WHATAP_LICENSE_VALUE="$(whatap_conf_value license)"
  [ -n "$WHATAP_LICENSE_VALUE" ] || WHATAP_LICENSE_VALUE="$(whatap_conf_value accesskey)"
  WHATAP_HOST_VALUE="$(whatap_conf_value 'whatap\.server\.host')"
  if [ -z "$WHATAP_LICENSE_VALUE" ] || [ "$WHATAP_LICENSE_VALUE" = "CHANGE_ME" ] \
    || [ -z "$WHATAP_HOST_VALUE" ] || [ "$WHATAP_HOST_VALUE" = "CHANGE_ME" ]; then
    echo "[entrypoint] WARNING: $WHATAP_CONF_SOURCE 에 license / whatap.server.host 가 'key=value' 형식으로 없어 WhaTap 연동을 건너뜁니다." >&2
    WHATAP_CONF_SOURCE=""
  fi
  unset WHATAP_LICENSE_VALUE WHATAP_HOST_VALUE
fi

if [ -n "$WHATAP_CONF_SOURCE" ] && [ -s "$WHATAP_CONF_SOURCE" ]; then
  export WHATAP_HOME="${WHATAP_HOME:-/app/whatap}"
  mkdir -p "$WHATAP_HOME/logs"
  cp "$WHATAP_CONF_SOURCE" "$WHATAP_HOME/whatap.conf"
  # whatap-python 2.3.0 은 apm_enabled 가 conf/env 에 없으면 false 로 보고 에이전트를 띄우지 않는다.
  # conf 에 값이 있으면 conf 가 우선한다.
  export apm_enabled="${apm_enabled:-true}"
  echo "[entrypoint] WhaTap enabled (WHATAP_HOME=$WHATAP_HOME)"
  set -- whatap-start-agent "$@"
fi

exec "$@"
