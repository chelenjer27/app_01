#!/usr/bin/env python3
"""
meshcentral_glpi_sync.py
Синхронизация устройств из MeshCentral → GLPI через REST API

Требования:
    pip install requests websocket-client schedule

Использование:
    python meshcentral_glpi_sync.py                  # однократный запуск
    python meshcentral_glpi_sync.py --daemon          # фоновый режим (cron-like)
    python meshcentral_glpi_sync.py --dry-run         # только вывод, без записи в GLPI
"""

import argparse
import json
import logging
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

import requests
import schedule
import websocket

# ---------------------------------------------------------------------------
# Настройки — заполни свои значения или передай через переменные окружения
# ---------------------------------------------------------------------------
import os

MESHCENTRAL_URL    = os.getenv("MC_URL",    "https://mesh.example.com")  # без trailing slash
MESHCENTRAL_USER   = os.getenv("MC_USER",   "admin")
MESHCENTRAL_PASS   = os.getenv("MC_PASS",   "password")
# API-ключ обходит 2FA. Получить: MeshCentral → Мой аккаунт → API Keys → Add
MESHCENTRAL_APIKEY = os.getenv("MC_APIKEY", "")

GLPI_URL          = os.getenv("GLPI_URL",    "https://glpi.example.com")       # без trailing slash
GLPI_APP_TOKEN    = os.getenv("GLPI_APP",    "your_app_token_here")            # API > Application token
GLPI_USER_TOKEN   = os.getenv("GLPI_TOKEN",  "your_user_token_here")           # Мой аккаунт > API токен

SYNC_INTERVAL_MIN = int(os.getenv("SYNC_INTERVAL", "60"))   # интервал в минутах для --daemon
LOG_LEVEL         = os.getenv("LOG_LEVEL", "INFO")

# ---------------------------------------------------------------------------
# Логирование
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL.upper(), logging.INFO),
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("sync.log", encoding="utf-8"),
    ],
)
log = logging.getLogger("mc2glpi")


# ---------------------------------------------------------------------------
# Модели данных
# ---------------------------------------------------------------------------
@dataclass
class Device:
    """Унифицированное представление устройства."""
    mesh_id:      str
    name:         str
    os_name:      str       = ""
    os_version:   str       = ""
    cpu:          str       = ""
    ram_mb:       int       = 0
    disk_gb:      int       = 0
    ip:           str       = ""
    mac:          str       = ""
    manufacturer: str       = ""
    model:        str       = ""
    serial:       str       = ""
    last_seen:    str       = ""
    online:       bool      = False
    software:     list      = field(default_factory=list)  # список {"name": ..., "version": ...}


