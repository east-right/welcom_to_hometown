#!/usr/bin/env bash
# 운영 훈련: 부하·캐시·장애 주입·배포 롤백을 한 번에 측정한다.
#   실행(서버):  nohup bash deploy/ops_drill.sh > drill.log 2>&1 &      (app 폴더에서)
#   일부만:      PHASES="C D" nohup bash deploy/ops_drill.sh > drill.log 2>&1 &
#   결과:        app/drill_<시각>/REPORT.txt  (git에 올리지 않는다 — 운영 DB 사본 포함)
#  0. 사전 점검: 실제 질문 1건으로 LLM 크레딧·키가 살아 있는지 확인 (각 단계 시작 전마다)
#  A. 용량·병목: 5→10→20→30명 계단식 (오류율 20% 넘으면 계단 중단)
#  B. 캐시 A/B: 같은 조건(10명·30턴)으로 캐시 끔 vs 켬
#  C. 장애 주입: 카카오 API 키를 잘못된 값으로 → 사용자에게 무엇이 보이는지
#  D. 배포 실패·롤백: 정상 재시작 → 깨진 버전을 deploy.sh로 배포 → deploy.sh의 자동 롤백 확인
#  끝. 단계별 리포트: 턴 수·오류 종류·p50/p95·턴당 LLM 호출·토큰·외부 I/O 시간
# 402(크레딧 소진)·429(한도)가 보이면 즉시 전체 중단. 끝나면(중간 실패 포함) .env·코드·이미지를 원래대로.
set -u
APP_DIR=$(cd "$(dirname "$0")/.." && pwd)
cd "$APP_DIR"
PHASES=" ${PHASES:-A B C D} "
has() { [[ "$PHASES" == *" $1 "* ]]; }
DEP="$APP_DIR/deploy"
T=$(grep '^WH_ADMIN_TOKEN=' "$DEP/.env" | cut -d= -f2)
[ -z "$T" ] && { echo "deploy/.env에 WH_ADMIN_TOKEN이 없습니다"; exit 1; }
OUT="$APP_DIR/drill_$(date +%m%d_%H%M)"
mkdir -p "$OUT" loadtest_results
mkdir -p "$OUT/_old" && mv loadtest_results/* "$OUT/_old/" 2>/dev/null
STATS=""; PROBE=""; PH_NAME=""; PH_START=""

DC() { (cd "$DEP" && docker compose "$@"); }
log() { echo "== $(date +%T) $*"; }
wait_healthy() {
  for i in $(seq 1 60); do
    [ "$(curl -s -o /dev/null -w '%{http_code}' http://localhost/healthz)" = "200" ] && return 0
    sleep 2
  done
  return 1
}
recreate() { DC up -d --no-build --force-recreate app >/dev/null 2>&1; wait_healthy; }
last_llm_error() {
  DC exec -T app python -c "import sqlite3;r=sqlite3.connect('/data/ops.db').execute(\"select error from turns where status!='ok' and ts>strftime('%s','now')-$1 and (error like '%402%' or error like '%429%' or error like '%RESOURCE_EXHAUSTED%') limit 1\").fetchone();print(r[0][:200] if r else '')" 2>/dev/null
}
preflight() {  # 실제 질문 1건. 실패하면 전체 중단
  local kind
  kind=$(curl -s -m 200 -X POST http://localhost/api/chat -H "Content-Type: application/json" \
    -H "X-WH-Admin: $T" -H "X-WH-Source: drill_check" \
    -d "{\"session_id\":\"pre-$RANDOM\",\"visitor_id\":\"drill\",\"message\":\"분당 정자동 카페 추천\"}" \
    | python3 -c "import sys,json;print(json.load(sys.stdin).get('kind',''))" 2>/dev/null)
  if [ "$kind" = "recommendation" ] || [ "$kind" = "chat" ]; then return 0; fi
  log "❌ 사전 점검 실패(kind=$kind): $(last_llm_error 600)"
  exit 1
}
phase_begin() { PH_NAME=$1; PH_START=$(date +%s); log "▶ $1"; }
phase_end() {
  printf '%s\t%s\t%s\n' "$PH_NAME" "$PH_START" "$(date +%s)" >> "$OUT/phases.tsv"
  local e; e=$(last_llm_error $(( $(date +%s) - PH_START + 5 )))
  if [ -n "$e" ]; then log "❌ 외부 한도 오류 발생 → 전체 중단: $e"; exit 1; fi
}
LT() {  # LT <users> <turns> <폴더이름>
  docker run --rm --network host -v "$APP_DIR":/w -w /w python:3.12-slim sh -c \
    "pip install -q --root-user-action=ignore httpx 2>/dev/null; python -u loadtest.py --url http://localhost --users $1 --max-turns $2 --admin-token $T"
  mkdir -p "$OUT/$3" && mv loadtest_results/* "$OUT/$3/" 2>/dev/null
}

# ── 원래 상태 보존 ──
cp "$DEP/.env" "$OUT/env.bak"
IMG=$(docker inspect --format '{{.Config.Image}}' "$(DC ps -q app)")
[ -z "$IMG" ] && { echo "app 컨테이너가 떠 있지 않습니다"; exit 1; }
docker tag "$IMG" hometown-app:stable
report() {
  DC exec -T app python -c "import sqlite3;s=sqlite3.connect('/data/ops.db');d=sqlite3.connect('/tmp/snap.db');s.backup(d);d.close()" >/dev/null 2>&1
  DC cp app:/tmp/snap.db "$OUT/ops_snapshot.db" >/dev/null 2>&1
  [ -f "$OUT/phases.tsv" ] || return
  python3 - "$OUT" > "$OUT/REPORT.txt" <<'PY'
import sqlite3, sys, json, statistics, collections
out = sys.argv[1]
db = sqlite3.connect(f"{out}/ops_snapshot.db")
def pct(xs, p):
    if not xs: return 0
    if len(xs) == 1: return round(xs[0], 1)
    return round(statistics.quantiles(xs, n=100, method="inclusive")[p-1], 1)
tot_in = tot_out = tot_n = 0
for line in open(f"{out}/phases.tsv", encoding="utf-8"):
    name, s, e = line.rstrip("\n").split("\t")
    rows = db.execute("select status, error, elapsed, llm_calls, tool_calls, tokens_in, tokens_out, breakdown "
                      "from turns where source='loadtest' and ts between ? and ?", (float(s), float(e) + 5)).fetchall()
    ok = [r for r in rows if r[0] == "ok"]
    errs = collections.Counter((r[1] or r[0])[:90] for r in rows if r[0] != "ok")
    io = collections.defaultdict(float)
    for r in ok:
        try:
            for k, v in json.loads(r[7] or "{}").items(): io[k] += float(v)
        except Exception: pass
    n = len(ok) or 1
    tin = sum(r[5] or 0 for r in rows); tout = sum(r[6] or 0 for r in rows)
    tot_in += tin; tot_out += tout; tot_n += len(rows)
    print(f"## {name}  ({int(float(e)-float(s))}초)")
    print(f"  턴 {len(rows)} / 성공 {len(ok)} / 실패 {len(rows)-len(ok)}")
    print(f"  서버 기준 응답 p50 {pct([r[2] for r in ok],50)}s  p95 {pct([r[2] for r in ok],95)}s")
    print(f"  턴당 LLM 호출 {sum(r[3] or 0 for r in ok)/n:.1f}  도구 호출 {sum(r[4] or 0 for r in ok)/n:.1f}")
    print(f"  토큰 합계 in {tin:,} / out {tout:,}  (턴당 in {tin//max(len(rows),1):,} / out {tout//max(len(rows),1):,})")
    if io: print("  턴당 외부 I/O(초): " + ", ".join(f"{k} {v/n:.1f}" for k, v in sorted(io.items(), key=lambda x: -x[1])))
    for msg, c in errs.most_common(3): print(f"  오류 {c}건: {msg}")
print(f"\n## 전체: 턴 {tot_n}, 토큰 in {tot_in:,} / out {tot_out:,}  → 내일 AI Studio 지출과 나눠 턴당 비용 계산")
PY
}
restore() {
  log "원상복구"
  kill $STATS $PROBE 2>/dev/null
  cp "$OUT/env.bak" "$DEP/.env"
  (cd "$APP_DIR" && git checkout -- api.py 2>/dev/null)
  docker tag hometown-app:stable "$IMG"
  recreate && log "복구 완료: /healthz 200" || log "⚠️ 복구 후 /healthz 응답 없음 — deploy 폴더에서 docker compose logs app 확인"
  report
  { echo; echo "## D 단계별 /healthz 실패 초 수"
    awk '/^#D/{p=$1; next} $2!="200"{c[p]++} END{for(k in c) print k, c[k]}' "$OUT/D_probe.log" 2>/dev/null; } >> "$OUT/REPORT.txt"
  log "리포트 → $OUT/REPORT.txt"
}
trap restore EXIT

( while true; do
    echo "$(date +%T) $(docker stats --no-stream --format '{{.Name}} cpu={{.CPUPerc}} mem={{.MemUsage}}' | tr '\n' ' ')" >> "$OUT/stats.log"
    sleep 10
  done ) &
STATS=$!

# ── 0. 사전 점검 ──
log "0. 사전 점검 (단계: $PHASES)"; preflight; log "0. 통과"

# ── A. 계단식 ──
if has A; then
for N in 5 10 20 30; do
  preflight
  phase_begin "A_steps_u$N"
  LT "$N" $((N*3)) "A_steps_u$N"
  phase_end
  ERR=$(grep -h '"error_rate"' "$OUT/A_steps_u$N"/*_summary.json | grep -o '[0-9.]*' | head -1)
  log "A. ${N}명 끝, 오류율 ${ERR:-?}"
  if awk "BEGIN{exit !(${ERR:-0} > 0.2)}"; then log "A. 오류율 20% 초과 → 계단 중단(서버 한계로 판단)"; break; fi
  sleep 60
done
fi

# ── B. 캐시 A/B ──
if has B; then
sed -i 's/^WH_CACHE=.*/WH_CACHE=0/' "$DEP/.env"; grep -q '^WH_CACHE=' "$DEP/.env" || echo 'WH_CACHE=0' >> "$DEP/.env"
recreate; preflight
phase_begin "B_cache_off"; LT 10 30 B_cache_off; phase_end
sed -i 's/^WH_CACHE=.*/WH_CACHE=1/' "$DEP/.env"
recreate; preflight
phase_begin "B_cache_on"; LT 10 30 B_cache_on; phase_end
fi

