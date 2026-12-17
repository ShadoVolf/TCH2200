# Эксплуатация: общая сеть, автозапуск, обслуживание

## Работа в общей сети (LAN)

* сервер слушает `web_host` (`0.0.0.0` — все интерфейсы), порт `web_port`
  (по умолчанию 8000); адрес LAN печатается при старте и уходит в `app_log`;
* откройте порт в брандмауэре:

```powershell
# Windows (администратор)
netsh advfirewall firewall add rule name="TCH2200 web" dir=in action=allow protocol=TCP localport=8000
```

```bash
# Linux (firewalld)
firewall-cmd --permanent --add-port=8000/tcp && firewall-cmd --reload
```

* пользователи заходят с любой машины сети: `http://<IP-станции>:8000/`;
* доступ ограничен ролями (Администратор/Оператор ПСИ); сеть считается
  доверенной — при необходимости изолируйте станцию сегментом/списками
  доступа на маршрутизаторе;
* MySQL и почтовый сервер должны быть доступны станции по сети (их порты
  открывать наружу не нужно — только станции).

## Режимы работы

| Режим | Команда | Что делает |
|-------|---------|-----------|
| Веб + синхронизация + очистка (основной) | `python webapp.py` | всё в одном процессе |
| Только веб | `python webapp.py --no-sync` | просмотр без записи (очистка недоступна из UI) |
| Только консольная синхронизация | `python To_msql.py` | без веб-интерфейса |

> Один экземпляр синхронизации на каталог данных. `webapp.py` и `To_msql.py`
> одновременно не запускать.

### Сборка Windows EXE (один файл)

Сборку выполняйте на Windows из корня репозитория:

```powershell
py -m pip install -r requirements.txt pyinstaller
py -m PyInstaller --clean --noconfirm to_mysql_web.spec
```

Готовый `dist\to_mysql_web.exe` запускает веб-интерфейс с фоновой
синхронизацией и оставляет консоль открытой для журналов. Держите
`settings.cfg` и рабочие файлы рядом с EXE и запускайте его из этого
каталога: настройки не встраиваются в бинарный файл. Шаблоны и `static`
включены в сборку. Чтобы создать GitHub-релиз с EXE, запустите workflow
**Windows one-file release** из этой ветки с тегом вида `v1.0.0`.

Файлы программы желательно держать на локальном диске станции
(`C:\TCH2200`), а каталог данных `RunFileDirectory` — как настроено ПО станка.

## Автозапуск как службы

### Windows — Task Scheduler (просто)

Планировщик заданий → «Создать задачу»: триггер «При запуске системы»,
действие: `python.exe` с аргументами `webapp.py`, «Рабочая папка» —
каталог проекта (важно: там лежат `settings.cfg` и `sync_state.json`),
«Выполнять вне зависимости от входа пользователя».

### Windows — NSSM (устойчивая служба)

```bat
nssm install TCH2200 "C:\Python312\python.exe" "webapp.py"
nssm set TCH2200 AppDirectory C:\TCH2200
nssm set TCH2200 AppStdout C:\TCH2200\logs\service.log
nssm set TCH2200 AppStderr C:\TCH2200\logs\service.err.log
nssm set TCH2200 AppExit Default Restart
nssm start TCH2200
```

### Linux — systemd

```ini
# /etc/systemd/system/tch2200.service
[Unit]
Description=TCH2200 sync + web
After=network.target mysql.service

[Service]
WorkingDirectory=/opt/TCH2200
ExecStart=/usr/bin/python3 webapp.py
Restart=on-failure
RestartSec=5
User=tch2200

[Install]
WantedBy=multi-user.target
```

```bash
systemctl daemon-reload && systemctl enable --now tch2200
journalctl -u tch2200 -f      # консольный лог службы
```

## Обновление

1. Остановите службу (`nssm stop TCH2200` / `systemctl stop tch2200`).
2. Заберите новую версию ветки (`git pull`), при необходимости
   `pip install -r requirements.txt`.
3. Запустите службу; новые ключи `settings.cfg` и таблицы MySQL создадутся
   автоматически. `sync_state.json` совместим между версиями.

## Обслуживание

* **Логи**: консоль/файл службы — рабочие события; MySQL `sync_log` —
  история циклов (страница «Журнал»); почта `app_*` — дистанционный
  контроль. Все три независимы.
* **Резервное копирование**: достаточно бэкапить базу MySQL — там все
  данные. `sync_state.json` при потере восстанавливается простым
  переразбором файлов (первый цикл будет медленным); каталог станка
  бэкапить не требуется (данные старше 15 дней удаляются очисткой).
* **Проверка очистки**: страница «Обзор» → строка «Очистка SQLite»;
  ручной прогон — `python tools/cleanup_now.py`.
* **Свободное место**: `cleanup_vacuum=1` на время остановки ПО станка
  или `python tools/cleanup_now.py --vacuum --yes`.

## Часовой пояс и время

Порог очистки и метки измерений — локальное время станции. Держите часы
станции точными (NTP): смещённые часы сдвигают границу «15 дней» и
фильтры дат в веб-интерфейсе.