# ---------------------------------------------------------------------------
# MeshCentral API
# ---------------------------------------------------------------------------
class MeshCentralClient:
    """
    Работает через WebSocket API MeshCentral (/control.ashx).
    Поддерживает два режима авторизации:
      - API-ключ (рекомендуется, обходит 2FA): MC_APIKEY
      - Логин + пароль (только если 2FA отключен): MC_USER + MC_PASS
    """

    def __init__(self, url: str, username: str, password: str, apikey: str = ""):
        self.base_url = url.rstrip("/")
        self.username = username
        self.password = password
        self.apikey   = apikey          # если задан — используется вместо cookie
        self._session_cookie: Optional[str] = None

    # --- Режим 1: API-ключ (заголовок x-meshauth) ---
    def _get_apikey_headers(self) -> dict:
        """Возвращает заголовки для авторизации по API-ключу.
        Формат: base64("username\\napikey")
        """
        import base64
        raw = self.username + "\n" + self.apikey
        encoded = base64.b64encode(raw.encode()).decode()
        return {"x-meshauth": encoded}

    # --- Режим 2: HTTP login (cookie, только без 2FA) ---
    def _login(self) -> str:
        """Логин через HTTP, возвращает session cookie."""
        resp = requests.post(
            f"{self.base_url}/login",
            data={"username": self.username, "password": self.password},
            verify=True,
            timeout=15,
            allow_redirects=False,
        )
        if resp.status_code not in (200, 302):
            raise RuntimeError(f"MeshCentral login failed: HTTP {resp.status_code}")

        cookie = resp.cookies.get("meshcentral.sid") or resp.headers.get("Set-Cookie", "")
        if not cookie:
            raise RuntimeError("MeshCentral: session cookie не получен")

        log.debug("MeshCentral: авторизация по паролю OK")
        return cookie if "meshcentral.sid=" in cookie else f"meshcentral.sid={cookie}"

    # --- WebSocket запрос ---
    def _ws_request(self, payload: dict) -> dict:
        """Отправляет один JSON-запрос через WebSocket, возвращает ответ."""
        ws_url = self.base_url.replace("https://", "wss://").replace("http://", "ws://")
        ws_url += "/control.ashx"

        # Выбираем метод авторизации
        if self.apikey:
            # API-ключ передаётся в заголовке — 2FA не требуется
            headers = self._get_apikey_headers()
            log.debug("MeshCentral WS: авторизация по API-ключу")
        else:
            # Cookie-сессия — логин по паролю
            if not self._session_cookie:
                self._session_cookie = self._login()
            headers = {"Cookie": self._session_cookie}
            log.debug("MeshCentral WS: авторизация по cookie")

        result = {}
        done   = False

        def on_message(ws, message):
            nonlocal result, done
            try:
                data = json.loads(message)
                if data.get("action") == payload.get("action"):
                    result = data
                    done   = True
                    ws.close()
            except json.JSONDecodeError:
                pass

        def on_open(ws):
            ws.send(json.dumps(payload))

        def on_error(ws, error):
            nonlocal done
            log.error("WebSocket ошибка: %s", error)
            done = True
            ws.close()

        ws = websocket.WebSocketApp(
            ws_url,
            header=headers,
            on_open=on_open,
            on_message=on_message,
            on_error=on_error,
        )
        ws.run_forever(ping_interval=10, ping_timeout=5)

        if not result:
            raise RuntimeError(f"MeshCentral WS: нет ответа на action='{payload['action']}'")
        return result

    # --- Получить список всех узлов ---
    def get_devices(self) -> list[Device]:
        log.info("MeshCentral: получение списка устройств...")
        data = self._ws_request({"action": "nodes"})

        devices = []
        for mesh_id, nodes in data.get("nodes", {}).items():
            for node in nodes:
                dev = self._parse_node(node)
                if dev:
                    devices.append(dev)

        log.info("MeshCentral: найдено устройств: %d", len(devices))
        return devices

    # --- Разобрать один узел в Device ---
    def _parse_node(self, node: dict) -> Optional[Device]:
        node_id = node.get("_id", "")
        name    = node.get("name") or node.get("hostname") or node_id
        if not node_id:
            return None

        hw = node.get("hardware", {})
        net_ifaces = node.get("netif", {})
        ip  = ""
        mac = ""

        # Берём первый не-loopback интерфейс
        for iface_name, iface_data in net_ifaces.items():
            if isinstance(iface_data, dict):
                addr = iface_data.get("ipv4") or iface_data.get("addr", "")
                if addr and not addr.startswith("127."):
                    ip  = addr
                    mac = iface_data.get("mac", "")
                    break

        # RAM — MeshCentral отдаёт в байтах
        ram_bytes = hw.get("totalmem", 0)
        ram_mb    = int(ram_bytes / 1024 / 1024) if ram_bytes else 0

        # Диски — суммируем все разделы
        storage = node.get("storage", [])
        disk_gb = 0
        for disk in storage:
            size_bytes = disk.get("size", 0)
            disk_gb   += int(size_bytes / 1024 / 1024 / 1024)

        # ПО
        software = [
            {"name": s.get("name", ""), "version": s.get("version", "")}
            for s in node.get("apps", [])
            if s.get("name")
        ]

        last_seen_ts = node.get("lasttry", 0)
        last_seen    = (
            datetime.utcfromtimestamp(last_seen_ts / 1000).strftime("%Y-%m-%d %H:%M:%S")
            if last_seen_ts else ""
        )

        return Device(
            mesh_id      = node_id,
            name         = name,
            os_name      = hw.get("osname", node.get("osname", "")),
            os_version   = hw.get("osversion", node.get("osversion", "")),
            cpu          = hw.get("cpu", {}).get("name", hw.get("cpu", "")),
            ram_mb       = ram_mb,
            disk_gb      = disk_gb,
            ip           = ip,
            mac          = mac,
            manufacturer = hw.get("manufacturer", ""),
            model        = hw.get("product", hw.get("model", "")),
            serial       = hw.get("serial", ""),
            last_seen    = last_seen,
            online       = node.get("conn", 0) > 0,
            software     = software,
        )


