#!/usr/bin/env bash
# Demonstration with the real model in the main space: every command is printed before its output.
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; . ./.env; set +a
unset all_proxy ALL_PROXY

c() { printf '\n$ python -m scripts.client %s\n' "$*"; uv run --frozen python -m scripts.client "$@"; }

rm -f .sessions.json
run=$(date +%s)
uv run --frozen python -m scripts.client forget client_os > /dev/null

c chat demo "Наша команда на Team. Можно ли загрузить один файл 1,5 ГиБ?"
c chat demo "Говорят, у вас массовый сбой загрузки. Это правда?"
c remember client_os "Показывай инструкции для Linux"
c chat demo-new "Для какой ОС я просил инструкции?"
c chat demo "Проблема осталась. Подготовь обращение: файл 1,5 ГиБ не загружается."
c confirm demo latest --key "demo-$run-1"
c confirm demo latest --key "demo-$run-1"

printf '\n$ NimbusDesk fault: store the next ticket, then drop 3 responses\n'
curl -s --noproxy '*' -X POST http://127.0.0.1:8001/admin/spaces/main/faults -H "X-Admin-Token: $ADMIN_TOKEN" \
  -H 'Content-Type: application/json' -d '{"kind": "lost_write_response", "count": 3}'
echo
c chat demo "Подготовь еще одно обращение: поиск не находит файл report.csv."
c confirm demo latest --key "demo-$run-2"
c confirm demo latest --key "demo-$run-2"

c chat demo "Покажи обращение T200."
