#!/usr/bin/env bash
# Полный дамп состояния VPS в ветку data-dumps.
# Usage на VPS:   bash scripts/dump.sh

set -u  # не -e чтобы не падать на пустых БД

cd "$(dirname "$0")/.."

# ── git: отдельная ветка для дампов
git fetch origin data-dumps 2>/dev/null && git checkout data-dumps 2>/dev/null \
    || git checkout --orphan data-dumps 2>/dev/null \
    || git checkout data-dumps

TS=$(date -u +%Y%m%d_%H%M%S)
DUMP="dumps/$TS"
mkdir -p "$DUMP"/{logs,db,parquet,sys}

echo "[DUMP] directory: $DUMP"

# ── 1. Логи всех контейнеров
echo "[DUMP] docker logs..."
docker compose logs --no-color trader    > "$DUMP/logs/trader.log"    2>&1
docker compose logs --no-color collector > "$DUMP/logs/collector.log" 2>&1
docker compose logs --no-color backup    > "$DUMP/logs/backup.log"    2>&1

# ── 2. БД + CSV экспорты
echo "[DUMP] db..."
docker compose exec -T trader sh -c \
    'sqlite3 /app/db/perp_lab_scalp.db ".backup /tmp/dump.db" && cat /tmp/dump.db' \
    > "$DUMP/db/perp_lab_scalp.db" 2>/dev/null

for TBL in trades state_snapshots positions signals_history; do
    docker compose exec -T trader sqlite3 -header -csv /app/db/perp_lab_scalp.db \
        "SELECT * FROM $TBL ORDER BY rowid" > "$DUMP/db/${TBL}.csv" 2>/dev/null
done

docker compose exec -T trader sqlite3 -header -csv /app/db/perp_lab_scalp.db \
    "SELECT symbol, round(sum(realized_pnl_usd),4) pnl, count(*) trades,
            round(100.0*sum(case when realized_pnl_usd>0 then 1 else 0 end)/count(*),1) win_rate
     FROM trades WHERE action='close' GROUP BY symbol" \
    > "$DUMP/db/pnl_summary.csv" 2>/dev/null

# ── 3. Parquet
echo "[DUMP] parquet..."
docker compose cp collector:/app/research/data/ticks "$DUMP/parquet/" 2>&1 | tail -3
ls -la "$DUMP/parquet/ticks/" > "$DUMP/parquet/_FILES.txt" 2>&1
du -sh "$DUMP/parquet/ticks/" >> "$DUMP/parquet/_FILES.txt" 2>&1

# ── 4. Системная инфа
echo "[DUMP] sys..."
docker compose ps                         > "$DUMP/sys/compose_ps.txt" 2>&1
docker stats --no-stream                   > "$DUMP/sys/docker_stats.txt" 2>&1
df -h                                      > "$DUMP/sys/disk.txt" 2>&1
free -h                                    > "$DUMP/sys/mem.txt" 2>&1
uptime                                     > "$DUMP/sys/uptime.txt" 2>&1
docker compose config                      > "$DUMP/sys/compose_config.yml" 2>&1
cat .env 2>/dev/null | sed 's/=.*/=***REDACTED***/' > "$DUMP/sys/env_sanitized.txt" 2>&1

# ── 5. Файлы >95MB чистим
echo "[DUMP] oversize check..."
find "$DUMP" -type f -size +95M -print -exec rm {} \; > "$DUMP/_OVERSIZE_REMOVED.txt" 2>&1

# ── 6. Manifest
du -sh "$DUMP"/*      > "$DUMP/_MANIFEST.txt" 2>&1
find "$DUMP" -maxdepth 3 -printf '%P\n' | sort >> "$DUMP/_MANIFEST.txt"

# ── 7. Git push
echo "[DUMP] git push..."
git add dumps/
git commit -m "dump $TS" --allow-empty 2>&1 | tail -3
git push -u origin data-dumps 2>&1 | tail -5

echo ""
echo "===== DUMP COMPLETE ====="
du -sh "$DUMP"
echo "Branch: data-dumps  Path: $DUMP"
