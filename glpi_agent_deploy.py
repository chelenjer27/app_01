#!/usr/bin/env python3
"""
glpi_agent_deploy.py
Автоматический деплой GLPI Agent на Windows-устройства через MeshCentral API.

Алгоритм:
  1. Подключается к MeshCentral WebSocket API
  2. Получает список Windows-устройств (онлайн)
  3. Проверяет, установлен ли уже GLPI Agent (через реестр Windows)
  4. На устройства без агента отправляет PowerShell-скрипт установки
  5. Отслеживает результат выполнения
  6. Формирует отчёт

Требования:
    pip install requests websocket-client

Использование:
    python glpi_agent_deploy.py                    # деплой на все онлайн Windows
    python glpi_agent_deploy.py --dry-run          # показать список, не деплоить
    python glpi_agent_deploy.py --node "PC-001"    # только конкретное устройство
    python glpi_agent_deploy.py --force            # переустановить даже если есть агент
    python glpi_agent_deploy.py --mesh "Офис-М"   # только устройства из одного меша
"""

import argparse
import json
import logging
import os
import re
import ssl
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

import websocket

# ─── Настройки ───────────────────────────────────────────────────────────────
MESHCENTRAL_URL    = os.getenv("MC_URL",    "https://mesh.example.com")
MESHCENTRAL_USER   = os.getenv("MC_USER",   "admin")
MESHCENTRAL_PASS   = os.getenv("MC_PASS",   "password")
# API-ключ обходит 2FA. Получить: MeshCentral → Мой аккаунт → API Keys → Add
MESHCENTRAL_APIKEY = os.getenv("MC_APIKEY", "")

GLPI_SERVER      = os.getenv("GLPI_URL",      "https://glpi.example.com")
GLPI_TAG         = os.getenv("GLPI_TAG",      "auto-deploy")
AGENT_VERSION    = os.getenv("AGENT_VERSION", "1.9")
# URL для скачивания MSI на целевых машинах.
# Можно поставить nginx/apache рядом с MeshCentral и положить MSI туда.
DOWNLOAD_BASE    = os.getenv("DOWNLOAD_BASE", "https://files.example.com/glpi-agent")

# Таймаут ожидания результата выполнения команды (секунды)
CMD_TIMEOUT_SEC  = int(os.getenv("CMD_TIMEOUT", "300"))

# Параллельность — сколько устройств деплоить одновременно
MAX_PARALLEL     = int(os.getenv("MAX_PARALLEL", "5"))

PS_SCRIPT_PATH   = Path(__file__).parent / "Install-GLPIAgent.ps1"
LOG_LEVEL        = os.getenv("LOG_LEVEL", "INFO")

# ─── Логирование ─────────────────────────────────────────────────────────────
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL.upper(), logging.INFO),
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("deploy.log", encoding="utf-8"),
    ],
)
log = logging.getLogger("glpi-deploy")


# ─── Модели ──────────────────────────────────────────────────────────────────
@dataclass
class WinDevice:
    node_id:   str
    mesh_id:   str
    name:      str
    ip:        str  = ""
    os_name:   str  = ""
    online:    bool = False
    mesh_name: str  = ""


@dataclass
class DeployResult:
    device:   WinDevice
    success:  Optional[bool] = None   # None = не запускался
    output:   str = ""
    error:    str = ""
    duration: float = 0.0


