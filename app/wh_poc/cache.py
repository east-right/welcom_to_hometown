"""요청 간 공유 캐시 (SQLite).

질의와 무관한 외부 I/O 결과만 캐시한다.
  - scrape: 블로그 본문 크롤 결과 (URL → 본문). 같은 가게를 다시 찾을 때 가장 큰 구간을 건너뛴다.
  - daum:   카카오(다음) 블로그 검색 결과 ((검색어, 정렬) → 글 목록).
요약(LLM)은 사용자 질의(user_query)가 프롬프트에 들어가 결과가 질의마다 달라지므로 캐시하지 않는다.

  WH_CACHE=0            캐시 끄기 (개선 전후 비교 측정용)
  WH_CACHE_DB           캐시 파일 경로 (기본 ./cache.db, Docker에선 /data/cache.db 볼륨)
  WH_CACHE_TTL_SCRAPE_H 본문 캐시 유효 시간 (기본 168시간 = 7일)
  WH_CACHE_TTL_SEARCH_H 검색 캐시 유효 시간 (기본 24시간 — 새 글이 올라오므로 짧게)
"""

import json
import os
import sqlite3
import threading
import time
from pathlib import Path

ENABLED = os.getenv("WH_CACHE", "1") != "0"
DB_PATH = Path(os.getenv("WH_CACHE_DB", "./cache.db"))
TTL = {
    "scrape": float(os.getenv("WH_CACHE_TTL_SCRAPE_H", "168")) * 3600,
    "daum": float(os.getenv("WH_CACHE_TTL_SEARCH_H", "24")) * 3600,
}

_lock = threading.Lock()
_db: sqlite3.Connection | None = None
stats = {"hit": {"scrape": 0, "daum": 0}, "miss": {"scrape": 0, "daum": 0}}


def _conn() -> sqlite3.Connection:
    global _db
    if _db is None:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        _db = sqlite3.connect(DB_PATH, check_same_thread=False)
        _db.execute("PRAGMA journal_mode=WAL")
        _db.execute(
            "CREATE TABLE IF NOT EXISTS kv (ns TEXT, k TEXT, v TEXT, ts REAL, PRIMARY KEY (ns, k))"
        )
    return _db


def get(ns: str, key: str):
    """유효한 값이 있으면 반환, 없거나 만료됐으면 None."""
    if not ENABLED:
        return None
    with _lock:
        row = _conn().execute("SELECT v, ts FROM kv WHERE ns=? AND k=?", (ns, key)).fetchone()
    if row and time.time() - row[1] < TTL.get(ns, 3600):
        stats["hit"][ns] = stats["hit"].get(ns, 0) + 1
        return json.loads(row[0])
    stats["miss"][ns] = stats["miss"].get(ns, 0) + 1
    return None


def put(ns: str, key: str, value) -> None:
    if not ENABLED:
        return
    with _lock:
        _conn().execute(
            "INSERT OR REPLACE INTO kv (ns, k, v, ts) VALUES (?,?,?,?)",
            (ns, key, json.dumps(value, ensure_ascii=False), time.time()),
        )
        _conn().commit()


def summary() -> dict:
    """/healthz용: 켜짐 여부, 적중률, 저장 건수."""
    out = {"enabled": ENABLED}
    for ns in ("scrape", "daum"):
        h, m = stats["hit"].get(ns, 0), stats["miss"].get(ns, 0)
        out[ns] = {"hit": h, "miss": m, "hit_rate": round(h / (h + m), 3) if h + m else 0.0}
    if ENABLED:
        with _lock:
            out["rows"] = dict(_conn().execute("SELECT ns, COUNT(*) FROM kv GROUP BY ns").fetchall())
    return out
