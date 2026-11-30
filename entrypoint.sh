#!/bin/bash
# Идемпотентная подготовка контейнера, затем запуск webide.
# Всё сетевое идёт через socks5h-прокси (PROXY_URL).
export DEBIAN_FRONTEND=noninteractive
export PATH="/root/.local/bin:$PATH"
PROXY="${PROXY_URL:-socks5h://vless-client:1080}"
AGY_URL="${AGY_DWNL_URL:-}"
PORT="${PORT:-7681}"
HOST="${HOST:-0.0.0.0}"
log() { echo "[entrypoint] $*"; }

INIT_STATUS_FILE="/tmp/init_status.json"
INIT_PID=""

cleanup_init_server() {
  if [ -n "$INIT_PID" ]; then
    kill "$INIT_PID" 2>/dev/null || true
    wait "$INIT_PID" 2>/dev/null || true
    INIT_PID=""
  fi
  rm -f "$INIT_STATUS_FILE"
}
trap cleanup_init_server EXIT INT TERM

start_init_server() {
  if [ -z "$INIT_PID" ] && command -v python3 >/dev/null 2>&1 && [ -f /opt/webide/init_server.py ]; then
    PORT="$PORT" HOST="$HOST" python3 /opt/webide/init_server.py >/dev/null 2>&1 &
    INIT_PID=$!
    log "запущен сервер ожидания (PID $INIT_PID) на порту $PORT"
  fi
}

set_init_status() {
  local pct="$1" cur_step="$2" label="$3" detail="$4"
  log "[$pct%] $label ($detail)"
  cat <<EOF > "$INIT_STATUS_FILE"
{
  "percent": $pct,
  "label": "$label",
  "detail": "$detail",
  "steps": [
    {"id": "proxy", "title": "Сетевой прокси и сертификаты", "done": $([ "$pct" -ge 15 ] && echo true || echo false), "active": $([ "$cur_step" = "proxy" ] && echo true || echo false)},
    {"id": "packages", "title": "Системные пакеты (apt, node, npm)", "done": $([ "$pct" -ge 40 ] && echo true || echo false), "active": $([ "$cur_step" = "packages" ] && echo true || echo false)},
    {"id": "uv", "title": "Менеджер пакетов uv (для MCP серверов)", "done": $([ "$pct" -ge 60 ] && echo true || echo false), "active": $([ "$cur_step" = "uv" ] && echo true || echo false)},
    {"id": "agy", "title": "Бинарник и компоненты agy CLI", "done": $([ "$pct" -ge 75 ] && echo true || echo false), "active": $([ "$cur_step" = "agy" ] && echo true || echo false)},
    {"id": "vendor", "title": "Компоненты Monaco Editor и xterm", "done": $([ "$pct" -ge 90 ] && echo true || echo false), "active": $([ "$cur_step" = "vendor" ] && echo true || echo false)},
    {"id": "ready", "title": "Запуск webide сервера", "done": $([ "$pct" -ge 100 ] && echo true || echo false), "active": $([ "$cur_step" = "ready" ] && echo true || echo false)}
  ]
}
EOF
}

# ── Запуск страницы ожидания ──
start_init_server
set_init_status 5 "proxy" "Инициализация контейнера..." "Настройка прокси $PROXY"

# ── прокси для curl, apt и npm ──
echo "proxy = \"$PROXY\"" > /root/.curlrc
printf 'Acquire::http::Proxy "%s";\nAcquire::https::Proxy "%s";\n' "$PROXY" "$PROXY" > /etc/apt/apt.conf.d/80proxy
echo "proxy=\"$PROXY\"" > /root/.npmrc
echo "https-proxy=\"$PROXY\"" >> /root/.npmrc

set_init_status 15 "packages" "Проверка системных пакетов..." "Проверка наличия git, python3, node, uv..."

# ── пакеты (пропускается, если всё уже стоит) ──
need=0
for c in python3 git curl nc ssh tar node npm uv; do command -v "$c" >/dev/null 2>&1 || need=1; done
python3 -c 'import aiohttp, pyte, aiohttp_socks' 2>/dev/null || need=1
if [ "$need" = 1 ]; then
  set_init_status 20 "packages" "Установка системных пакетов..." "Обновление apt и установка утилит..."
  if ! (apt-get update && apt-get install -yq --no-install-recommends \
        python3 python3-aiohttp python3-pyte python3-aiohttp-socks git curl ca-certificates tar netcat-openbsd openssh-client less procps nano nodejs npm); then
    log "ОШИБКА: не удалось установить пакеты (проверьте прокси $PROXY)"
  fi
  start_init_server
fi

set_init_status 40 "uv" "Проверка uv..." "Проверка менеджера MCP пакетов..."

