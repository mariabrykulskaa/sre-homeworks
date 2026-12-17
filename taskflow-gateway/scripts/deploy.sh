#!/usr/bin/env bash
# Разворачивает всё задание в minikube:
#   Envoy Gateway (если его ещё нет) → база → v1 и v2 → Gateway и HTTPRoute.
# Нужны образы taskflow:2.1.0 и taskflow:2.2.0 внутри minikube
# (собираются скриптом ../taskflow-deploy/scripts/build-images.sh).
set -euo pipefail
cd "$(dirname "$0")/.."

EG_VERSION=v1.9.4

# 1. Envoy Gateway — контроллер Gateway API. Ставится один раз на кластер.
if ! kubectl get gatewayclass eg >/dev/null 2>&1; then
  kubectl apply --server-side -f "https://github.com/envoyproxy/gateway/releases/download/${EG_VERSION}/install.yaml"
  kubectl -n envoy-gateway-system wait --for=condition=Available deployment/envoy-gateway --timeout=300s
  kubectl apply -f - <<'EOF'
apiVersion: gateway.networking.k8s.io/v1
kind: GatewayClass
metadata:
  name: eg
spec:
  controllerName: gateway.envoyproxy.io/gatewayclass-controller
EOF
fi

# 2. База и настройки.
kubectl apply -f k8s/00-namespace.yaml -f k8s/01-config.yaml -f k8s/10-postgres.yaml
kubectl -n taskflow-gateway rollout status statefulset/db --timeout=300s

# 3. Две версии приложения.
kubectl apply -f k8s/20-taskflow-v1.yaml -f k8s/21-taskflow-v2.yaml
kubectl -n taskflow-gateway rollout status deployment/taskflow-v1 --timeout=300s
kubectl -n taskflow-gateway rollout status deployment/taskflow-v2 --timeout=300s

# 4. Gateway и HTTPRoute.
kubectl apply -f k8s/30-gateway.yaml -f k8s/31-httproute.yaml
kubectl -n taskflow-gateway wait --for=condition=Programmed gateway/taskflow --timeout=300s

kubectl -n taskflow-gateway get deploy,svc,gateway,httproute