# ---------------------------------------------------------------------------
# GLPI REST API
# ---------------------------------------------------------------------------
class GLPIClient:
    """Тонкая обёртка над GLPI REST API v1."""

    def __init__(self, url: str, app_token: str, user_token: str):
        self.base     = url.rstrip("/") + "/apirest.php"
        self.app_tok  = app_token
        self.user_tok = user_token
        self._session: Optional[str] = None

    def _headers(self, with_session: bool = True) -> dict:
        h = {
            "Content-Type":    "application/json",
            "App-Token":       self.app_tok,
        }
        if with_session and self._session:
            h["Session-Token"] = self._session
        else:
            h["Authorization"] = f"user_token {self.user_tok}"
        return h

    def init_session(self):
        resp = requests.get(
            f"{self.base}/initSession",
            headers=self._headers(with_session=False),
            timeout=15,
        )
        resp.raise_for_status()
        self._session = resp.json()["session_token"]
        log.debug("GLPI: сессия открыта")

    def kill_session(self):
        if self._session:
            requests.get(
                f"{self.base}/killSession",
                headers=self._headers(),
                timeout=10,
            )
            self._session = None
            log.debug("GLPI: сессия закрыта")

    # --- Поиск компьютера по имени ---
    def find_computer_by_name(self, name: str) -> Optional[int]:
        params = {
            "criteria[0][field]":      "1",        # поле name
            "criteria[0][searchtype]": "equals",
            "criteria[0][value]":      name,
            "forcedisplay[0]":         "2",         # вернуть id
        }
        resp = requests.get(
            f"{self.base}/search/Computer",
            headers=self._headers(),
            params=params,
            timeout=15,
        )
        if resp.status_code == 206 or resp.status_code == 200:
            data = resp.json()
            items = data.get("data", [])
            if items:
                return items[0].get("2")  # поле id
        return None

    # --- Поиск по custom-полю (comment = mesh_id) ---
    def find_by_mesh_id(self, mesh_id: str) -> Optional[int]:
        """Ищем по полю comment, куда пишем mesh_id как внешний ключ."""
        params = {
            "criteria[0][field]":      "70",        # comment
            "criteria[0][searchtype]": "contains",
            "criteria[0][value]":      f"mesh_id:{mesh_id}",
            "forcedisplay[0]":         "2",
        }
        resp = requests.get(
            f"{self.base}/search/Computer",
            headers=self._headers(),
            params=params,
            timeout=15,
        )
        if resp.status_code in (200, 206):
            items = resp.json().get("data", [])
            if items:
                return items[0].get("2")
        return None

    # --- Получить все ОС из GLPI (справочник) ---
    def get_or_create_os(self, os_name: str) -> Optional[int]:
        return self._get_or_create_item("OperatingSystem", os_name)

    def get_or_create_manufacturer(self, name: str) -> Optional[int]:
        return self._get_or_create_item("Manufacturer", name)

    def get_or_create_model(self, name: str, manufacturer_id: Optional[int] = None) -> Optional[int]:
        item_id = self._get_or_create_item("ComputerModel", name)
        return item_id

    def _get_or_create_item(self, itemtype: str, name: str) -> Optional[int]:
        if not name:
            return None

        # Ищем
        resp = requests.get(
            f"{self.base}/{itemtype}",
            headers=self._headers(),
            params={"searchText[name]": name, "range": "0-1"},
            timeout=15,
        )
        if resp.status_code == 200:
            items = resp.json()
            if items:
                return items[0]["id"]

        # Создаём
        resp = requests.post(
            f"{self.base}/{itemtype}",
            headers=self._headers(),
            json={"input": {"name": name}},
            timeout=15,
        )
        if resp.status_code == 201:
            return resp.json().get("id")
        log.warning("GLPI: не удалось создать %s '%s': %s", itemtype, name, resp.text)
        return None

    # --- Создать компьютер ---
    def create_computer(self, payload: dict) -> Optional[int]:
        resp = requests.post(
            f"{self.base}/Computer",
            headers=self._headers(),
            json={"input": payload},
            timeout=15,
        )
        if resp.status_code == 201:
            return resp.json().get("id")
        log.error("GLPI create_computer: %s — %s", resp.status_code, resp.text)
        return None

    # --- Обновить компьютер ---
    def update_computer(self, glpi_id: int, payload: dict) -> bool:
        resp = requests.put(
            f"{self.base}/Computer/{glpi_id}",
            headers=self._headers(),
            json={"input": payload},
            timeout=15,
        )
        return resp.status_code == 200

    # --- Добавить/обновить NetworkPort ---
    def upsert_network_port(self, computer_id: int, mac: str, ip: str):
        if not (mac or ip):
            return

        # Ищем существующий порт
        resp = requests.get(
            f"{self.base}/NetworkPort",
            headers=self._headers(),
            params={
                "searchText[items_id]": computer_id,
                "searchText[itemtype]": "Computer",
                "range": "0-10",
            },
            timeout=15,
        )
        existing_id = None
        if resp.status_code == 200 and resp.json():
            existing_id = resp.json()[0]["id"]

        port_payload = {
            "itemtype": "Computer",
            "items_id": computer_id,
            "name":     "eth0",
            "mac":      mac,
        }

        if existing_id:
            requests.put(
                f"{self.base}/NetworkPort/{existing_id}",
                headers=self._headers(),
                json={"input": port_payload},
                timeout=15,
            )
        else:
            created = requests.post(
                f"{self.base}/NetworkPort",
                headers=self._headers(),
                json={"input": port_payload},
                timeout=15,
            )
            if created.status_code == 201 and ip:
                port_id = created.json().get("id")
                # Привязываем IP
                requests.post(
                    f"{self.base}/NetworkName",
                    headers=self._headers(),
                    json={"input": {
                        "itemtype":       "NetworkPort",
                        "items_id":       port_id,
                        "name":           ip,
                    }},
                    timeout=15,
                )

    # --- Добавить ПО к компьютеру ---
    def sync_software(self, computer_id: int, software_list: list):
        for sw in software_list[:50]:   # GLPI медленный — ограничиваем
            name    = sw.get("name", "").strip()
            version = sw.get("version", "").strip()
            if not name:
                continue

            # Найти/создать Software
            sw_id = self._get_or_create_item("Software", name)
            if not sw_id:
                continue

            # SoftwareVersion
            ver_resp = requests.get(
                f"{self.base}/SoftwareVersion",
                headers=self._headers(),
                params={
                    "searchText[softwares_id]": sw_id,
                    "searchText[name]": version or "unknown",
                    "range": "0-1",
                },
                timeout=15,
            )
            ver_id = None
            if ver_resp.status_code == 200 and ver_resp.json():
                ver_id = ver_resp.json()[0]["id"]
            else:
                ver_cr = requests.post(
                    f"{self.base}/SoftwareVersion",
                    headers=self._headers(),
                    json={"input": {"softwares_id": sw_id, "name": version or "unknown"}},
                    timeout=15,
                )
                if ver_cr.status_code == 201:
                    ver_id = ver_cr.json().get("id")

            if not ver_id:
                continue

            # Item_SoftwareVersion — связь компьютер ↔ версия ПО
            requests.post(
                f"{self.base}/Item_SoftwareVersion",
                headers=self._headers(),
                json={"input": {
                    "itemtype":           "Computer",
                    "items_id":           computer_id,
                    "softwareversions_id": ver_id,
                }},
                timeout=15,
            )


