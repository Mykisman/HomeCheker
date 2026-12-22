#!/bin/bash
# Встановлює або оновлює HomeChecker на домашньому ноутбуці (поруч із панеллю TSUN Manager).
# Запускати через sudo. Повторний запуск безпечний: історію й секрети не перезаписує.
#   sudo bash setup.sh            — встановити/оновити
#   sudo bash setup.sh --secrets  — ввести секрети заново
set -euo pipefail
src="$(cd "$(dirname "$0")/.." && pwd)"
base=/opt/homechecker
env_file="$base/secrets/env"
[ "$EUID" -eq 0 ] || { echo "Потрібен sudo"; exit 1; }

echo "== Панель TSUN"
if ! curl -fsS --max-time 5 http://127.0.0.1:8090/api/state >/dev/null; then
  echo "Панель TSUN не відповідає на /api/state. Спершу оновіть панель (deploy.cmd у TSUN_Manager)."
  exit 1
fi
echo "відповідає"

echo "== Python і бібліотеки (перший раз — кілька хвилин)"
id homechecker >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin homechecker
mkdir -p "$base"
if [ ! -x "$base/venv/bin/python" ]; then
  apt-get install -y --no-install-recommends python3-venv >/dev/null
  python3 -m venv "$base/venv"
fi
"$base/venv/bin/pip" install -q --upgrade pip
"$base/venv/bin/pip" install -q -r "$src/HomeChecker/requirements.txt"
"$base/venv/bin/python" -c "import matplotlib; print('matplotlib', matplotlib.__version__)"

echo "== Тести"
# -B: без __pycache__ від root, інакше наступне оновлення не змогло б прибрати цю папку
(cd "$src/HomeChecker" && "$base/venv/bin/python" -B -m unittest discover -s tests -q) || { echo "Тести не пройшли, нічого не встановлено"; exit 1; }

echo "== Файли"
systemctl stop homechecker 2>/dev/null || true
rm -rf "$base/app"
mkdir -p "$base/app" "$base/data"
cp -r "$src/HomeChecker/homechecker" "$base/app/"
# Історію з GitHub переносимо лише під час першого встановлення.
for f in events.csv state.json; do
  if [ ! -e "$base/data/$f" ] && [ -e "$src/HomeChecker/data/$f" ]; then
    tr -d '\r' < "$src/HomeChecker/data/$f" > "$base/data/$f"
    echo "перенесено $f"
  fi
done
chown -R root:root "$base/app" "$base/venv"
chown -R homechecker:homechecker "$base/data"

echo "== Секрети"
if [ ! -s "$env_file" ] || [ "${1:-}" = "--secrets" ]; then
  echo "Введіть значення (символи не показуються). Їх ніде не видно, крім цього ноутбука."
  read -rsp "Токен бота від @BotFather: " token; echo
  read -rp  "Ваш chat_id (число): " chat_id
  read -rp  "Адреса Cloudflare Worker (https://....workers.dev): " worker_url
  read -rsp "INGEST_SECRET (той самий, що в налаштуваннях Worker): " ingest; echo
  me=$(curl -fsS --max-time 15 "https://api.telegram.org/bot${token}/getMe" || true)
  echo "$me" | grep -q '"ok":true' || { echo "Telegram не прийняв токен. Перевірте його й запустіть знову з --secrets."; exit 1; }
  echo "Бот: $(echo "$me" | sed -n 's/.*"username":"\([^"]*\)".*/@\1/p')"
  # /api/setup перевіряє ключ і заново прив'язує бота до Worker (безпечно повторювати;
  # потрібно, якщо INGEST_SECRET новий — від нього залежить підпис webhook).
  reply=$(curl -s --max-time 30 -X POST -H "Authorization: Bearer ${ingest}" "${worker_url%/}/api/setup" || true)
  echo "$reply" | grep -q '"ok":true' || { echo "Worker не прийняв INGEST_SECRET або адресу. Перевірте їх і запустіть знову з --secrets."; exit 1; }
  echo "Worker прийняв ключ, бот прив'язаний до Worker"
  install -d -m 700 -o homechecker -g homechecker "$base/secrets"
  umask 077
  printf 'TELEGRAM_BOT_TOKEN=%s\nTELEGRAM_CHAT_ID=%s\nWORKER_URL=%s\nINGEST_SECRET=%s\n' \
    "$token" "$chat_id" "${worker_url%/}" "$ingest" > "$env_file"
  chown homechecker:homechecker "$env_file"
  chmod 600 "$env_file"
  unset token ingest
else
  echo "уже збережені (щоб змінити: sudo bash setup.sh --secrets)"
  # оновити меню команд бота (після нової версії Worker)
  worker_url=$(sed -n "s/^WORKER_URL=//p" "$env_file"); ingest=$(sed -n "s/^INGEST_SECRET=//p" "$env_file")
  curl -s --max-time 30 -X POST -H "Authorization: Bearer ${ingest}" "${worker_url}/api/setup" | grep -q '"ok":true' \
    && echo "меню бота оновлено" || echo "меню бота не оновилось (Worker недоступний?) — не критично"
  unset ingest
fi

echo "== Служба"
install -m 644 "$src/deploy/homechecker.service" /etc/systemd/system/homechecker.service
systemctl daemon-reload
systemctl enable --now homechecker
sleep 40
journalctl -u homechecker --since "-60s" --no-pager -o cat | tail -15
systemctl is-active --quiet homechecker && echo "ГОТОВО: бот працює" || { echo "Служба не запустилась"; exit 1; }