# ─── MeshCentral WebSocket клиент ────────────────────────────────────────────
class MeshCentralWS:
    """
    Постоянное WebSocket соединение с MeshCentral.
    Поддерживает:
      - получение списка узлов (nodes)
      - выполнение команд (runcommands / msg)
      - ожидание ответов с таймаутом
    """

    def __init__(self, url: str, username: str, password: str,
                 apikey: str = "", verify_ssl: bool = True):
        self.base_url   = url.rstrip("/")
        self.username   = username
        self.password   = password
        self.apikey     = apikey        # если задан — используется вместо cookie (обходит 2FA)
        self.verify_ssl = verify_ssl

        self._ws:       Optional[websocket.WebSocketApp] = None
        self._thread:   Optional[threading.Thread]       = None
        self._lock      = threading.Lock()
        self._connected = threading.Event()
        self._pending:  dict[str, threading.Event] = {}   # action → Event
        self._results:  dict[str, dict]            = {}   # action → payload
        # Для команд: nodeid → {Event, output}
        self._cmd_events: dict[str, threading.Event] = {}
        self._cmd_results: dict[str, dict]           = {}

    # ── Подключение ───────────────────────────────────────────────────────────
    def connect(self):
        ws_url = (
            self.base_url
            .replace("https://", "wss://")
            .replace("http://",  "ws://")
        ) + "/control.ashx"

        log.info("Подключение к MeshCentral: %s", ws_url)

        ssl_opts = {} if self.verify_ssl else {"cert_reqs": ssl.CERT_NONE}
        # При API-ключе авторизация через заголовок WS-запроса
        extra_headers = self._build_auth_header() if self.apikey else {}

        self._ws = websocket.WebSocketApp(
            ws_url,
            header     = extra_headers,
            on_open    = self._on_open,
            on_message = self._on_message,
            on_error   = self._on_error,
            on_close   = self._on_close,
        )
        self._thread = threading.Thread(
            target=self._ws.run_forever,
            kwargs={"sslopt": ssl_opts, "ping_interval": 20, "ping_timeout": 10},
            daemon=True,
        )
        self._thread.start()

        if not self._connected.wait(timeout=15):
            raise TimeoutError("MeshCentral: нет соединения за 15 секунд")

    def disconnect(self):
        if self._ws:
            self._ws.close()

    # ── WebSocket callbacks ────────────────────────────────────────────────────
    def _build_auth_header(self) -> dict:
        """Заголовок для авторизации по API-ключу (обходит 2FA)."""
        import base64
        raw = f"{self.username}\n{self.apikey}"
        encoded = base64.b64encode(raw.encode()).decode()
        return {"x-meshauth": encoded}

    def _on_open(self, ws):
        log.debug("WS: соединение открыто")
        if not self.apikey:
            # Логин через WS action (только без 2FA)
            log.debug("WS: авторизация по паролю")
            self._send({"action": "login", "username": self.username,
                        "password": self.password, "loginkey": ""})
        else:
            # При API-ключе авторизация через заголовок — логин не нужен
            log.debug("WS: авторизация по API-ключу (заголовок x-meshauth)")
            self._connected.set()

    def _on_message(self, ws, message):
        try:
            data = json.loads(message)
        except json.JSONDecodeError:
            return

        action = data.get("action", "")

        # Логин (только для режима пароль, при API-ключе не приходит)
        if action == "login":
            result = data.get("result", "")
            if result == "OK" or data.get("ok"):
                log.debug("MeshCentral: авторизация по паролю OK")
                self._connected.set()
            else:
                log.error("MeshCentral: ошибка авторизации: %s", data)

        # Список узлов
        elif action == "nodes":
            with self._lock:
                self._results["nodes"] = data
            ev = self._pending.get("nodes")
            if ev:
                ev.set()

        # Ответ на выполнение команды (RunCommand возвращает тип "msg")
        elif action == "msg":
            node_id = data.get("nodeid", "")
            msg_type = data.get("type", "")
            # type=5 — stdout от RunCommand
            if msg_type in ("5", 5) and node_id:
                with self._lock:
                    if node_id not in self._cmd_results:
                        self._cmd_results[node_id] = {"output": "", "exitcode": None}
                    self._cmd_results[node_id]["output"] += data.get("data", "")
                    if data.get("exitcode") is not None:
                        self._cmd_results[node_id]["exitcode"] = data["exitcode"]
                        ev = self._cmd_events.get(node_id)
                        if ev:
                            ev.set()

        # Статус команды (runcommand response)
        elif action == "runcommands":
            node_id = data.get("nodeid", "")
            if node_id:
                with self._lock:
                    if node_id not in self._cmd_results:
                        self._cmd_results[node_id] = {"output": "", "exitcode": None}
                    if data.get("result") == "OK":
                        log.debug("RunCommand принят узлом %s", node_id)

    def _on_error(self, ws, error):
        log.error("WS ошибка: %s", error)

    def _on_close(self, ws, code, msg):
        log.debug("WS закрыт: code=%s msg=%s", code, msg)

    # ── Отправка ──────────────────────────────────────────────────────────────
    def _send(self, payload: dict):
        if self._ws:
            self._ws.send(json.dumps(payload))

    # ── Получить список узлов ─────────────────────────────────────────────────
    def get_nodes(self) -> dict:
        ev = threading.Event()
        with self._lock:
            self._pending["nodes"] = ev
        self._send({"action": "nodes"})
        if not ev.wait(timeout=30):
            raise TimeoutError("Нет ответа на 'nodes' за 30 секунд")
        with self._lock:
            return self._results.get("nodes", {})

    # ── Выполнить PowerShell на устройстве ────────────────────────────────────
    def run_powershell(self, node_id: str, script: str,
                       timeout: int = CMD_TIMEOUT_SEC) -> dict:
        """
        Отправляет PowerShell-скрипт через RunCommand.
        Возвращает {"output": str, "exitcode": int|None, "timeout": bool}
        """
        ev = threading.Event()
        with self._lock:
            self._cmd_events[node_id]  = ev
            self._cmd_results[node_id] = {"output": "", "exitcode": None}

        # MeshCentral RunCommand:
        #   type=6 → PowerShell
        payload = {
            "action":  "runcommands",
            "nodeid":  node_id,
            "type":    6,           # 6 = PowerShell
            "cmds":    script,
            "runAsUser": 0,         # 0 = SYSTEM
            "responsetimeout": timeout,
        }
        self._send(payload)
        log.debug("RunCommand отправлен → %s", node_id)

        timed_out = not ev.wait(timeout=timeout + 30)
        with self._lock:
            result = dict(self._cmd_results.get(node_id, {}))
            result["timeout"] = timed_out
            # Cleanup
            self._cmd_events.pop(node_id, None)
            self._cmd_results.pop(node_id, None)

        return result


