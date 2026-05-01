#Requires -RunAsAdministrator
<#
.SYNOPSIS
    Автоустановка GLPI Agent на Windows через MeshCentral.
    Скрипт запускается удалённо через MeshCentral RunCommand.

.NOTES
    Параметры передаются через переменные окружения или заменой плейсхолдеров
    при генерации скрипта на стороне сервера деплоя.
#>

# ── Настройки (подставляются deploy-скриптом) ──────────────────────────────
$GLPI_SERVER   = "%%GLPI_SERVER%%"        # https://glpi.example.com
$GLPI_TAG      = "%%GLPI_TAG%%"           # тег для группировки (например, офис/сеть)
$AGENT_VERSION = "%%AGENT_VERSION%%"      # например: 1.9
$DOWNLOAD_BASE = "%%DOWNLOAD_BASE%%"      # https://files.example.com или публичный URL

$AGENT_MSI     = "GLPI-Agent-$AGENT_VERSION-x64.msi"
$DOWNLOAD_URL  = "$DOWNLOAD_BASE/$AGENT_MSI"
$INSTALL_DIR   = "C:\Program Files\GLPI-Agent"
$LOG_FILE      = "C:\Windows\Temp\glpi-agent-install.log"
$SERVICE_NAME  = "GLPI-Agent"

# ── Вспомогательные функции ─────────────────────────────────────────────────
function Write-Log {
    param([string]$Msg, [string]$Level = "INFO")
    $line = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')  [$Level]  $Msg"
    Write-Host $line
    Add-Content -Path $LOG_FILE -Value $line -Encoding UTF8
}

function Exit-WithCode {
    param([int]$Code, [string]$Msg)
    if ($Code -eq 0) { Write-Log $Msg }
    else              { Write-Log $Msg "ERROR" }
    exit $Code
}

# ── 1. Проверка: агент уже установлен? ──────────────────────────────────────
Write-Log "=== GLPI Agent deploy started ==="
Write-Log "Хост: $env:COMPUTERNAME | ОС: $([System.Environment]::OSVersion.VersionString)"

$existing = Get-Service -Name $SERVICE_NAME -ErrorAction SilentlyContinue
if ($existing) {
    $ver = (Get-ItemProperty "HKLM:\SOFTWARE\GLPI-Agent" -ErrorAction SilentlyContinue).Version
    Write-Log "GLPI Agent уже установлен (версия: $ver). Проверяем конфигурацию..."

    # Проверяем, указывает ли агент на правильный сервер
    $cfgFile = "$INSTALL_DIR\etc\agent.cfg"
    if (Test-Path $cfgFile) {
        $cfgContent = Get-Content $cfgFile -Raw
        if ($cfgContent -match [regex]::Escape($GLPI_SERVER)) {
            Write-Log "Конфигурация актуальна. Перезапускаем сервис..."
            Restart-Service -Name $SERVICE_NAME -Force
            Exit-WithCode 0 "Агент уже установлен и настроен корректно."
        } else {
            Write-Log "Сервер в конфиге отличается — обновляем конфиг..." "WARN"
        }
    }
}

# ── 2. Скачивание MSI ────────────────────────────────────────────────────────
$tmpMsi = "$env:TEMP\$AGENT_MSI"
Write-Log "Скачивание: $DOWNLOAD_URL"

try {
    $wc = New-Object System.Net.WebClient
    $wc.DownloadFile($DOWNLOAD_URL, $tmpMsi)
    Write-Log "Файл скачан: $tmpMsi ($('{0:N0}' -f (Get-Item $tmpMsi).Length) байт)"
} catch {
    # Пробуем через BITS как fallback
    Write-Log "WebClient не сработал, пробуем BITS..." "WARN"
    try {
        Start-BitsTransfer -Source $DOWNLOAD_URL -Destination $tmpMsi -ErrorAction Stop
        Write-Log "BITS: файл получен"
    } catch {
        Exit-WithCode 1 "Не удалось скачать MSI: $_"
    }
}

