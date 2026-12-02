# Deploy — перенос perp_lab на VPS

## Что в составе

- `Dockerfile` — Python 3.12 + все deps, копия src/ + research/ + scripts/ + config/
- `docker-compose.yml` — 3 сервиса: trader (paper mode + web :8787), collector (tick data), backup (каждые 6ч tar.gz)
- `deploy/install.sh` — one-shot инсталлятор

## Минимальные требования VPS

- Linux (Ubuntu 22.04+ / Debian 12+)
- 2 CPU / 4 GB RAM
- 50 GB диска (≈3 месяца tick-data)
- Порт 8787 открыт если нужен внешний доступ к web UI

## Процесс деплоя

**Вариант A — git clone (рекомендую):**

```bash
# на VPS:
git clone <your_repo_url> ~/perp_lab
cd ~/perp_lab
bash deploy/install.sh
```

**Вариант B — rsync с локальной машины:**

```bash
# локально:
rsync -avz --exclude='.venv' --exclude='__pycache__' --exclude='*.db*' \
      --exclude='research/data/ticks' --exclude='logs' --exclude='backups' \
      ~/perp_lab/ user@vps:~/perp_lab/

# на VPS:
cd ~/perp_lab
bash deploy/install.sh
```

**Что скрипт делает:**
1. Ставит docker + docker-compose если нет
2. Копирует `.env.example` → `.env` (там заполнишь Telegram токены если нужны)
3. Создаёт runtime директории (logs/, research/data/ticks/, backups/)
4. `docker compose build` — собирает image
5. `docker compose up -d` — поднимает trader + collector + backup
6. Показывает web URL и shortcut-команды

## Перенос накопленных данных

Если локально уже собрал tick-data за несколько часов и хочешь их перенести:

```bash
# локально (остановить collector сначала):
tar -czf ticks_$(date +%Y%m%d).tar.gz research/data/ticks/ perp_lab_scalp.db

scp ticks_*.tar.gz user@vps:~/perp_lab/

# на VPS (остановить контейнеры):
docker compose down
cd ~/perp_lab
tar -xzf ticks_*.tar.gz
docker compose up -d
```

## Использование после деплоя

```bash
# live логи
docker compose logs -f trader
docker compose logs -f collector

# рестарт одного сервиса (напр. после правки config/scalp.yaml)
docker compose restart trader

# полная остановка
docker compose down

# снова запустить
docker compose up -d

# что собралось в backups/
ls -lah backups/
```

## Open Web UI

- Локально на VPS: `http://127.0.0.1:8787`
- Извне: `http://IP_VPS:8787`

Если VPS смотрит в интернет — я рекомендую:
- либо SSH-tunnel: `ssh -L 8787:localhost:8787 user@vps` и открывать http://localhost:8787 локально
- либо настроить reverse proxy Caddy/nginx с basic auth (это следующая задача, если нужно)

## Backup

`backups/snapshot_YYYYMMDD_HHMMSS.tar.gz` создаётся каждые 6 часов,
хранится 7 дней. Если VPS упадёт — восстановишь из последнего snapshot.

## Что НЕ переносится на VPS

- `.venv/` — на VPS не нужен, всё в docker
- `__pycache__/` — пересоберётся
- `*.db-wal`, `*.db-shm` — SQLite локальные файлы
- `config_history/` — опционально, можно оставить

Эти исключения уже в `.gitignore` и в `rsync --exclude` выше.
