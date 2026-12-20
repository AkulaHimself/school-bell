#!/bin/bash
# Установка сервера «Школьный звонок» на Debian 12 / Ubuntu 22.04+ / Raspberry Pi OS.
#
#   sudo bash deploy/install.sh            # обычная установка в /opt/school-bell
#   sudo BELL_FQDN=bell.school.local bash deploy/install.sh
#
# Что делает:
#   • системный пользователь school-bell и каталог данных /var/lib/school-bell
#   • Python-окружение с зависимостями и ffmpeg (перекодировка звука)
#   • брокер Mosquitto с локальной учётной записью и правами только на топики schoolbell/#
#   • systemd-службы school-bell (панель)
#   • конфиг nginx: панель на 80-м порту, self-signed HTTPS (Let's Encrypt — отдельно)
# Скрипт можно запускать повторно: он не портит данные и существующие пароли.
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/school-bell}"
DATA_DIR="${DATA_DIR:-/var/lib/school-bell}"
CONF_DIR="${CONF_DIR:-/etc/school-bell}"
SERVICE_USER="${SERVICE_USER:-school-bell}"
BELL_PORT="${BELL_PORT:-8000}"
FQDN="${BELL_FQDN:-$(hostname -f 2>/dev/null || hostname)}"
SOURCE_DIR="$(cd "$(dirname "$0")/.." && pwd)"

[ "$(id -u)" = 0 ] || { echo "Запустите с правами root: sudo bash $0" >&2; exit 1; }
echo "==> Установка «Школьный звонок» из $SOURCE_DIR в $APP_DIR (данные: $DATA_DIR)"

# --- системные пакеты -----------------------------------------------------------------
export DEBIAN_FRONTEND=noninteractive
if [ -x /usr/bin/apt-get ]; then
    apt-get update -qq
    apt-get install -y -qq python3 python3-venv python3-pip ffmpeg mosquitto mosquitto-clients \
                        nginx ssl-cert sqlite3 >/dev/null
else
    echo "!! Пакетный менеджер apt не найден. Установите вручную: python3 (>=3.11), venv, ffmpeg, mosquitto, nginx" >&2
    exit 1
fi
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3)}"
"$PYTHON_BIN" -c 'import sys; assert sys.version_info >= (3, 10)' 2>/dev/null \
    || { echo "!! Нужен Python 3.11 или новее (свежие fastapi/uvicorn/SQLAlchemy не ставятся на 3.10)" >&2; exit 1; }

# --- файлы и права ----------------------------------------------------------------------
install -d -m 0755 "$APP_DIR" "$CONF_DIR"
install -d -m 0750 -o "$SERVICE_USER" -g "$SERVICE_USER" "$DATA_DIR" 2>/dev/null \
    || { id -u "$SERVICE_USER" >/dev/null 2>&1 || useradd --system --home-dir "$DATA_DIR" --shell /usr/sbin/nologin "$SERVICE_USER"
         install -d -m 0750 -o "$SERVICE_USER" -g "$SERVICE_USER" "$DATA_DIR"; }
getent passwd "$SERVICE_USER" >/dev/null || useradd --system --home-dir "$DATA_DIR" --shell /usr/sbin/nologin "$SERVICE_USER"
chown -R root:root "$APP_DIR"

# код сервера: панель и её данные нужны на месте; тесты/прошивка/документация — нет.
# rsync быстрее, но подойдёт и tar (rsync в Debian/Ubuntu есть почти всегда)
install -d "$APP_DIR/bell"
if command -v rsync >/dev/null; then
    rsync -a --delete --exclude .venv --exclude tests --exclude firmware --exclude web \
            --exclude docs --exclude tools --exclude deploy "$SOURCE_DIR"/ "$APP_DIR"/
else
    (cd "$SOURCE_DIR" && tar --exclude=.venv --exclude=tests --exclude=firmware --exclude=web \
        --exclude=docs --exclude=tools --exclude=deploy -cf - .) | tar -xf - -C "$APP_DIR"
fi

# --- python-окружение --------------------------------------------------------------------
if [ ! -x "$APP_DIR/.venv/bin/pip" ]; then
    "$PYTHON_BIN" -m venv "$APP_DIR/.venv"
fi
"$APP_DIR/.venv/bin/pip" install --upgrade pip -q
"$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/requirements.txt" -q
"$APP_DIR/.venv/bin/pip" check || true

