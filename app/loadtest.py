"""부하 테스트 — 가상 사용자 N명이 동시에 멀티턴 대화를 보낸다.

  python loadtest.py --url https://<서비스주소> --users 5 --max-turns 20
  python loadtest.py --url https://<서비스주소> --users 10 20 --max-turns 60   # 단계별로 연속 실행

- 요청에는 X-WH-Source: loadtest 헤더를 붙인다. 대시보드에서 실사용자와 분리해서 본다.
- 서버의 초대 코드·요청 제한을 건너뛰려면 --admin-token(WH_ADMIN_TOKEN 값)을 넘긴다.
- 한 턴마다 Gemini·카카오·네이버 호출이 여러 번 일어난다. --max-turns로 전체 턴 수 상한을 꼭 건다.
- 결과: loadtest_results/<시각>_u<N>.csv (턴별) + 콘솔 요약 + /healthz 추이(메모리·세션·중간 파일)
"""

import argparse
import asyncio
import csv
import json
import random
import statistics
import time
import uuid
from pathlib import Path

import httpx

# 페르소나별 대화 시나리오. 첫 질문이 모호하면 에이전트가 되묻고, 두 번째 말로 조건을 채운다.
SCENARIOS = [
    ["이번 주말 성수동에서 친구랑 갈 맛집 추천해줘"],
    ["부모님 모시고 갈 분당 한정식집"],
    ["비 오는 날 혼자 가기 좋은 연남동 카페"],
    ["다음 달 서울 근교에서 하는 축제 알려줘"],
    ["맛집 추천해줘", "강남역 근처, 회식이고 8명이야"],
    ["데이트하기 좋은 곳", "을지로, 저녁에 분위기 좋은 와인바"],
    ["아이랑 갈 만한 곳", "판교 근처 주말 오후에 갈 실내 장소"],
    ["노포 맛집 찾고 있어", "종로 쪽, 혼밥 가능한 곳"],
    ["망원동 브런치 카페 추천", "그중에 웨이팅 없는 곳만 다시 골라줘"],
    ["부산 해운대 근처 횟집", "가성비 좋은 곳 위주로"],
    ["잠실 롯데월드 근처 점심", "가족 4명, 아이 있어"],
    ["홍대 근처 라멘집"],
]


async def watch_health(client: httpx.AsyncClient, url: str, stop: asyncio.Event, out: list):
    """부하 중 서버 상태 추이. 세션 누수·/tmp 누적은 여기서 보인다."""
    while not stop.is_set():
        try:
            r = await client.get(f"{url}/healthz", timeout=10)
            h = r.json()
            out.append({"t": round(time.time(), 1), "rss_mb": h.get("rss_mb"),
                        "sessions": h.get("active_sessions"), "inflight": h.get("inflight"),
                        "tool_files": h.get("tool_files", {}).get("files"),
                        "tool_mb": h.get("tool_files", {}).get("mb")})
        except Exception as e:
            out.append({"t": round(time.time(), 1), "error": type(e).__name__})
        try:
            await asyncio.wait_for(stop.wait(), timeout=5)
        except asyncio.TimeoutError:
            pass


async def virtual_user(uid: int, client: httpx.AsyncClient, url: str, budget: dict,
                       rows: list, timeout: float, admin_token: str = ""):
    visitor = f"loadtest-{uid}"
    while budget["left"] > 0:
        session = str(uuid.uuid4())
        for turn, msg in enumerate(random.choice(SCENARIOS), start=1):
            if budget["left"] <= 0:
                return
            budget["left"] -= 1
            t0 = time.perf_counter()
            status, kind, places, err = "ok", "", 0, ""
            try:
                r = await client.post(
                    f"{url}/api/chat",
                    json={"session_id": session, "visitor_id": visitor, "message": msg},
                    headers={"X-WH-Source": "loadtest", "X-WH-Admin": admin_token},
                    timeout=timeout,
                )
                if r.status_code != 200:
                    status, err = "http_error", f"HTTP {r.status_code}"
                else:
                    data = r.json()
                    kind = data.get("kind", "")
                    places = len(data.get("feed") or [])
                    if kind.startswith("blocked:"):
                        status, err = "blocked", kind
                    elif kind == "error":
                        status, err = "server_error", data.get("reply", "")[:80]
            except httpx.TimeoutException:
                status, err = "client_timeout", f">{timeout:.0f}s"
            except Exception as e:
                status, err = "conn_error", f"{type(e).__name__}: {e}"[:120]
            rows.append({
                "user": uid, "session": session[:8], "turn": turn, "message": msg,
                "status": status, "kind": kind, "places": places,
                "sec": round(time.perf_counter() - t0, 2), "error": err,
                "started": round(t0, 2),
            })
            print(f"  u{uid:02d} t{turn} {status:<14} {rows[-1]['sec']:>6.1f}s  {msg[:28]}")
            await asyncio.sleep(random.uniform(1, 4))  # 사람이 결과를 읽는 시간