# ── uv и uvx для запуска Python MCP-серверов ──
if ! command -v uv >/dev/null 2>&1 || ! command -v uvx >/dev/null 2>&1; then
  set_init_status 45 "uv" "Установка uv..." "Загрузка и установка uv с astral.sh..."
  mkdir -p /root/.local/bin
  if ! (curl -fsSL https://astral.sh/uv/install.sh | env UV_INSTALL_DIR="/root/.local/bin" sh); then
    apt-get install -yq --no-install-recommends python3-pip >/dev/null 2>&1 || true
    pip3 install --break-system-packages -q uv 2>&1 | tail -2 || log "ОШИБКА: не удалось установить uv"
  fi
fi

# ── запасной путь, если каких-то python-пакетов нет в apt (pip тоже идёт через прокси) ──
if ! python3 -c 'import aiohttp, pyte, aiohttp_socks' 2>/dev/null; then
  set_init_status 55 "uv" "Установка Python библиотек..." "Установка aiohttp, pyte через pip..."
  apt-get install -yq --no-install-recommends python3-pip >/dev/null 2>&1
  pip3 install --break-system-packages -q aiohttp pyte aiohttp-socks 2>&1 | tail -2
fi

set_init_status 60 "agy" "Проверка agy CLI..." "Проверка конфигурации agy..."

# ── agy и конфиги ──
mkdir -p /root/.local/bin /root/.antigravity /root/.gemini/config
if [ ! -s /root/.gemini/config/mcp_config.json ]; then
  echo '{"mcpServers": {}}' > /root/.gemini/config/mcp_config.json
fi
if [ ! -x /root/.local/bin/agy ]; then
  if [ -z "$AGY_URL" ]; then
    log "AGY_DWNL_URL не задан, agy не установлен"
  else
    set_init_status 65 "agy" "Загрузка agy CLI..." "Скачивание бинарника agy..."
    if curl -fsSL "$AGY_URL" -o /tmp/agy.tar.gz \
       && tar -xzf /tmp/agy.tar.gz -C /root/.local/bin antigravity \
       && mv /root/.local/bin/antigravity /root/.local/bin/agy \
       && chmod +x /root/.local/bin/agy; then
      set_init_status 72 "agy" "Инициализация agy..." "Выполнение agy install..."
      /root/.local/bin/agy install || true
    else
      log "ОШИБКА: не удалось скачать/распаковать agy"
    fi
    rm -f /tmp/agy.tar.gz
  fi
fi

set_init_status 75 "vendor" "Проверка компонентов интерфейса..." "Проверка Monaco Editor и xterm.js..."

# ── Monaco и xterm.js: качаем из npm-реестра через прокси и отдаём локально (иначе webide возьмёт CDN) ──
V="${VENDOR_DIR:-/opt/webide/vendor}"
if [ ! -f "$V/monaco-editor/min/vs/loader.js" ] || [ ! -f "$V/xterm/lib/xterm.js" ] || [ ! -f "$V/addon-fit/lib/addon-fit.js" ]; then
  set_init_status 80 "vendor" "Загрузка Monaco и xterm.js..." "Качаем пакеты редактора через прокси..."
  mkdir -p "$V"
  fetch_pkg() { # url имя-папки маски-внутри-package…
    local url="$1" name="$2"; shift 2
    local tmp; tmp=$(mktemp -d)
    if curl -fsSL "$url" | tar -xz -C "$tmp" --wildcards "$@"; then
      rm -rf "${V:?}/$name" && mv "$tmp/package" "$V/$name"
    else
      log "не удалось скачать $name, будет использован CDN"
    fi
    rm -rf "$tmp"
  }
  fetch_pkg https://registry.npmjs.org/monaco-editor/-/monaco-editor-0.52.0.tgz monaco-editor 'package/min/*'
  fetch_pkg https://registry.npmjs.org/@xterm/xterm/-/xterm-5.5.0.tgz xterm 'package/lib/*' 'package/css/*'
  fetch_pkg https://registry.npmjs.org/@xterm/addon-fit/-/addon-fit-0.10.0.tgz addon-fit 'package/lib/*'
fi

set_init_status 90 "ready" "Настройка окружения..." "Настройка Git и ключей..."

# ── git ──
git config --global http.proxy "$PROXY"
git config --global --replace-all safe.directory '*'
git config --global credential.helper "store --file=/root/.antigravity/git-credentials"
[ -n "${GIT_USER_NAME:-}" ]  && git config --global user.name  "$GIT_USER_NAME"
[ -n "${GIT_USER_EMAIL:-}" ] && git config --global user.email "$GIT_USER_EMAIL"

# ── ssh-ключи (если смонтированы) ──
mkdir -p /root/.ssh && chmod 700 /root/.ssh
chmod 600 /root/.ssh/id_* 2>/dev/null || true

set_init_status 100 "ready" "Запуск webide..." "Готово! Переключение на webide..."

# ── Остановка заглушки перед запуском основного сервера ──
if [ -n "$INIT_PID" ]; then
  kill "$INIT_PID" 2>/dev/null || true
  wait "$INIT_PID" 2>/dev/null || true
  INIT_PID=""
fi
rm -f "$INIT_STATUS_FILE"

log "запускаю webide на порту $PORT"
exec python3 /opt/webide/server.py
