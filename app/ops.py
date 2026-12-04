"""운영 계층 — 턴별 지표 기록, 피드백, 런타임 상태.

공개 베타로 띄워 실제 사용자와 부하 테스트를 받기 위한 최소 장치다.
엔진(wh_poc)은 건드리지 않고, 턴이 끝날 때 Tracer가 남긴 기록을 읽어 저장한다.

저장은 두 갈래로 한다.
  - DB: WH_OPS_DB_URL(Supabase 등 Postgres)이 있으면 Postgres, 없으면 로컬 SQLite.
    Cloud Run 컨테이너는 재시작되면 디스크가 사라지므로 배포 환경에선 Postgres를 쓴다.
  - stdout JSON 한 줄: Cloud Run이 Cloud Logging으로 보존한다(DB 장애 시 백업 기록).
"""

import json
import os
import sqlite3
import threading
import time
from pathlib import Path

DB_URL = os.getenv("WH_OPS_DB_URL", "")             # 예: Supabase의 Postgres 연결 주소
DB_PATH = Path(os.getenv("WH_OPS_DB", "./ops.db"))  # DB_URL이 없을 때(로컬)만 사용
STARTED_AT = time.time()

_lock = threading.Lock()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS turns (
    id           {pk},
    ts           DOUBLE PRECISION,
    session_id   TEXT,
    visitor_id   TEXT,              -- 브라우저 localStorage 식별자 (재방문 측정)
    source       TEXT,              -- user | loadtest (헤더 X-WH-Source로 구분)
    channel      TEXT,              -- ws | http
    turn         INTEGER,
    query        TEXT,
    status       TEXT,              -- ok | timeout | error
    error        TEXT,
    kind         TEXT,              -- recommendation | chat | ...
    places       INTEGER,
    elapsed      DOUBLE PRECISION,  -- 턴 전체 (서버 기준)
    first_status DOUBLE PRECISION,  -- 첫 진행 표시까지 걸린 시간 (체감 대기)
    inflight     INTEGER,           -- 이 턴이 시작될 때 이미 처리 중이던 턴 수 (동접)
    llm_sec      DOUBLE PRECISION,
    tool_sec     DOUBLE PRECISION,
    llm_calls    INTEGER,
    tool_calls   INTEGER,
    tokens_in    INTEGER,
    tokens_out   INTEGER,
    breakdown    TEXT               -- 툴 내부 외부 I/O 카테고리별 초 (llm/naver/scrape/embed/kakao)
);
CREATE TABLE IF NOT EXISTS feedback (
    id          {pk},
    ts          DOUBLE PRECISION,
    session_id  TEXT,
    visitor_id  TEXT,
    turn        INTEGER,
    place       TEXT,
    value       INTEGER             -- +1 / -1
);
CREATE TABLE IF NOT EXISTS events (
    id          {pk},
    ts          DOUBLE PRECISION,
    session_id  TEXT,
    visitor_id  TEXT,
    type        TEXT,               -- place_click | blocked:<사유>
    turn        INTEGER,
    place       TEXT
);
CREATE INDEX IF NOT EXISTS turns_ts ON turns (ts);
"""


class _Store:
    """SQLite / Postgres 공통 최소 인터페이스. 쿼리는 ? 자리표시자로 쓴다."""

    def __init__(self):
        self.pg = bool(DB_URL)
        self._open()

    def _open(self):
        if self.pg:
            import psycopg  # requirements: psycopg[binary]
            self.db = psycopg.connect(DB_URL, autocommit=True)
            with self.db.cursor() as cur:
                cur.execute(_SCHEMA.format(pk="BIGSERIAL PRIMARY KEY"))
        else:
            self.db = sqlite3.connect(DB_PATH, check_same_thread=False)
            self.db.executescript(_SCHEMA.format(pk="INTEGER PRIMARY KEY AUTOINCREMENT"))

    def run(self, sql: str, args=(), fetch: bool = False):
        if self.pg:
            sql = sql.replace("?", "%s")
        with _lock:
            for attempt in (1, 2):
                try:
                    cur = self.db.cursor()
                    cur.execute(sql, args)
                    if fetch:
                        cols = [c[0] for c in cur.description]
                        return cols, cur.fetchall()
                    if not self.pg:
                        self.db.commit()
                    return None
                except Exception:
                    # Postgres 연결이 끊기면(유휴 타임아웃 등) 한 번 다시 붙는다
                    if not self.pg or attempt == 2:
                        raise
                    self._open()


_store = _Store()


def _turn_stats(trace: dict | None) -> dict:
    """Tracer 한 턴 기록 → 집계 숫자."""
    if not trace:
        return {}
    steps = trace.get("steps", [])
    llm = [s for s in steps if s["kind"] == "llm"]
    tools = [s for s in steps if s["kind"] == "tool"]
    breakdown: dict[str, float] = {}
    for s in tools:
        for k, v in (s.get("breakdown") or {}).items():
            breakdown[k] = breakdown.get(k, 0.0) + float(v)
    return {
        "llm_sec": round(sum(s["sec"] for s in llm), 3),
        "tool_sec": round(sum(s["sec"] for s in tools), 3),
        "llm_calls": len(llm),
        "tool_calls": len(tools),
        "tokens_in": trace.get("tokens_in", 0),
        "tokens_out": trace.get("tokens_out", 0),
        "breakdown": {k: round(v, 3) for k, v in breakdown.items()},
    }


def record_turn(*, session_id: str, source: str, turn: int, query: str, status: str,
                elapsed: float, result: dict | None, trace: dict | None,
                error: str = "", visitor_id: str = "", channel: str = "http",
                first_status: float | None = None, inflight: int = 0) -> None:
    result = result or {}
    st = _turn_stats(trace)
    row = {
        "ts": time.time(),
        "session_id": session_id,
        "visitor_id": visitor_id[:64],
        "source": source,
        "channel": channel,
        "turn": turn,
        "query": query[:500],
        "status": status,
        "error": error[:500],
        "kind": result.get("kind", ""),
        "places": len(result.get("places", []) or []),
        "elapsed": round(elapsed, 3),
        "first_status": round(first_status, 3) if first_status is not None else None,
        "inflight": inflight,
        "llm_sec": st.get("llm_sec", 0.0),
        "tool_sec": st.get("tool_sec", 0.0),
        "llm_calls": st.get("llm_calls", 0),
        "tool_calls": st.get("tool_calls", 0),
        "tokens_in": st.get("tokens_in", 0),
        "tokens_out": st.get("tokens_out", 0),
        "breakdown": json.dumps(st.get("breakdown", {}), ensure_ascii=False),
    }
    # 로그를 먼저 남긴다. DB가 죽어도 기록은 Cloud Logging에 보존된다.
    log = {"severity": "INFO" if status == "ok" else "ERROR", "event": "turn", **row}
    print(json.dumps(log, ensure_ascii=False), flush=True)
    try:
        _store.run(
            f"INSERT INTO turns ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
            list(row.values()),
        )
    except Exception as e:
        print(json.dumps({"severity": "ERROR", "event": "ops_db_error",
                          "error": f"{type(e).__name__}: {e}"[:300]}), flush=True)


def record_feedback(session_id: str, turn: int, place: str, value: int,
                    visitor_id: str = "") -> None:
    print(json.dumps({"severity": "INFO", "event": "feedback", "session_id": session_id,
                      "visitor_id": visitor_id, "turn": turn, "place": place,
                      "value": value}, ensure_ascii=False), flush=True)
    _store.run(
        "INSERT INTO feedback (ts, session_id, visitor_id, turn, place, value) "
        "VALUES (?,?,?,?,?,?)",
        (time.time(), session_id, visitor_id[:64], turn, place[:200], value),
    )


def record_event(session_id: str, visitor_id: str, type_: str, turn: int = 0,
                 place: str = "") -> None:
    """암묵 피드백. 👍/👎보다 '지도에서 보기' 클릭이 실제 관심을 더 잘 보여준다."""
    print(json.dumps({"severity": "INFO", "event": type_, "session_id": session_id,
                      "visitor_id": visitor_id, "turn": turn, "place": place},
                     ensure_ascii=False), flush=True)
    try:
        _store.run(
            "INSERT INTO events (ts, session_id, visitor_id, type, turn, place) VALUES (?,?,?,?,?,?)",
            (time.time(), session_id[:64], visitor_id[:64], type_[:40], turn, place[:200]),
        )
    except Exception as e:
        print(json.dumps({"severity": "ERROR", "event": "ops_db_error",
                          "error": f"{type(e).__name__}: {e}"[:300]}), flush=True)


def record_block(reason: str, ip: str, visitor_id: str = "") -> None:
    """요청 제한·초대 코드로 막힌 요청. IP는 저장하지 않고 앞 두 자리만 남긴다."""
    masked = ".".join(ip.split(".")[:2] + ["*", "*"]) if ip.count(".") == 3 else "?"
    record_event("", visitor_id, f"blocked:{reason}", 0, masked)


# ---------------------------------------------------------------- 런타임 상태

def rss_mb() -> float:
    """현재 프로세스 메모리(RSS). 세션·파일이 쌓이는지 보는 용도."""
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return round(int(line.split()[1]) / 1024, 1)
    except OSError:
        pass
    return -1.0


def dir_stats(path: Path) -> dict:
    """툴 중간 파일 디렉터리 크기. Cloud Run의 /tmp는 메모리에 잡힌다."""
    n, size = 0, 0
    if path.exists():
        for f in path.iterdir():
            if f.is_file():
                n += 1
                size += f.stat().st_size
    return {"files": n, "mb": round(size / 1024 / 1024, 2)}


# ---------------------------------------------------------------- 집계

def _pct(xs: list[float], p: float) -> float:
    if not xs:
        return 0.0
    xs = sorted(xs)
    k = min(len(xs) - 1, max(0, round(p / 100 * (len(xs) - 1))))
    return round(xs[k], 2)


def metrics(since: float = 0.0, source: str | None = None) -> dict:
    q = ("SELECT status, elapsed, llm_sec, tool_sec, tokens_in, tokens_out, session_id, kind, "
         "error, breakdown, visitor_id, ts, first_status, inflight FROM turns WHERE ts >= ?")
    args: list = [since]
    if source:
        q += " AND source = ?"
        args.append(source)
    _, rows = _store.run(q, args, fetch=True)

    fb_q = "SELECT value, COUNT(*) FROM feedback WHERE ts >= ?"
    fb_args: list = [since]
    if source:  # 피드백에는 출처가 없으니 해당 출처 세션의 피드백만 센다
        fb_q += " AND session_id IN (SELECT session_id FROM turns WHERE source = ?)"
        fb_args.append(source)
    _, fb = _store.run(fb_q + " GROUP BY value", fb_args, fetch=True)
    _, ev = _store.run("SELECT type, COUNT(*) FROM events WHERE ts >= ? GROUP BY type",
                       [since], fetch=True)
    evd = {t: int(c) for t, c in ev}
    # 추천 결과를 받은 턴 중 지도 링크를 하나라도 누른 턴 수 — 실제 관심을 보여주는 지표
    _, clicked = _store.run(
        "SELECT COUNT(*) FROM (SELECT DISTINCT session_id, turn FROM events "
        "WHERE type = 'place_click' AND ts >= ?) t", [since], fetch=True)
    clicked_turns = int(clicked[0][0]) if clicked else 0

    ok = [r for r in rows if r[0] == "ok"]
    lat = [r[1] for r in ok]
    errors: dict[str, int] = {}
    for r in rows:
        if r[0] != "ok":
            key = f"{r[0]}: {(r[8] or '').split(':')[0][:60]}"
            errors[key] = errors.get(key, 0) + 1

    # 외부 I/O 구간 평균 — 어디가 느린지
    bd_sum: dict[str, float] = {}
    for r in ok:
        for k, v in json.loads(r[9] or "{}").items():
            bd_sum[k] = bd_sum.get(k, 0.0) + v

    sessions: dict[str, int] = {}
    for r in rows:
        sessions[r[6]] = sessions.get(r[6], 0) + 1

    # 방문자 / 재방문: 같은 브라우저(visitor_id)가 세션 2개 이상, 또는 다른 날짜에 다시 온 경우
    vis_sessions: dict[str, set] = {}
    vis_days: dict[str, set] = {}
    for r in rows:
        if not r[10]:
            continue
        vis_sessions.setdefault(r[10], set()).add(r[6])
        vis_days.setdefault(r[10], set()).add(time.strftime("%Y-%m-%d", time.localtime(r[11])))
    returning = sum(1 for v in vis_sessions
                    if len(vis_sessions[v]) >= 2 or len(vis_days[v]) >= 2)

    first = [r[12] for r in ok if r[12] is not None]
    fbd = {int(k): int(v) for k, v in fb}
    n = len(rows)
    return {
        "turns": n,
        "sessions": len(sessions),
        "multi_turn_sessions": sum(1 for c in sessions.values() if c >= 2),
        "visitors": len(vis_sessions),
        "returning_visitors": returning,
        "peak_inflight": max((r[13] or 0) for r in rows) + 1 if rows else 0,
        "error_rate": round((n - len(ok)) / n, 3) if n else 0.0,
        "errors": errors,
        "latency_p50": _pct(lat, 50),
        "latency_p95": _pct(lat, 95),
        "latency_max": round(max(lat), 2) if lat else 0.0,
        "first_status_p50": _pct(first, 50),
        "avg_llm_sec": round(sum(r[2] for r in ok) / len(ok), 2) if ok else 0.0,
        "avg_tool_sec": round(sum(r[3] for r in ok) / len(ok), 2) if ok else 0.0,
        "avg_tokens_in": round(sum(r[4] for r in ok) / len(ok)) if ok else 0,
        "avg_tokens_out": round(sum(r[5] for r in ok) / len(ok)) if ok else 0,
        "avg_io_breakdown": {k: round(v / len(ok), 2) for k, v in bd_sum.items()} if ok else {},
        "recommendations": sum(1 for r in ok if r[7] == "recommendation"),
        "place_clicks": evd.get("place_click", 0),
        "click_through": round(clicked_turns / max(1, sum(1 for r in ok if r[7] == "recommendation")), 3),
        "blocked": {k.split(":", 1)[1]: v for k, v in evd.items() if k.startswith("blocked:")},
        "feedback_up": fbd.get(1, 0),
        "feedback_down": fbd.get(-1, 0),
    }


def recent(limit: int = 30) -> list[dict]:
    cols, rows = _store.run(
        "SELECT ts, source, channel, session_id, turn, status, elapsed, kind, places, query, error "
        "FROM turns ORDER BY id DESC LIMIT ?", (limit,), fetch=True,
    )
    return [dict(zip(cols, r)) for r in rows]