# ─── Фильтрация устройств ─────────────────────────────────────────────────────
def parse_windows_devices(nodes_data: dict,
                          filter_mesh: Optional[str] = None,
                          filter_name: Optional[str] = None) -> list[WinDevice]:
    devices = []
    for mesh_id, node_list in nodes_data.get("nodes", {}).items():
        mesh_name = mesh_id  # MeshCentral иногда не возвращает имя меша в этом ответе
        for node in node_list:
            os_name = node.get("osname", node.get("hardware", {}).get("osname", ""))
            # Фильтруем только Windows
            if "windows" not in os_name.lower():
                continue

            name   = node.get("name") or node.get("hostname") or node.get("_id", "")
            online = node.get("conn", 0) > 0

            # Фильтры командной строки
            if filter_name and filter_name.lower() not in name.lower():
                continue
            if filter_mesh and filter_mesh.lower() not in mesh_name.lower():
                continue

            # IP
            ip = ""
            for iface in node.get("netif", {}).values():
                if isinstance(iface, dict):
                    addr = iface.get("ipv4") or iface.get("addr", "")
                    if addr and not addr.startswith("127."):
                        ip = addr
                        break

            devices.append(WinDevice(
                node_id   = node["_id"],
                mesh_id   = mesh_id,
                name      = name,
                ip        = ip,
                os_name   = os_name,
                online    = online,
                mesh_name = mesh_name,
            ))

    return devices


# ─── Проверка наличия GLPI Agent ─────────────────────────────────────────────
CHECK_SCRIPT = r"""
$svc = Get-Service -Name 'GLPI-Agent' -ErrorAction SilentlyContinue
if ($svc) {
    $ver = (Get-ItemProperty 'HKLM:\SOFTWARE\GLPI-Agent' -ErrorAction SilentlyContinue).Version
    Write-Output "INSTALLED:$($ver -replace '\s','')"
} else {
    # Проверяем также по реестру MSI
    $msi = Get-WmiObject Win32_Product -Filter "Name LIKE '%GLPI%'" -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($msi) {
        Write-Output "INSTALLED:$($msi.Version)"
    } else {
        Write-Output "NOT_INSTALLED"
    }
}
"""


def is_agent_installed(mc: MeshCentralWS, device: WinDevice) -> tuple[bool, str]:
    """Возвращает (установлен, версия)."""
    result = mc.run_powershell(device.node_id, CHECK_SCRIPT, timeout=30)
    output = result.get("output", "")
    if "INSTALLED:" in output:
        ver = output.split("INSTALLED:")[-1].strip()
        return True, ver
    return False, ""


