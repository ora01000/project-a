# OKD / Kubernetes manifests for multi-pod AX Platform.
#
# Prerequisites:
#   - PostgreSQL reachable via DATABASE_URL
#   - Redis reachable via REDIS_URL
#   - Optional Secret ax-k8s-kubeconfig with key `kubeconfig` mounted at /etc/k8s/kubeconfig
#   - Optional ConfigMap ax-whatap-config with key `whatap.conf` mounted at /etc/whatap (WhaTap APM)
#
# Apply order:
#   1. kubectl apply -f secrets.example.yaml  # after editing → secrets.yaml
#      (optional) kubectl apply -f whatap-configmap.yaml  # from whatap-configmap.example.yaml
#   2. kubectl apply -f backend-api-deployment.yaml
#   3. kubectl apply -f backend-worker-deployment.yaml
#   4. kubectl apply -f frontend-deployment.yaml
#   5. Route/Ingress to ax-frontend (and webhook paths to ax-backend-api as needed)
#
# Roles:
#   BACKEND_ROLE=api    → FastAPI only (no scrape/job/mynote/mail-receive loops)
#   BACKEND_ROLE=worker → background loops only (replicas must stay 1)
#   BACKEND_ROLE=all    → single-process (local / legacy)
#
# Received mail attachments (api+worker share the same path via PVC):
#   RECEIVED_MAIL_ATTACHMENT_HOME=/var/lib/ax-platform/received-mail
#
# See docs/ARCHITECTURE_MULTIPOD.md
#
# WhaTap APM (whatap-python, api/worker 공통):
#   ConfigMap ax-whatap-config 가 있으면 entrypoint 가 whatap.conf 를 /app/whatap 으로 복사하고
#   `whatap-start-agent uvicorn ...` 으로 기동한다. ConfigMap 이 없으면 WhaTap 없이 기동한다.
#   whatap.conf 변경은 rollout restart 후 반영된다.
#   conf 에 license / whatap.server.host 가 key=value 로 없으면 경고 후 WhaTap 없이 기동한다.
