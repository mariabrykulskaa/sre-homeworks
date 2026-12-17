#!/usr/bin/env bash
# Собирает архив для сдачи: ../taskflow-gateway.zip
# (отчёт, манифесты, скрипты, результаты запросов).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT="$ROOT/../taskflow-gateway.zip"
rm -f "$OUT"
# zipfile из Python сохраняет имя «Отчёт.md» в UTF-8 — распакуется верно и в Windows.
python3 -I - "$ROOT" "$OUT" <<'PY'
import os, sys, zipfile
root, out = sys.argv[1], sys.argv[2]
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(filenames):
            if name == ".DS_Store":
                continue
            full = os.path.join(dirpath, name)
            z.write(full, os.path.join("taskflow-gateway", os.path.relpath(full, root)))
    print(len(z.infolist()), "файлов")
PY
echo "Готово: $(cd "$(dirname "$OUT")" && pwd)/$(basename "$OUT")"
