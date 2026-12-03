#!/usr/bin/env bash
# Полный дамп состояния VPS в ветку data-dumps.
# Usage на VPS:   bash scripts/dump.sh

set -u

cd "$(dirname "$0")/.."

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

# ── 2. БД через python+sqlite3 (sqlite3 CLI отсутствует в python:slim)
echo "[DUMP] db (via python sqlite3)..."
docker compose exec -T trader python3 <<'PY' > "$DUMP/db/_run.log" 2>&1
import sqlite3, shutil, csv, sys, os
SRC = "/app/db/perp_lab_scalp.db"
OUT = "/app/db/_dump"
os.makedirs(OUT, exist_ok=True)

# Full DB copy via .backup API (safe on open DB)
dst = sqlite3.connect(f"{OUT}/perp_lab_scalp.db")
src = sqlite3.connect(SRC); src.backup(dst); dst.close(); src.close()
print("[DB] backup done")

# CSV exports
src = sqlite3.connect(SRC); src.row_factory = sqlite3.Row; c = src.cursor()
for tbl in ("trades", "state_snapshots", "positions", "signals_history"):
    rows = list(c.execute(f"SELECT * FROM {tbl}"))
    with open(f"{OUT}/{tbl}.csv", "w", newline="") as f:
        w = csv.writer(f)
        if rows:
            w.writerow(rows[0].keys())
            for r in rows: w.writerow([r[k] for k in r.keys()])
    print(f"[CSV] {tbl}: {len(rows)} rows")

# PnL summary
rows = list(c.execute("""
    SELECT symbol, ROUND(SUM(realized_pnl_usd),4) pnl, COUNT(*) trades,
           ROUND(100.0 * SUM(CASE WHEN realized_pnl_usd > 0 THEN 1 ELSE 0 END)/COUNT(*),1) win_rate
    FROM trades WHERE action='close' GROUP BY symbol ORDER BY pnl
"""))
with open(f"{OUT}/pnl_summary.csv", "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(["symbol","pnl","trades","win_rate"])
    for r in rows: w.writerow(list(r))
print(f"[CSV] pnl_summary: {len(rows)} symbols")
PY

# копируем обратно наружу
docker compose cp trader:/app/db/_dump/. "$DUMP/db/" 2>&1 | tail -3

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

# ── 5. Oversize cleanup
echo "[DUMP] oversize check..."
find "$DUMP" -type f -size +95M -print -exec rm {} \; > "$DUMP/_OVERSIZE_REMOVED.txt" 2>&1

# ── 6. Manifest
du -sh "$DUMP"/*      > "$DUMP/_MANIFEST.txt" 2>&1
find "$DUMP" -maxdepth 3 -printf '%P\n' | sort >> "$DUMP/_MANIFEST.txt"

# ── 7. Git — force-add чтобы обойти .gitignore main ветки
echo "[DUMP] git push..."
git add -f "$DUMP"
git commit -m "dump $TS" --allow-empty 2>&1 | tail -3
git push -u origin data-dumps 2>&1 | tail -5

echo ""
echo "===== DUMP COMPLETE ====="
du -sh "$DUMP"
echo "Branch: data-dumps  Path: $DUMP"
