#!/usr/bin/env bash
# 운영 기록(SQLite)을 안전하게 복사해 내려받을 수 있게 만든다:  bash ops_db.sh
# 서비스가 쓰는 중에도 깨지지 않게 sqlite backup API로 스냅샷을 뜬다.
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p backups
TS=$(date +%Y%m%d_%H%M%S)
docker compose exec -T app python -c "
import sqlite3
src = sqlite3.connect('/data/ops.db'); dst = sqlite3.connect('/data/snapshot.db')
src.backup(dst); dst.close(); src.close()
"
docker compose cp app:/data/snapshot.db "backups/ops_${TS}.db"
docker compose exec -T app rm -f /data/snapshot.db
echo "✅ backups/ops_${TS}.db"
echo "   내 PC에서:  scp -i <키.pem> ubuntu@<서버IP>:$(pwd)/backups/ops_${TS}.db ."