def summarize(rows: list, health: list, users: int, wall: float) -> dict:
    ok = [r["sec"] for r in rows if r["status"] == "ok"]
    # 실제 검색이 돈 턴만 따로 본다. 되묻기("데이트하기 좋은 곳" → 지역?)나 후속 재선택은
    # 1~2초라 섞이면 평균·분위수가 왜곡된다.
    search = [r["sec"] for r in rows if r["status"] == "ok" and r["kind"] == "recommendation"
              and r["turn"] == 1 or (r["status"] == "ok" and r["kind"] == "recommendation"
                                    and r["sec"] >= 5)]

    def pct(xs, p):
        # 표본이 작을 때 외삽해서 최댓값보다 커지지 않게 inclusive 방식으로 계산한다
        if not xs:
            return 0
        if len(xs) == 1:
            return round(xs[0], 1)
        return round(statistics.quantiles(xs, n=100, method="inclusive")[p - 1], 1)
    by_status: dict[str, int] = {}
    for r in rows:
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1
    hs = [h for h in health if "rss_mb" in h]
    return {
        "users": users,
        "turns": len(rows),
        "wall_sec": round(wall, 1),
        "throughput_turns_per_min": round(len(rows) / wall * 60, 2) if wall else 0,
        "error_rate": round(1 - len(ok) / len(rows), 3) if rows else 0,
        "by_status": by_status,
        "latency_p50": pct(ok, 50),
        "latency_p95": pct(ok, 95),
        "latency_max": round(max(ok), 1) if ok else 0,
        "search_turns": len(search),
        "search_p50": pct(search, 50),
        "search_p95": pct(search, 95),
        "search_max": round(max(search), 1) if search else 0,
        "rss_mb_start_end": [hs[0]["rss_mb"], hs[-1]["rss_mb"]] if hs else None,
        "sessions_start_end": [hs[0]["sessions"], hs[-1]["sessions"]] if hs else None,
        "tool_files_start_end": [hs[0]["tool_files"], hs[-1]["tool_files"]] if hs else None,
        "tool_mb_start_end": [hs[0]["tool_mb"], hs[-1]["tool_mb"]] if hs else None,
    }


async def run_stage(url: str, users: int, max_turns: int, timeout: float, outdir: Path,
                    admin_token: str = "") -> dict:
    print(f"\n=== 동시 사용자 {users}명, 최대 {max_turns}턴 ===")
    rows: list = []
    health: list = []
    budget = {"left": max_turns}
    stop = asyncio.Event()
    limits = httpx.Limits(max_connections=users + 5)
    async with httpx.AsyncClient(limits=limits) as client:
        watcher = asyncio.create_task(watch_health(client, url, stop, health))
        t0 = time.time()
        # 한꺼번에 몰리지 않게 0~3초 간격으로 들어온다
        async def delayed(i):
            await asyncio.sleep(random.uniform(0, 3))
            await virtual_user(i, client, url, budget, rows, timeout, admin_token)
        await asyncio.gather(*(delayed(i) for i in range(users)))
        wall = time.time() - t0
        stop.set()
        await watcher

    stamp = time.strftime("%Y%m%d_%H%M%S")
    with open(outdir / f"{stamp}_u{users}.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()) if rows else ["user"])
        w.writeheader()
        w.writerows(rows)
    (outdir / f"{stamp}_u{users}_health.json").write_text(
        json.dumps(health, ensure_ascii=False, indent=1), encoding="utf-8")
    summary = summarize(rows, health, users, wall)
    (outdir / f"{stamp}_u{users}_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    return summary


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True, help="서비스 주소 (끝에 / 없이)")
    ap.add_argument("--users", type=int, nargs="+", default=[5], help="동시 사용자 수 (여러 개면 단계별)")
    ap.add_argument("--max-turns", type=int, default=20, help="단계별 전체 턴 상한 (비용 보호)")
    ap.add_argument("--timeout", type=float, default=240, help="클라이언트 요청 타임아웃(초)")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--admin-token", default="", help="WH_ADMIN_TOKEN (초대 코드·요청 제한 우회)")
    args = ap.parse_args()
    random.seed(args.seed)

    outdir = Path("loadtest_results")
    outdir.mkdir(exist_ok=True)
    url = args.url.rstrip("/")
    results = []
    for n in args.users:
        results.append(await run_stage(url, n, args.max_turns, args.timeout, outdir,
                                       args.admin_token))
    if len(results) > 1:
        print("\n=== 단계별 비교 ===")
        print(f"{'users':>5} {'turns':>5} {'err%':>6} {'검색n':>5} {'검색p50':>7} {'검색p95':>7} "
              f"{'rss(MB)':>14} {'sessions':>10} {'files':>11}")
        for s in results:
            print(f"{s['users']:>5} {s['turns']:>5} {s['error_rate'] * 100:>5.1f}% "
                  f"{s['search_turns']:>5} {s['search_p50']:>7} {s['search_p95']:>7} "
                  f"{str(s['rss_mb_start_end']):>14} {str(s['sessions_start_end']):>10} "
                  f"{str(s['tool_files_start_end']):>11}")


if __name__ == "__main__":
    asyncio.run(main())
