#!/bin/bash
# Установка сервера «Школьный звонок» на РЕД ОС 8 (8.0/8.0.2+) или другой RHEL8-дистрибутив.
#
#   sudo bash deploy/install-redos.sh              # обычная установка в /opt/school-bell
#   sudo BELL_FQDN=bell.school.local bash deploy/install-redos.sh
#
# Отличия от Debian-варианта (install.sh):
#   • пакеты через dnf (python3.11, nginx, mosquitto, ffmpeg)
#   • nginx настраивается через /etc/nginx/conf.d (sites-available в EL8 нет)
#   • включён SELinux: разрешаем nginx проксировать на localhost:8000
#   • firewalld: открываем 80/443, MQTT 1883 и UDP 5004 (RTP-вещание)
# Скрипт можно запускать повторно: данные и существующие пароли не затрагиваются.
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/school-bell}"
DATA_DIR="${DATA_DIR:-/var/lib/school-bell}"
CONF_DIR="${CONF_DIR:-/etc/school-bell}"
SERVICE_USER="${SERVICE_USER:-school-bell}"
BELL_PORT="${BELL_PORT:-8000}"
RTP_PORT="${RTP_PORT:-5004}"
FQDN="${BELL_FQDN:-$(hostname -f 2>/dev/null || hostname)}"
SOURCE_DIR="$(cd "$(dirname "$0")/.." && pwd)"

[ "$(id -u)" = 0 ] || { echo "Запустите с правами root: sudo bash $0" >&2; exit 1; }
echo "==> Установка «Школьный звонок» из $SOURCE_DIR в $APP_DIR (данные: $DATA_DIR)"

# --- системные пакеты ---------------------------------------------------------------------
if command -v dnf >/dev/null; then
    PKGS="python3.11 python3.11-pip ffmpeg nginx mosquitto mosquitto-clients sqlite rsync policycoreutils-python-utils"
    if ! dnf install -y -q $PKGS >/dev/null 2>&1; then
        # python3.11 может отсутствовать под старым именем — пробуем дефолтный python3
        dnf install -y -q python3 python3-pip ffmpeg nginx mosquitto mosquitto-clients sqlite rsync policycoreutils-python-utils >/dev/null
    fi
else
    echo "!! dnf не найден. Установите вручную: python3.11, ffmpeg, mosquitto, nginx, rsync" >&2
    exit 1
fi
# интерпретатор: в EL8 новый python живёт под явным именем
if command -v python3.11 >/dev/null; then
    PYTHON_BIN="$(command -v python3.11)"
else
    PYTHON_BIN="$(command -v python3)"
fi
"$PYTHON_BIN" -c 'import sys; assert sys.version_info >= (3, 11)' 2>/dev/null \
    || { echo "!! Нужен Python 3.11+ (свежие fastapi/uvicorn/SQLAlchemy не ставятся на 3.10 и ниже)" >&2; exit 1; }
echo "==> Python: $("$PYTHON_BIN" -V 2>&1)"

# --- файлы и права --------------------------------------------------------------------------
install -d -m 0755 "$APP_DIR" "$CONF_DIR"
getent passwd "$SERVICE_USER" >/dev/null || useradd --system --home-dir "$DATA_DIR" --shell /usr/sbin/nologin "$SERVICE_USER"
install -d -m 0750 -o "$SERVICE_USER" -g "$SERVICE_USER" "$DATA_DIR"
chown -R root:root "$APP_DIR"

# код сервера: панель и её данные нужны на месте; тесты/прошивка/документация — нет.
install -d "$APP_DIR/bell"
if command -v rsync >/dev/null; then
    rsync -a --delete --exclude .venv --exclude tests --exclude firmware --exclude web \
            --exclude docs --exclude tools --exclude deploy --exclude .git "$SOURCE_DIR"/ "$APP_DIR"/
else
    (cd "$SOURCE_DIR" && tar --exclude=.venv --exclude=tests --exclude=firmware --exclude=web \
        --exclude=docs --exclude=tools --exclude=deploy --exclude=.git -cf - .) | tar -xf - -C "$APP_DIR"
fi

# --- python-окружение -------------------------------------------------------------------------
"$PYTHON_BIN" -m venv "$APP_DIR/.venv" 2>/dev/null || "$PYTHON_BIN" -m venv "$APP_DIR/.venv" --without-pip
if [ ! -x "$APP_DIR/.venv/bin/pip" ]; then
    "$PYTHON_BIN" -m ensurepip >/dev/null 2>&1 || true
fi
"$APP_DIR/.venv/bin/pip" install --upgrade pip -q
"$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/requirements.txt" -q
"$APP_DIR/.venv/bin/pip" check || true

# --- конфиг окружения ----------------------------------------------------------------------------
if [ ! -f "$CONF_DIR/school-bell.env" ]; then
    sed -e "s|^BELL_DATA_DIR=.*|BELL_DATA_DIR=$DATA_DIR|" \
        -e "s|^BELL_HOST=.*|BELL_HOST=127.0.0.1|" \
        -e "s|^BELL_PORT=.*|BELL_PORT=$BELL_PORT|" \
        "$SOURCE_DIR/.env.example" > "$CONF_DIR/school-bell.env"
    chmod 0640 "$CONF_DIR/school-bell.env"; chown root:"$SERVICE_USER" "$CONF_DIR/school-bell.env"
    echo "==> Конфиг создан: $CONF_DIR/school-bell.env (правьте при необходимости)"
fi

