#!/usr/bin/env bash
# Отправляет N запросов (по умолчанию 200) через Gateway и считает,
# сколько ответила каждая версия. Версию берёт из заголовка ответа X-App-Version:
#   2.1.0 — это v1, 2.2.0 — это v2.
# Каждый ответ пишется в results/requests.log, итог — в results/summary.txt.
#
# Использование: scripts/send-requests.sh [N]
set -euo pipefail
cd "$(dirname "$0")/.."

N="${1:-200}"
PORT=8080
mkdir -p results

# Туннель до прокси Envoy, который Envoy Gateway создал для Gateway taskflow.
svc="$(kubectl -n envoy-gateway-system get svc \
  -l gateway.envoyproxy.io/owning-gateway-namespace=taskflow-gateway,gateway.envoyproxy.io/owning-gateway-name=taskflow \
  -o jsonpath='{.items[0].metadata.name}')"
kubectl -n envoy-gateway-system port-forward "svc/$svc" "$PORT:80" >/dev/null 2>&1 &
pf=$!
trap 'kill $pf 2>/dev/null' EXIT
for _ in $(seq 1 30); do
  curl -s -o /dev/null "http://127.0.0.1:$PORT/" && break
  sleep 0.5
done

# Запросы: номер, код ответа, версия, под.
: > results/requests.log
for i in $(seq 1 "$N"); do
  line="$(curl -s -o /dev/null -w '%{http_code} %header{x-app-version} %header{x-served-by}' \
    "http://127.0.0.1:$PORT/api/version")"
  echo "$i $line" >> results/requests.log
done

# Подсчёт.
v1=$(awk '$3=="2.1.0"' results/requests.log | wc -l | tr -d ' ')
v2=$(awk '$3=="2.2.0"' results/requests.log | wc -l | tr -d ' ')
errors=$(awk '$2!="200"' results/requests.log | wc -l | tr -d ' ')
{
  echo "Дата: $(date '+%Y-%m-%d %H:%M:%S')"
  echo "Отправлено запросов: $N"
  echo "Ошибок (код не 200): $errors"
  echo
  printf '%-6s %-8s %-8s %-10s %s\n' "Версия" "Образ" "Ответов" "Факт" "Ожидалось (вес)"
  printf '%-6s %-8s %-8s %-10s %s\n' "v1" "2.1.0" "$v1" "$(awk -v a="$v1" -v n="$N" 'BEGIN{printf "%.1f %%", a/n*100}')" "90 %"
  printf '%-6s %-8s %-8s %-10s %s\n' "v2" "2.2.0" "$v2" "$(awk -v a="$v2" -v n="$N" 'BEGIN{printf "%.1f %%", a/n*100}')" "10 %"
} | tee results/summary.txt
