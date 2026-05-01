#!/usr/bin/env bash
# =============================================================================
# setup.sh — установка GLPI Sync на VM MeshCentral (10.10.16.2)
# Запускать от root: sudo bash setup.sh
# =============================================================================
set -euo pipefail

INSTALL_DIR="/opt/glpi-sync"
SERVICE_USER="glpisync"
SERVICE_FILE="glpi-sync.service"
PYTHON=""

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; NC='\033[0m'
info()  { echo -e "${GREEN}[INFO]${NC}  $*"; }
warn()  { echo -e "${YELLOW}[WARN]${NC}  $*"; }
error() { echo -e "${RED}[ERROR]${NC} $*"; exit 1; }

# ── 0. Root check ─────────────────────────────────────────────────────────────
[[ $EUID -eq 0 ]] || error "Запусти от root: sudo bash setup.sh"

# ── 1. Python — определение дистрибутива и установка ─────────────────────────
info "Проверка Python3..."

# Определяем пакетный менеджер
detect_pkg_manager() {
    if   command -v apt-get &>/dev/null; then echo "apt"
    elif command -v dnf     &>/dev/null; then echo "dnf"
    elif command -v yum     &>/dev/null; then echo "yum"
    elif command -v zypper  &>/dev/null; then echo "zypper"
    elif command -v apk     &>/dev/null; then echo "apk"
    else echo "unknown"
    fi
}

install_python() {
    local pm
    pm=$(detect_pkg_manager)
    info "Пакетный менеджер: $pm"
    case "$pm" in
        apt)
            info "Установка python3 + pip (apt)..."
            apt-get update -qq
            apt-get install -y -qq python3 python3-pip python3-venv curl
            ;;
        dnf)
            info "Установка python3 + pip (dnf)..."
            dnf install -y -q python3 python3-pip curl
            ;;
        yum)
            info "Установка python3 + pip (yum)..."
            yum install -y -q python3 python3-pip curl
            ;;
        zypper)
            info "Установка python3 + pip (zypper)..."
            zypper install -y -q python3 python3-pip curl
            ;;
        apk)
            info "Установка python3 + pip (apk)..."
            apk add --quiet python3 py3-pip curl
            ;;
        *)
            error "Неизвестный пакетный менеджер. Установи python3 вручную и перезапусти setup.sh"
            ;;
    esac
}

# Проверяем наличие python3
if command -v python3 &>/dev/null; then
    PYTHON=$(command -v python3)
    PYVER=$($PYTHON --version 2>&1)
    info "Найден: $PYVER — путь: $PYTHON"

    # Проверяем минимальную версию (нужен 3.8+)
    PY_MINOR=$($PYTHON -c "import sys; print(sys.version_info.minor)")
    PY_MAJOR=$($PYTHON -c "import sys; print(sys.version_info.major)")
    if [[ "$PY_MAJOR" -lt 3 || ("$PY_MAJOR" -eq 3 && "$PY_MINOR" -lt 8) ]]; then
        warn "Python $PY_MAJOR.$PY_MINOR слишком старый (нужен 3.8+). Обновляем..."
        install_python
        PYTHON=$(command -v python3)
    fi
else
    warn "Python3 не найден — устанавливаем..."
    install_python
    PYTHON=$(command -v python3)
    if [[ -z "$PYTHON" ]]; then
        error "Не удалось установить Python3. Установи вручную и перезапусти."
    fi
    info "Python3 установлен: $($PYTHON --version 2>&1)"
fi