# ── C. 장애 주입 (카카오 키 고장) ──
if has C; then
sed -i 's/^KAKAO_REST_API_KEY=.*/KAKAO_REST_API_KEY=invalid_for_drill/' "$DEP/.env"
recreate
phase_begin "C_kakao_down"
# 사용자가 실제로 받는 답 한 건을 통째로 남긴다 (대체 경로 안내 문구가 나오는지 확인용)
curl -s -m 200 -X POST http://localhost/api/chat -H "Content-Type: application/json" \
  -H "X-WH-Admin: $T" -H "X-WH-Source: loadtest" \
  -d '{"session_id":"drill-c-sample","visitor_id":"loadtest-c","message":"망원동 브런치 카페 추천"}' \
  > "$OUT/C_sample_reply.json"
LT 5 15 C_kakao_down
printf '%s\t%s\t%s\n' "$PH_NAME" "$PH_START" "$(date +%s)" >> "$OUT/phases.tsv"   # 카카오 오류는 의도된 것이라 중단 검사 생략
DC logs --since 10m app > "$OUT/C_app_log.txt" 2>&1
cp "$OUT/env.bak" "$DEP/.env"; recreate; log "C. 키 복구"
fi

# ── D. 배포 실패·롤백 (LLM 비용 없음) ──
if has D; then
( while true; do echo "$(date +%T) $(curl -s -o /dev/null -m 2 -w '%{http_code}' http://localhost/healthz)" >> "$OUT/D_probe.log"; sleep 1; done ) &
PROBE=$!
echo "#D1_정상재시작" >> "$OUT/D_probe.log"; log "D1. 정상 재시작"; recreate; sleep 5
echo "#D2_깨진배포_자동롤백" >> "$OUT/D_probe.log"; log "D2. 깨진 버전을 deploy.sh로 배포 (자동 롤백 기대)"
echo 'raise RuntimeError("drill: bad deploy")' >> "$APP_DIR/api.py"
bash "$DEP/deploy.sh" > "$OUT/D_deploy.log" 2>&1; RC=$?
git checkout -- api.py
log "D2. deploy.sh 종료코드 $RC (1이면 실패 감지) / $(grep -E '롤백 완료|롤백할 수 없습니다|롤백 후에도' "$OUT/D_deploy.log" | tail -1)"
if wait_healthy; then
  log "D3. 서비스 정상: revision=$(curl -s http://localhost/healthz | python3 -c 'import sys,json;print(json.load(sys.stdin)["revision"])')"
else
  log "D3. ⚠️ 자동 롤백 후에도 비정상 → 수동 롤백"
  docker tag hometown-app:stable "$IMG"; recreate
fi
sleep 5; kill "$PROBE" 2>/dev/null; PROBE=""
fi

log "전체 종료"