# ─── Генерация финального PowerShell-скрипта ─────────────────────────────────
def build_install_script() -> str:
    """Читает Install-GLPIAgent.ps1 и подставляет параметры."""
    if not PS_SCRIPT_PATH.exists():
        raise FileNotFoundError(f"Скрипт не найден: {PS_SCRIPT_PATH}")

    script = PS_SCRIPT_PATH.read_text(encoding="utf-8")
    replacements = {
        "%%GLPI_SERVER%%":  GLPI_SERVER,
        "%%GLPI_TAG%%":     GLPI_TAG,
        "%%AGENT_VERSION%%": AGENT_VERSION,
        "%%DOWNLOAD_BASE%%": DOWNLOAD_BASE,
    }
    for placeholder, value in replacements.items():
        script = script.replace(placeholder, value)

    # Проверяем, что все плейсхолдеры заменены
    remaining = re.findall(r"%%\w+%%", script)
    if remaining:
        raise ValueError(f"Незаполненные плейсхолдеры в скрипте: {remaining}")

    return script


# ─── Деплой на одно устройство ───────────────────────────────────────────────
def deploy_to_device(mc: MeshCentralWS, device: WinDevice,
                     script: str, force: bool) -> DeployResult:
    result = DeployResult(device=device)
    t0 = time.time()

    log.info("→ %s (%s) [%s]", device.name, device.ip, device.os_name)

    # Проверяем наличие агента
    if not force:
        installed, ver = is_agent_installed(mc, device)
        if installed:
            log.info("  ✓ Агент уже установлен (v%s) — пропускаем", ver)
            result.success = True
            result.output  = f"Already installed: {ver}"
            result.duration = time.time() - t0
            return result
        log.info("  Агент не найден — начинаем установку")
    else:
        log.info("  --force: переустановка")

    # Запускаем установку
    cmd_result = mc.run_powershell(device.node_id, script, timeout=CMD_TIMEOUT_SEC)
    result.output   = cmd_result.get("output", "")
    result.duration = time.time() - t0

    if cmd_result.get("timeout"):
        result.success = False
        result.error   = f"Таймаут ({CMD_TIMEOUT_SEC}с)"
        log.error("  ✗ %s — таймаут", device.name)
        return result

    exit_code = cmd_result.get("exitcode")

    # PowerShell exit 0 и 3010 (требуется перезагрузка) считаем успехом
    if exit_code in (0, 3010, None):
        # Дополнительная проверка по выводу скрипта
        if "Установка завершена успешно" in result.output or exit_code == 0:
            result.success = True
            log.info("  ✓ %s — установлен успешно (%.0fs)", device.name, result.duration)
        elif exit_code == 3010:
            result.success = True
            log.warning("  ✓ %s — установлен, требуется перезагрузка", device.name)
        else:
            result.success = False
            result.error   = "Нет подтверждения в выводе скрипта"
            log.warning("  ? %s — exit=%s, но нет строки успеха", device.name, exit_code)
    else:
        result.success = False
        result.error   = f"Exit code: {exit_code}"
        log.error("  ✗ %s — ошибка (exit=%s)", device.name, exit_code)

    # Выводим последние строки лога
    tail = "\n".join(result.output.strip().splitlines()[-5:])
    for line in tail.splitlines():
        log.debug("    %s", line)

    return result