# ── 2. pip — проверка и установка ────────────────────────────────────────────
info "Проверка pip..."
if ! $PYTHON -m pip --version &>/dev/null; then
    warn "pip не найден — устанавливаем..."

    # Сначала пробуем пакетный менеджер — самый надёжный способ
    pm=$(detect_pkg_manager)
    PIP_INSTALLED=false
    case "$pm" in
        apt)    apt-get install -y -qq python3-pip && PIP_INSTALLED=true ;;
        dnf)    dnf install -y -q python3-pip && PIP_INSTALLED=true ;;
        yum)    yum install -y -q python3-pip && PIP_INSTALLED=true ;;
        apk)    apk add --quiet py3-pip && PIP_INSTALLED=true ;;
    esac

    # Если пакетный менеджер не сработал — get-pip.py с правильным URL под версию Python
    if [[ "$PIP_INSTALLED" == false ]] && ! $PYTHON -m pip --version &>/dev/null; then
        warn "pip через пакетный менеджер не установился — пробуем get-pip.py..."

        PY_MAJOR=$($PYTHON -c "import sys; print(sys.version_info.major)")
        PY_MINOR=$($PYTHON -c "import sys; print(sys.version_info.minor)")
        PY_VER="${PY_MAJOR}.${PY_MINOR}"

        # bootstrap.pypa.io держит версионные URL для Python <= 3.9
        # Python 3.8 → https://bootstrap.pypa.io/pip/3.8/get-pip.py
        # Python 3.9 → https://bootstrap.pypa.io/pip/3.9/get-pip.py
        # Python 3.10+ → https://bootstrap.pypa.io/get-pip.py
        if [[ "$PY_MAJOR" -eq 3 && "$PY_MINOR" -le 9 ]]; then
            GETPIP_URL="https://bootstrap.pypa.io/pip/${PY_VER}/get-pip.py"
        else
            GETPIP_URL="https://bootstrap.pypa.io/get-pip.py"
        fi

        info "Скачиваем get-pip.py для Python ${PY_VER}: $GETPIP_URL"

        if command -v curl &>/dev/null; then
            curl -sSL "$GETPIP_URL" -o /tmp/get-pip.py
        elif command -v wget &>/dev/null; then
            wget -qO /tmp/get-pip.py "$GETPIP_URL"
        else
            error "Нет curl и wget. Установи pip вручную: apt-get install python3-pip"
        fi

        $PYTHON /tmp/get-pip.py --quiet
        rm -f /tmp/get-pip.py
    fi

    if ! $PYTHON -m pip --version &>/dev/null; then
        error "Не удалось установить pip. Попробуй вручную: apt-get install python3-pip"
    fi
fi
PIP_VER=$($PYTHON -m pip --version 2>&1)
info "pip: $PIP_VER"

# ── 3. Зависимости Python ────────────────────────────────────────────────────
info "Установка Python-пакетов (requests, websocket-client, schedule)..."

# Пробуем разные варианты установки пакетов
install_packages() {
    local pkgs="requests websocket-client schedule"
    # Вариант 1: с флагом для новых Ubuntu/Debian (PEP 668)
    if $PYTHON -m pip install --quiet --break-system-packages $pkgs 2>/dev/null; then
        return 0
    fi
    # Вариант 2: без флага (старые системы)
    if $PYTHON -m pip install --quiet $pkgs 2>/dev/null; then
        return 0
    fi
    # Вариант 3: через virtualenv
    warn "pip install не сработал напрямую — создаём virtualenv в $INSTALL_DIR/venv..."
    mkdir -p "$INSTALL_DIR"
    $PYTHON -m venv "$INSTALL_DIR/venv"
    "$INSTALL_DIR/venv/bin/pip" install --quiet $pkgs
    # Меняем PYTHON на путь внутри venv
    PYTHON="$INSTALL_DIR/venv/bin/python3"
    # Обновляем systemd unit чтобы использовал venv
    sed -i "s|ExecStart=.*python3|ExecStart=$INSTALL_DIR/venv/bin/python3|g" \
        "$(dirname "${BASH_SOURCE[0]}")/$SERVICE_FILE" 2>/dev/null || true
    info "virtualenv создан: $INSTALL_DIR/venv"
    return 0
}

if install_packages; then
    info "Пакеты установлены"
else
    error "Не удалось установить Python-пакеты. Проверь интернет-соединение."
fi

# Финальная проверка импортов
info "Проверка импортов..."
if $PYTHON -c "import requests, websocket, schedule; print('  OK: все модули загружаются')" 2>/dev/null; then
    info "Модули проверены успешно"
else
    error "Модули не импортируются. Попробуй: $PYTHON -m pip install requests websocket-client schedule"
fi

# ── 4. Пользователь ──────────────────────────────────────────────────────────
info "Создание системного пользователя '$SERVICE_USER'..."
if ! id "$SERVICE_USER" &>/dev/null; then
    useradd --system --no-create-home --shell /usr/sbin/nologin "$SERVICE_USER"
    info "Пользователь создан"
else
    info "Пользователь уже существует"
fi

# ── 5. Директория ────────────────────────────────────────────────────────────
info "Создание $INSTALL_DIR..."
mkdir -p "$INSTALL_DIR"

# ── 6. Копирование файлов ────────────────────────────────────────────────────
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
info "Копирование файлов из $SCRIPT_DIR → $INSTALL_DIR..."