# ---------------------------------------------------------------------------
# Сборка payload для GLPI из Device
# ---------------------------------------------------------------------------
def build_glpi_payload(dev: Device, glpi: GLPIClient) -> dict:
    os_id           = glpi.get_or_create_os(dev.os_name)          if dev.os_name      else None
    manufacturer_id = glpi.get_or_create_manufacturer(dev.manufacturer) if dev.manufacturer else None
    model_id        = glpi.get_or_create_model(dev.model, manufacturer_id) if dev.model else None

    comment = f"mesh_id:{dev.mesh_id}"
    if dev.last_seen:
        comment += f" | last_seen:{dev.last_seen}"

    payload = {
        "name":                dev.name,
        "comment":             comment,
        "states_id":           1,      # 1 = в эксплуатации (настрой под свою GLPI)
        "is_dynamic":          1,
    }

    if os_id:
        payload["operatingsystems_id"] = os_id
        if dev.os_version:
            payload["operatingsystemversions_id"] = glpi._get_or_create_item(
                "OperatingSystemVersion", dev.os_version
            )

    if manufacturer_id:
        payload["manufacturers_id"] = manufacturer_id

    if model_id:
        payload["computermodels_id"] = model_id

    if dev.serial:
        payload["serial"] = dev.serial

    if dev.ram_mb:
        payload["ram"] = dev.ram_mb

    return payload