# ─── Формирование отчёта ─────────────────────────────────────────────────────
def print_report(results: list[DeployResult]):
    print("\n" + "═" * 65)
    print("  ОТЧЁТ О ДЕПЛОЕ GLPI AGENT")
    print("═" * 65)

    success  = [r for r in results if r.success is True]
    failed   = [r for r in results if r.success is False]
    skipped  = [r for r in results if r.success is None]

    print(f"  Всего устройств: {len(results)}")
    print(f"  ✓ Успешно:       {len(success)}")
    print(f"  ✗ Ошибки:        {len(failed)}")
    print(f"  – Пропущено:     {len(skipped)}")

    if failed:
        print("\n  Ошибки:")
        for r in failed:
            print(f"    ✗ {r.device.name:<30} {r.error}")

    if success:
        print("\n  Установлено:")
        for r in success:
            already = "уже был" if "Already" in r.output else f"{r.duration:.0f}с"
            print(f"    ✓ {r.device.name:<30} [{already}]")

    print("═" * 65)

    # Запись JSON-отчёта
    report_file = f"deploy_report_{datetime.now():%Y%m%d_%H%M%S}.json"
    report_data = [
        {
            "name":     r.device.name,
            "ip":       r.device.ip,
            "success":  r.success,
            "error":    r.error,
            "duration": round(r.duration, 1),
            "output_tail": "\n".join(r.output.strip().splitlines()[-10:]),
        }
        for r in results
    ]
    Path(report_file).write_text(
        json.dumps(report_data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"\n  JSON-отчёт: {report_file}")


# ─── Точка входа ─────────────────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(
        description="Деплой GLPI Agent на Windows через MeshCentral"
    )
    parser.add_argument("--dry-run",    action="store_true",
                        help="Показать список устройств, не деплоить")
    parser.add_argument("--force",      action="store_true",
                        help="Переустановить даже если агент уже есть")
    parser.add_argument("--node",       metavar="NAME",
                        help="Деплоить только на устройство с этим именем")
    parser.add_argument("--mesh",       metavar="NAME",
                        help="Деплоить только устройства из этого меша")
    parser.add_argument("--no-verify",  action="store_true",
                        help="Не проверять SSL-сертификат MeshCentral")
    parser.add_argument("--offline-too", action="store_true",
                        help="Включать офлайн-устройства (обычно пропускаются)")
    args = parser.parse_args()

    log.info("═" * 60)
    log.info("GLPI Agent Auto-Deploy  |  %s", datetime.now().strftime("%Y-%m-%d %H:%M"))
    log.info("GLPI сервер: %s", GLPI_SERVER)
    log.info("Версия агента: %s", AGENT_VERSION)
    log.info("Источник MSI: %s/%s", DOWNLOAD_BASE, f"GLPI-Agent-{AGENT_VERSION}-x64.msi")
    log.info("═" * 60)

    # Собираем скрипт заранее — лучше упасть здесь, чем на полпути
    if not args.dry_run:
        try:
            install_script = build_install_script()
            log.info("PowerShell-скрипт подготовлен (%d символов)", len(install_script))
        except Exception as exc:
            log.error("Ошибка подготовки скрипта: %s", exc)
            sys.exit(1)

    # Подключаемся к MeshCentral
    mc = MeshCentralWS(
        MESHCENTRAL_URL, MESHCENTRAL_USER, MESHCENTRAL_PASS,
        apikey=MESHCENTRAL_APIKEY,
        verify_ssl=not args.no_verify,
    )
    try:
        mc.connect()
    except Exception as exc:
        log.error("Не удалось подключиться к MeshCentral: %s", exc)
        sys.exit(1)

    try:
        # Получаем устройства
        nodes_data = mc.get_nodes()
        all_devices = parse_windows_devices(
            nodes_data,
            filter_mesh=args.mesh,
            filter_name=args.node,
        )

        log.info("Windows-устройств найдено: %d", len(all_devices))

        # Фильтруем офлайн
        if not args.offline_too:
            online_devices = [d for d in all_devices if d.online]
            offline_count  = len(all_devices) - len(online_devices)
            if offline_count:
                log.warning("Офлайн (пропущены): %d", offline_count)
            devices = online_devices
        else:
            devices = all_devices

        if not devices:
            log.warning("Нет доступных устройств для деплоя")
            return

        # DRY-RUN
        if args.dry_run:
            print(f"\n{'Имя':<30} {'IP':<16} {'ОС':<35} Онлайн")
            print("─" * 90)
            for d in devices:
                print(f"{d.name:<30} {d.ip:<16} {d.os_name:<35} {'✓' if d.online else '✗'}")
            print(f"\nВсего: {len(devices)}")
            return

        # Деплой (с ограничением параллельности)
        results: list[DeployResult] = []
        sem = threading.Semaphore(MAX_PARALLEL)

        def deploy_thread(device):
            with sem:
                res = deploy_to_device(mc, device, install_script, args.force)
                results.append(res)

        threads = []
        for device in devices:
            t = threading.Thread(target=deploy_thread, args=(device,), daemon=True)
            t.start()
            threads.append(t)

        for t in threads:
            t.join()

        print_report(results)

    finally:
        mc.disconnect()


if __name__ == "__main__":
    main()
