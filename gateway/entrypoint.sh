#!/bin/sh
set -eu

GATEWAY_MODE="${GATEWAY_MODE:-dbless}"
RUNTIME_DIR="${KONG_RUNTIME_DIR:-/tmp}"
TEMPLATE_PATH="${KONG_TEMPLATE_PATH:-/etc/kong/kong.yml.template}"

write_pem() {
  b64_val="$1"
  raw_val="$2"
  dest_path="$3"
  file_mode="$4"

  if [ -n "$b64_val" ]; then
    printf '%s' "$b64_val" | base64 -d > "$dest_path"
  else
    printf '%b\n' "$raw_val" > "$dest_path"
  fi
  chmod "$file_mode" "$dest_path"
}

export KONG_DATABASE=off
export KONG_ADMIN_LISTEN=off
export KONG_PROXY_LISTEN="0.0.0.0:${PORT:-8000}"
export KONG_PROXY_ACCESS_LOG=/dev/stdout
export KONG_PROXY_ERROR_LOG=/dev/stderr
# Restrict trusted proxy ranges to private/Railway networks (never 0.0.0.0/0, #256)
# so spoofed X-Forwarded-For headers from untrusted clients cannot evade rate limits.
export KONG_TRUSTED_IPS="${KONG_TRUSTED_IPS:-10.0.0.0/8,100.64.0.0/10,172.16.0.0/12,192.168.0.0/16,fd00::/8}"
export KONG_REAL_IP_HEADER="${KONG_REAL_IP_HEADER:-X-Forwarded-For}"
export KONG_REAL_IP_RECURSIVE="${KONG_REAL_IP_RECURSIVE:-on}"

case "$GATEWAY_MODE" in
  dbless)
    if [ -z "${BACKEND_UPSTREAM_URL:-}" ]; then
      echo "ERROR: BACKEND_UPSTREAM_URL must be set in dbless mode (e.g. http://backend.railway.internal:8000)" >&2
      exit 1
    fi

    escaped_url=$(printf '%s' "$BACKEND_UPSTREAM_URL" | sed 's/[&|\\]/\\&/g')
    sed "s|\${BACKEND_UPSTREAM_URL}|${escaped_url}|g" "$TEMPLATE_PATH" > "${RUNTIME_DIR}/kong.yml"

    # When GATEWAY_SHARED_SECRET is set, strip any client-supplied X-Gateway-Secret
    # and inject the shared secret on every upstream request to FastAPI (#256).
    if [ -n "${GATEWAY_SHARED_SECRET:-}" ]; then
      yaml_secret=$(printf '%s' "$GATEWAY_SHARED_SECRET" | sed "s/'/''/g")
      cat <<EOF >> "${RUNTIME_DIR}/kong.yml"

  - name: request-transformer
    tags: [g3-chatbot]
    config:
      remove:
        headers:
          - X-Gateway-Secret
      add:
        headers:
          - 'X-Gateway-Secret:${yaml_secret}'
EOF
    fi

    # key-auth is managed only in Konnect (outside decK, backend#364). In DB-less
    # rollback it is rendered here, scoped to the /api/v1 routes, only when
    # GATEWAY_API_KEY is set. The key is never echoed.
    if [ -n "${GATEWAY_API_KEY:-}" ]; then
      nl='
'
      case "$GATEWAY_API_KEY" in
        *"$nl"*|*"$(printf '\r')"*)
          echo "ERROR: GATEWAY_API_KEY must not contain line breaks" >&2
          exit 1
          ;;
      esac
      yaml_api_key=$(printf '%s' "$GATEWAY_API_KEY" | sed "s/'/''/g")
      for route_name in \
        chatbot-chat-sse chatbot-uploads chatbot-chat-reaction \
        chatbot-auth-login chatbot-auth-register chatbot-chat-suggestions \
        chatbot-api-v1; do
        cat <<EOF >> "${RUNTIME_DIR}/kong.yml"

  - name: key-auth
    route: ${route_name}
    tags: [g3-chatbot]
    config:
      key_names:
        - apikey
      hide_credentials: true