if (-not (Test-Path $tmpMsi) -or (Get-Item $tmpMsi).Length -lt 1MB) {
    Exit-WithCode 1 "Файл MSI повреждён или пустой"
}

# ── 3. Тихая установка ──────────────────────────────────────────────────────
Write-Log "Установка MSI..."

# Параметры msiexec:
#   SERVER     — URL GLPI сервера
#   TAG        — тег устройства
#   ADDLOCAL   — компоненты (NetInventory для SNMP-сканирования)
#   EXECMODE   — service (запуск как служба Windows)
#   RUNNOW     — немедленный первый запуск после установки
$msiArgs = @(
    "/i", $tmpMsi,
    "/qn",
    "/l*v", "C:\Windows\Temp\glpi-agent-msi.log",
    "SERVER=`"$GLPI_SERVER`"",
    "TAG=`"$GLPI_TAG`"",
    "ADDLOCAL=ALL",
    "EXECMODE=service",
    "RUNNOW=1"
)

$proc = Start-Process -FilePath "msiexec.exe" -ArgumentList $msiArgs -Wait -PassThru
$exitCode = $proc.ExitCode

switch ($exitCode) {
    0    { Write-Log "MSI установлен успешно (код 0)" }
    3010 { Write-Log "MSI установлен, требуется перезагрузка (код 3010)" "WARN" }
    1602 { Exit-WithCode 1602 "Установка отменена пользователем" }
    1603 { Exit-WithCode 1603 "Критическая ошибка MSI — см. C:\Windows\Temp\glpi-agent-msi.log" }
    default { Exit-WithCode $exitCode "msiexec вернул код $exitCode" }
}

# ── 4. Проверка службы ───────────────────────────────────────────────────────
Start-Sleep -Seconds 5
$svc = Get-Service -Name $SERVICE_NAME -ErrorAction SilentlyContinue
if (-not $svc) {
    Exit-WithCode 1 "Служба '$SERVICE_NAME' не найдена после установки"
}

if ($svc.Status -ne "Running") {
    Write-Log "Служба не запущена — запускаем..." "WARN"
    Start-Service -Name $SERVICE_NAME -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 3
}

$svc.Refresh()
Write-Log "Статус службы: $($svc.Status)"

# ── 5. Проверка конфига ──────────────────────────────────────────────────────
$cfgFile = "$INSTALL_DIR\etc\agent.cfg"
if (Test-Path $cfgFile) {
    Write-Log "Конфиг найден: $cfgFile"
    $cfgLines = Get-Content $cfgFile | Where-Object { $_ -match "^(server|tag|no-ssl)" }
    $cfgLines | ForEach-Object { Write-Log "  cfg: $_" }
} else {
    Write-Log "Конфиг не найден по пути $cfgFile" "WARN"
}

# ── 6. Принудительный первый инвентарь ──────────────────────────────────────
$agentExe = "$INSTALL_DIR\glpi-agent.bat"
if (Test-Path $agentExe) {
    Write-Log "Запускаем первый инвентарь..."
    Start-Process -FilePath $agentExe -ArgumentList "--force" -NoNewWindow -Wait
    Write-Log "Первый инвентарь отправлен"
} else {
    Write-Log "glpi-agent.bat не найден, инвентарь будет отправлен по расписанию" "WARN"
}

# ── 7. Очистка временных файлов ─────────────────────────────────────────────
Remove-Item -Path $tmpMsi -Force -ErrorAction SilentlyContinue
Write-Log "Временный MSI удалён"

# ── Итог ─────────────────────────────────────────────────────────────────────
Write-Log "=== Установка завершена успешно ==="
Write-Log "Хост '$env:COMPUTERNAME' зарегистрирован в GLPI: $GLPI_SERVER"
exit 0