# --- SELinux: панель и nginx ------------------------------------------------------------------------
if command -v getenforce >/dev/null && [ "$(getenforce 2>/dev/null)" != "Disabled" ]; then
    # nginx (httpd_t) проксирует на порт панели; панель слушает 127.0.0.1 — этого достаточно
    setsebool -P httpd_can_network_connect 1 2>/dev/null || echo "!! Не удалось выставить httpd_can_network_connect — проверьте вручную" >&2
    # разрешить nginx работать с нестандартным портом на прослушку не нужно (80/443 стандартные);
    # помечаем каталоги данных, чтобы служба могла их писать
    semanage fcontext -a -t var_lib_t "$DATA_DIR(/.*)?" 2>/dev/null || true
    restorecon -R "$DATA_DIR" 2>/dev/null || true
fi

# --- mosquitto: локальная учётная запись и ACL ---------------------------------------------------------
if [ ! -f /etc/mosquitto/passwd_schoolbell ]; then
    MQTT_PASS="$(head -c 18 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 16)"
    mosquitto_passwd -b -c /etc/mosquitto/passwd_schoolbell schoolbell "$MQTT_PASS" >/dev/null
    chown mosquitto:mosquitto /etc/mosquitto/passwd_schoolbell; chmod 0600 /etc/mosquitto/passwd_schoolbell
    sed -i "s|^BELL_MQTT_PASS=.*|BELL_MQTT_PASS=$MQTT_PASS|" "$CONF_DIR/school-bell.env"
    echo "==> Учётная запись брокера: логин schoolbell, пароль записан в $CONF_DIR/school-bell.env"
    echo "    Тот же логин/пароль укажите в контроллерах (см. docs/PROTOCOL.md)."
fi
# EL8: /etc/mosquitto/conf.d подключён в базовом mosquitto.conf
install -d -m 0755 /etc/mosquitto/conf.d
install -m 0644 "$SOURCE_DIR/deploy/mosquitto.conf" /etc/mosquitto/conf.d/99-school-bell.conf
install -m 0644 "$SOURCE_DIR/deploy/mosquitto-acl" /etc/mosquitto/conf.d/acls_schoolbell
systemctl restart mosquitto

# --- systemd -------------------------------------------------------------------------------------
install -m 0644 "$SOURCE_DIR/deploy/school-bell.service" /etc/systemd/system/school-bell.service
systemctl daemon-reload
systemctl enable --now school-bell
sleep 2
systemctl --no-pager --lines 5 status school-bell || true

# --- nginx (EL8: conf.d, а не sites-available) ------------------------------------------------------
install -m 0644 "$SOURCE_DIR/deploy/nginx.conf" /etc/nginx/conf.d/school-bell.conf
CERT_DIR=/etc/nginx/ssl-school-bell
if [ ! -f "$CERT_DIR/fullchain.pem" ]; then
    install -d -m 0755 "$CERT_DIR"
    openssl req -x509 -nodes -newkey rsa:2048 -days 825 \
        -keyout "$CERT_DIR/privkey.pem" -out "$CERT_DIR/fullchain.pem" \
        -subj "/CN=$FQDN" >/dev/null 2>&1
    echo "==> Создан self-signed сертификат для $FQDN (825 дней)."
    echo "    Браузеры предупредят об этом; для настоящего сертификата: certbot certonly --nginx -d $FQDN"
fi
# SELinux-метка на сертификаты (httpd_sys_content_t уже по умолчанию для /etc/nginx)
restorecon -R "$CERT_DIR" 2>/dev/null || true
nginx -t && systemctl enable --now nginx >/dev/null 2>&1; systemctl reload nginx || systemctl restart nginx

# --- firewalld: панель (80/443), брокер (1883) и RTP-поток (UDP $RTP_PORT) ---------------------------
if systemctl is-active firewalld >/dev/null 2>&1; then
    firewall-cmd --permanent --add-service=http >/dev/null 2>&1 || true
    firewall-cmd --permanent --add-service=https >/dev/null 2>&1 || true
    # mqtt-сервиса в firewalld нет — открываем порт напрямую
    firewall-cmd --permanent --add-port=1883/tcp >/dev/null 2>&1 || true
    firewall-cmd --permanent --add-port="$RTP_PORT/udp" >/dev/null 2>&1 || true
    firewall-cmd --reload >/dev/null 2>&1 || true
    echo "==> firewalld: открыты 80, 443, 1883/tcp и UDP $RTP_PORT (RTP-вещание)"
fi

# --- проверка -------------------------------------------------------------------------------------
sleep 2
if curl -fsS "http://127.0.0.1:$BELL_PORT/api/meta" >/dev/null; then
    echo "==> Панель отвечает: https://$FQDN/  (сначала войдите и пройдите мастер настройки)"
else
    echo "!! Панель не ответила; журнал: journalctl -u school-bell -n 30" >&2
    echo "   Частые причины на РЕД ОС: SELinux (getenforce, ausearch -m avc -ts recent)," >&2
    echo "   firewall (firewall-cmd --list-all), отсутствие python3.11." >&2
    exit 1
fi
cat <<EOF

Готово. Дальше:
  1) Откройте https://$FQDN/ — мастер настройки создаст администратора и корпуса.
  2) Пароль брокера MQTT: $CONF_DIR/school-bell.env (BELL_MQTT_PASS) — он же в контроллерах.
  3) Контроллеры должны видеть сервер по сети: пинг, порт 1883 (MQTT) и UDP $RTP_PORT.
  4) Резервные копии: данные в $DATA_DIR (панель умеет скачивать копию базы).
EOF