EOF
      done
      cat <<EOF >> "${RUNTIME_DIR}/kong.yml"

consumers:
  - username: g3-chatbot-frontend
    tags: [g3-chatbot]
    keyauth_credentials:
      - key: '${yaml_api_key}'
        tags: [g3-chatbot]
EOF
    else
      echo "WARNING: GATEWAY_API_KEY is not set; DB-less mode runs WITHOUT key-auth on /api/v1 (backend#364)." >&2
    fi

    export KONG_DECLARATIVE_CONFIG="${RUNTIME_DIR}/kong.yml"
    ;;

  konnect)
    if [ -z "${KONG_CLUSTER_CONTROL_PLANE:-}" ]; then
      echo "ERROR: KONG_CLUSTER_CONTROL_PLANE must be set in konnect mode (e.g. <id>.us.cp0.konghq.com:443)" >&2
      exit 1
    fi
    if [ -z "${KONG_CLUSTER_TELEMETRY_ENDPOINT:-}" ]; then
      echo "ERROR: KONG_CLUSTER_TELEMETRY_ENDPOINT must be set in konnect mode (e.g. <id>.us.tp0.konghq.com:443)" >&2
      exit 1
    fi
    if [ -z "${KONG_CLUSTER_CERT:-}" ] && [ -z "${KONG_CLUSTER_CERT_B64:-}" ]; then
      echo "ERROR: KONG_CLUSTER_CERT or KONG_CLUSTER_CERT_B64 must be set in konnect mode" >&2
      exit 1
    fi
    if [ -z "${KONG_CLUSTER_CERT_KEY:-}" ] && [ -z "${KONG_CLUSTER_CERT_KEY_B64:-}" ]; then
      echo "ERROR: KONG_CLUSTER_CERT_KEY or KONG_CLUSTER_CERT_KEY_B64 must be set in konnect mode" >&2
      exit 1
    fi

    cert_path="${RUNTIME_DIR}/cluster.crt"
    key_path="${RUNTIME_DIR}/cluster.key"
    write_pem "${KONG_CLUSTER_CERT_B64:-}" "${KONG_CLUSTER_CERT:-}" "$cert_path" 644
    write_pem "${KONG_CLUSTER_CERT_KEY_B64:-}" "${KONG_CLUSTER_CERT_KEY:-}" "$key_path" 600

    cp_host="${KONG_CLUSTER_CONTROL_PLANE%%:*}"
    tp_host="${KONG_CLUSTER_TELEMETRY_ENDPOINT%%:*}"

    unset KONG_DECLARATIVE_CONFIG
    export KONG_ROLE=data_plane
    export KONG_KONNECT_MODE=on
    export KONG_VITALS=off
    export KONG_CLUSTER_MTLS=pki
    export KONG_CLUSTER_CONTROL_PLANE
    export KONG_CLUSTER_SERVER_NAME="${KONG_CLUSTER_SERVER_NAME:-$cp_host}"
    export KONG_CLUSTER_TELEMETRY_ENDPOINT
    export KONG_CLUSTER_TELEMETRY_SERVER_NAME="${KONG_CLUSTER_TELEMETRY_SERVER_NAME:-$tp_host}"
    export KONG_CLUSTER_CERT="$cert_path"
    export KONG_CLUSTER_CERT_KEY="$key_path"
    export KONG_LUA_SSL_TRUSTED_CERTIFICATE="${KONG_LUA_SSL_TRUSTED_CERTIFICATE:-system}"
    ;;

  *)
    echo "ERROR: GATEWAY_MODE must be 'dbless' or 'konnect', got '${GATEWAY_MODE}'" >&2
    exit 1
    ;;
esac

if [ -n "${KONG_DOCKER_ENTRYPOINT:-}" ]; then
  exec "$KONG_DOCKER_ENTRYPOINT" kong docker-start
elif [ -x /docker-entrypoint.sh ]; then
  exec /docker-entrypoint.sh kong docker-start
elif [ -x /entrypoint.sh ]; then
  exec /entrypoint.sh kong docker-start
else
  exec kong docker-start
fi