# ---------------------------------------------------------------------------
# Основная логика синхронизации
# ---------------------------------------------------------------------------
def sync_once(dry_run: bool = False):
    log.info("=" * 60)
    log.info("Начало синхронизации  dry_run=%s", dry_run)
    log.info("=" * 60)

    # --- 1. Получить устройства из MeshCentral ---
    try:
        mc = MeshCentralClient(
            MESHCENTRAL_URL, MESHCENTRAL_USER, MESHCENTRAL_PASS,
            apikey=MESHCENTRAL_APIKEY,
        )
        devices = mc.get_devices()
    except Exception as exc:
        log.error("Ошибка получения данных из MeshCentral: %s", exc)
        return

    if not devices:
        log.warning("MeshCentral вернул 0 устройств — прерываем")
        return

    # --- 2. Открыть сессию GLPI ---
    glpi = GLPIClient(GLPI_URL, GLPI_APP_TOKEN, GLPI_USER_TOKEN)
    if not dry_run:
        try:
            glpi.init_session()
        except Exception as exc:
            log.error("Ошибка подключения к GLPI: %s", exc)
            return

    stats = {"created": 0, "updated": 0, "skipped": 0, "errors": 0}

    try:
        for dev in devices:
            log.debug("Обработка: %s (%s)", dev.name, dev.mesh_id)

            if dry_run:
                log.info("[DRY-RUN] %s | OS:%s | IP:%s | RAM:%dMB | Serial:%s",
                         dev.name, dev.os_name, dev.ip, dev.ram_mb, dev.serial)
                stats["skipped"] += 1
                continue

            try:
                # Ищем сначала по mesh_id, потом по имени
                glpi_id = glpi.find_by_mesh_id(dev.mesh_id)
                if not glpi_id:
                    glpi_id = glpi.find_computer_by_name(dev.name)

                payload = build_glpi_payload(dev, glpi)

                if glpi_id:
                    # Обновление
                    ok = glpi.update_computer(glpi_id, payload)
                    if ok:
                        log.info("Обновлён: %-30s (GLPI id=%d)", dev.name, glpi_id)
                        stats["updated"] += 1
                    else:
                        log.warning("Не удалось обновить: %s", dev.name)
                        stats["errors"] += 1
                else:
                    # Создание
                    glpi_id = glpi.create_computer(payload)
                    if glpi_id:
                        log.info("Создан:   %-30s (GLPI id=%d)", dev.name, glpi_id)
                        stats["created"] += 1
                    else:
                        log.error("Не создан: %s", dev.name)
                        stats["errors"] += 1
                        continue

                if glpi_id:
                    # Сетевой порт + IP
                    glpi.upsert_network_port(glpi_id, dev.mac, dev.ip)
                    # ПО
                    if dev.software:
                        glpi.sync_software(glpi_id, dev.software)

            except Exception as exc:
                log.error("Ошибка при обработке %s: %s", dev.name, exc)
                stats["errors"] += 1

    finally:
        if not dry_run:
            glpi.kill_session()

    log.info(
        "Готово. Создано: %d | Обновлено: %d | Ошибок: %d",
        stats["created"], stats["updated"], stats["errors"],
    )


# ---------------------------------------------------------------------------
# Точка входа
# ---------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(description="MeshCentral → GLPI синхронизация")
    parser.add_argument("--daemon",   action="store_true", help="Запускать по расписанию")
    parser.add_argument("--dry-run",  action="store_true", help="Только вывод, без записи")
    parser.add_argument("--interval", type=int, default=SYNC_INTERVAL_MIN,
                        help=f"Интервал в минутах (default: {SYNC_INTERVAL_MIN})")
    args = parser.parse_args()

    if args.daemon:
        log.info("Daemon-режим: каждые %d минут", args.interval)
        sync_once(dry_run=args.dry_run)                          # первый запуск сразу
        schedule.every(args.interval).minutes.do(sync_once, dry_run=args.dry_run)
        while True:
            schedule.run_pending()
            time.sleep(30)
    else:
        sync_once(dry_run=args.dry_run)


if __name__ == "__main__":
    main()