for f in meshcentral_glpi_sync.py glpi_agent_deploy.py Install-GLPIAgent.ps1; do
    if [[ -f "$SCRIPT_DIR/$f" ]]; then
        cp "$SCRIPT_DIR/$f" "$INSTALL_DIR/"
        info "  Скопирован: $f"
    else
        warn "  Не найден: $f (добавь вручную)"
    fi
done

# .env — только если ещё нет (не затираем существующий)
if [[ ! -f "$INSTALL_DIR/.env" ]]; then
    if [[ -f "$SCRIPT_DIR/.env" ]]; then
        cp "$SCRIPT_DIR/.env" "$INSTALL_DIR/.env"
        info "  Скопирован: .env"
    else
        warn "  .env не найден — создай вручную по образцу .env.example"
    fi
else
    warn "  .env уже существует — не перезаписываем"
fi

# ── 7. Права ─────────────────────────────────────────────────────────────────
chown -R "$SERVICE_USER:$SERVICE_USER" "$INSTALL_DIR"
chmod 750 "$INSTALL_DIR"
chmod 640 "$INSTALL_DIR/.env" 2>/dev/null || true
chmod 644 "$INSTALL_DIR/"*.py 2>/dev/null || true
info "Права выставлены"

# ── 8. Проверка .env ─────────────────────────────────────────────────────────
info "Проверка конфигурации .env..."
ENV_OK=true
for key in MC_URL MC_USER MC_PASS GLPI_URL GLPI_APP GLPI_TOKEN; do
    val=$(grep -E "^${key}=" "$INSTALL_DIR/.env" 2>/dev/null | cut -d= -f2- || true)
    if [[ -z "$val" || "$val" == *"ЗАМЕНИ"* ]]; then
        warn "  Не заполнено: $key"
        ENV_OK=false
    else
        info "  OK: $key"
    fi
done

if [[ "$ENV_OK" == false ]]; then
    warn ""
    warn "Заполни незаполненные поля в $INSTALL_DIR/.env"
    warn "Затем запусти: sudo systemctl start glpi-sync"
fi

# ── 9. Проверка связности с GLPI ─────────────────────────────────────────────
GLPI_URL=$(grep -E "^GLPI_URL=" "$INSTALL_DIR/.env" 2>/dev/null | cut -d= -f2- || true)
if [[ -n "$GLPI_URL" && "$GLPI_URL" != *"ЗАМЕНИ"* ]]; then
    info "Проверка доступности GLPI ($GLPI_URL)..."
    HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" \
        --connect-timeout 5 "$GLPI_URL/apirest.php" 2>/dev/null || echo "000")
    if [[ "$HTTP_CODE" == "200" ]]; then
        info "  GLPI отвечает: HTTP $HTTP_CODE — OK"
    else
        warn "  GLPI вернул HTTP $HTTP_CODE — проверь адрес и порт"
    fi
fi

# ── 10. Systemd ────────────────────────────────────────────────────────────────
info "Установка systemd-сервиса..."
cp "$SCRIPT_DIR/$SERVICE_FILE" "/etc/systemd/system/$SERVICE_FILE"
systemctl daemon-reload
systemctl enable "$SERVICE_FILE"
info "Сервис зарегистрирован (glpi-sync)"

# ── 11. Итог ─────────────────────────────────────────────────────────────────
echo ""
echo -e "${GREEN}═══════════════════════════════════════════${NC}"
echo -e "${GREEN}  Установка завершена!${NC}"
echo -e "${GREEN}═══════════════════════════════════════════${NC}"
echo ""
echo "  Файлы:      $INSTALL_DIR"
echo "  Конфиг:     $INSTALL_DIR/.env"
echo "  Логи:       journalctl -u glpi-sync -f"
echo ""
if [[ "$ENV_OK" == true ]]; then
    echo "  Тест:       cd $INSTALL_DIR && python3 meshcentral_glpi_sync.py --dry-run"
    echo "  Запуск:     sudo systemctl start glpi-sync"
    echo "  Деплой:     cd $INSTALL_DIR && python3 glpi_agent_deploy.py --dry-run"
else
    echo -e "  ${YELLOW}Сначала заполни .env, затем:${NC}"
    echo "  Тест:       cd $INSTALL_DIR && python3 meshcentral_glpi_sync.py --dry-run"
    echo "  Запуск:     sudo systemctl start glpi-sync"
fi
echo ""
