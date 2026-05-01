# GLPI Sync — Инструкция по развёртыванию
## Сервер: VM MeshCentral (10.10.16.2)

---

## Окружение

| Роль            | IP             | Адрес                          |
|-----------------|----------------|--------------------------------|
| GLPI (Docker)   | 10.10.16.3:8080| https://glpi.amk-group.org     |
| MeshCentral     | 10.10.16.2:443 | https://helpdesk.amk-group.org |
| Nginx (proxy)   | —              | https://glpi.amk-group.org     |

Скрипты запускаются **на VM MeshCentral (10.10.16.2)**.
GLPI API вызывается напрямую по `http://10.10.16.3:8080` — минуя Nginx.

---

## Структура архива

```
glpi-sync/
├── setup.sh                  ← автоустановка (запускать первым)
├── meshcentral_glpi_sync.py  ← синхронизация MeshCentral → GLPI
├── glpi_agent_deploy.py      ← деплой GLPI Agent на Windows
├── Install-GLPIAgent.ps1     ← PowerShell-скрипт (не трогать)
├── glpi-sync.service         ← systemd unit
├── .env                      ← конфигурация (заполнить перед запуском)
└── README.md                 ← этот файл
```

---

## Шаг 1 — Получить API-токены GLPI

Перед запуском нужны два токена из веб-интерфейса GLPI.

**App Token:**
```
Настройки → Общие → API → включить REST API → скопировать «Токен приложения»
```

**User Token:**
```
Мой аккаунт → Удалённый доступ API → «Токен API» (или сгенерировать)
```

---

## Шаг 2 — Заполнить .env

Открой файл `.env` и замени все значения `ЗАМЕНИ_НА_...`:

```bash
nano /opt/glpi-sync/.env   # после установки
# или прямо в архиве перед запуском setup.sh
```

Обязательные поля:

| Поле        | Значение                        |
|-------------|---------------------------------|
| MC_USER     | логин администратора MeshCentral|
| MC_PASS     | пароль                          |
| GLPI_APP    | App Token из шага 1             |
| GLPI_TOKEN  | User Token из шага 1            |

Остальные поля уже заполнены правильными IP-адресами.

---

## Шаг 3 — Запустить установку

```bash
# Распаковать архив
tar -xzf glpi-sync.tar.gz
cd glpi-sync

# Запустить автоустановку
sudo bash setup.sh
```

Скрипт выполнит:
- установку Python-зависимостей
- создание системного пользователя `glpisync`
- копирование файлов в `/opt/glpi-sync`
- регистрацию systemd-сервиса
- проверку связности с GLPI

---

## Шаг 4 — Тест перед запуском

```bash
cd /opt/glpi-sync

# Проверить связность с GLPI
curl -s -o /dev/null -w "HTTP: %{http_code}\n" http://10.10.16.3:8080/apirest.php
# Ожидаем: HTTP: 200

# Тест синхронизации (без записи в GLPI)
python3 meshcentral_glpi_sync.py --dry-run

# Тест деплоя агентов (без установки на машины)
python3 glpi_agent_deploy.py --dry-run
```

---

## Шаг 5 — Запуск

```bash
# Запустить синхронизацию как службу
sudo systemctl start glpi-sync

# Проверить статус
sudo systemctl status glpi-sync

# Следить за логами в реальном времени
sudo journalctl -u glpi-sync -f
```

---

## Управление деплоем агентов

Деплой запускается вручную или по расписанию отдельно от синхронизации.

```bash
cd /opt/glpi-sync

# Посмотреть все Windows-устройства онлайн
python3 glpi_agent_deploy.py --dry-run

# Задеплоить на все онлайн Windows-машины
python3 glpi_agent_deploy.py

# Только конкретный хост
python3 glpi_agent_deploy.py --node "PC-BUHGALT"

# Переустановить даже если агент уже есть
python3 glpi_agent_deploy.py --force

# Самоподписной сертификат на MeshCentral
python3 glpi_agent_deploy.py --no-verify
```

Добавить деплой в cron (каждую ночь в 02:00):
```bash
sudo crontab -e
# Добавить строку:
0 2 * * * cd /opt/glpi-sync && python3 glpi_agent_deploy.py >> /var/log/glpi-deploy.log 2>&1
```

---

## Полезные команды

```bash
# Статус службы синхронизации
systemctl status glpi-sync

# Перезапустить после изменения .env
systemctl restart glpi-sync

# Логи за последний час
journalctl -u glpi-sync --since "1 hour ago"

# Принудительная синхронизация прямо сейчас
cd /opt/glpi-sync && python3 meshcentral_glpi_sync.py

# Файл логов деплоя
cat /opt/glpi-sync/deploy.log
tail -f /var/log/glpi-deploy.log
```

---

## Что делает каждый скрипт

### meshcentral_glpi_sync.py
- Подключается к MeshCentral WebSocket API (`wss://10.10.16.2`)
- Получает список всех устройств с железом, ОС, IP, MAC, ПО
- Создаёт или обновляет записи в GLPI через REST API
- Идентифицирует устройства по `mesh_id` в поле «Комментарий»
- Работает в фоне, повторяет синхронизацию каждые `SYNC_INTERVAL` минут

### glpi_agent_deploy.py
- Получает список онлайн Windows-устройств из MeshCentral
- Проверяет, установлен ли GLPI Agent (через реестр Windows)
- На машины без агента отправляет PowerShell-скрипт установки
- Скрипт выполняется под SYSTEM через MeshCentral RunCommand
- Формирует JSON-отчёт о результатах деплоя

### Install-GLPIAgent.ps1
- Выполняется на каждой Windows-машине удалённо
- Скачивает MSI с `DOWNLOAD_BASE`
- Тихая установка через `msiexec /qn`
- Настраивает агент на сервер `GLPI_URL`
- Запускает первый инвентарь принудительно

---

## Устранение проблем

**GLPI не отвечает:**
```bash
curl -v http://10.10.16.3:8080/apirest.php
# Проверь, что контейнер запущен на VM GLPI:
# docker ps | grep glpi
```

**MeshCentral WebSocket ошибка SSL:**
```bash
python3 glpi_agent_deploy.py --no-verify
# И в meshcentral_glpi_sync.py добавь verify_ssl=False
```

**Агент не скачивается на Windows:**
- Проверь доступность `DOWNLOAD_BASE` с Windows-машины
- Альтернатива: положи MSI на любой внутренний веб-сервер
- Прямой URL GitHub: `https://github.com/glpi-project/glpi-agent/releases/download/1.9/GLPI-Agent-1.9-x64.msi`

**Дубликаты устройств в GLPI:**
- Скрипт ищет по `mesh_id` в поле Комментарий
- Если устройство создано вручную — добавь `mesh_id:node//...` в его Комментарий