# --- конфиг окружения --------------------------------------------------------------------
if [ ! -f "$CONF_DIR/school-bell.env" ]; then
    sed -e "s|^BELL_DATA_DIR=.*|BELL_DATA_DIR=$DATA_DIR|" \
        -e "s|^BELL_HOST=.*|BELL_HOST=127.0.0.1|" \
        -e "s|^BELL_PORT=.*|BELL_PORT=$BELL_PORT|" \
        "$SOURCE_DIR/.env.example" > "$CONF_DIR/school-bell.env"
    chmod 0640 "$CONF_DIR/school-bell.env"; chown root:"$SERVICE_USER" "$CONF_DIR/school-bell.env"
    echo "==> Конфиг создан: $CONF_DIR/school-bell.env (правьте при необходимости)"
fi

# --- mosquitto: локальная учётная запись и ACL -------------------------------------------
if [ ! -f /etc/mosquitto/passwd_schoolbell ]; then
    MQTT_PASS="$(head -c 18 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 16)"
    mosquitto_passwd -b -c /etc/mosquitto/passwd_schoolbell schoolbell "$MQTT_PASS" >/dev/null
    chown mosquitto:mosquitto /etc/mosquitto/passwd_schoolbell; chmod 0600 /etc/mosquitto/passwd_schoolbell
    sed -i "s|^BELL_MQTT_PASS=.*|BELL_MQTT_PASS=$MQTT_PASS|" "$CONF_DIR/school-bell.env"
    echo "==> Учётная запись брокера: логин schoolbell, пароль записан в $CONF_DIR/school-bell.env"
    echo "    Тот же логин/пароль укажите в контроллерах (см. docs/PROTOCOL.md)."
fi
install -m 0644 "$SOURCE_DIR/deploy/mosquitto.conf" /etc/mosquitto/conf.d/99-school-bell.conf
install -m 0644 "$SOURCE_DIR/deploy/mosquitto-acl" /etc/mosquitto/conf.d/acls_schoolbell
systemctl restart mosquitto

# --- systemd ------------------------------------------------------------------------------
install -m 0644 "$SOURCE_DIR/deploy/school-bell.service" /etc/systemd/system/school-bell.service
systemctl daemon-reload
systemctl enable --now school-bell
sleep 2
systemctl --no-pager --lines 5 status school-bell || true

# --- nginx ---------------------------------------------------------------------------------
install -m 0644 "$SOURCE_DIR/deploy/nginx.conf" /etc/nginx/sites-available/school-bell
ln -sf /etc/nginx/sites-available/school-bell /etc/nginx/sites-enabled/school-bell
# self-signed сертификат для HTTPS, если нет готового (Let's Encrypt: certbot --nginx -d "$FQDN")
CERT_DIR=/etc/nginx/ssl-school-bell
if [ ! -f "$CERT_DIR/fullchain.pem" ]; then
    install -d -m 0755 "$CERT_DIR"
    openssl req -x509 -nodes -newkey rsa:2048 -days 825 \
        -keyout "$CERT_DIR/privkey.pem" -out "$CERT_DIR/fullchain.pem" \
        -subj "/CN=$FQDN" >/dev/null 2>&1
    echo "==> Создан self-signed сертификат для $FQDN (825 дней)."
    echo "    Браузеры предупредят об этом; для настоящего сертификата: sudo certbot --nginx -d $FQDN"
fi
nginx -t && systemctl reload nginx

# --- проверка --------------------------------------------------------------------------------
sleep 2
if curl -fsS "http://127.0.0.1:$BELL_PORT/api/meta" >/dev/null; then
    echo "==> Панель отвечает: https://$FQDN/  (сначала войдите и пройдите мастер настройки)"
else
    echo "!! Панель не ответила; журнал: journalctl -u school-bell -n 30" >&2
    exit 1
fi
cat <<EOF

Готово. Дальше:
  1) Откройте https://$FQDN/ — мастер настройки создаст администратора и корпуса.
  2) Пароль брокера MQTT: $CONF_DIR/school-bell.env (BELL_MQTT_PASS) — он же в контроллерах.
  3) Пробный запуск без железа:  cd $APP_DIR && sudo -u $SERVICE_USER .venv/bin/python -m tools.simulator.demo --help
  4) Резервные копии: данные в $DATA_DIR (панель умеет скачивать копию базы).
EOF
