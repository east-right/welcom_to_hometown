# Product Beta — 배포 전 성능 기준선 (BASELINE)

나중에 **① 서버에서 잰 숫자 ② 캐시 적용 후 숫자**와 비교하는 출발점.

- **측정 일시**: 2026-12-05 (loadtest run id `20261205_022155_u1`)
- **환경**: 로컬 PC · **Gemini 백엔드**(`WH_LLM_BACKEND=gemini`, vLLM 미사용) · **캐시 없음** · uvicorn 단일 워커 · 콜드 시작
- **커밋**: `fa1baf3`(Product beta) 적용 상태, 브랜치 `feat/product-beta`
- **표본**: loadtest 1명 × 5턴(동시성 1) + 참고로 수동 단발 1턴

---

## 1. loadtest 5턴 (주 기준선, `source=loadtest`)

`python loadtest.py --url http://localhost:8000 --admin-token <...> --users 1 --max-turns 5`

| 지표 | 값 |
|---|---|
| turns | 5 (ok 5 / 에러 0, error_rate 0.0) |
| **latency_p50** | **31.43 s** |
| **latency_p95** | **32.44 s** |
| latency_max | 32.5 s |
| **first_status_p50** (첫 진행표시까지 체감 대기) | **2.0 s** |
| **avg_llm_sec** | **6.97 s** |
| **avg_tool_sec** | **18.28 s** |
| throughput | 2.17 턴/분 (wall 138.2s, 동시성 1·읽기 간격 포함) |

**avg_io_breakdown** (턴당 I/O 구간별 평균, 초) — ⚠️ 동시 실행(asyncio.gather)이라 **합이 tool_sec를 초과**함(= 벽시계가 아니라 호출 누적):

| 구간 | 초/턴 |
|---|---|
| scrape (블로그 본문 크롤) | **36.17** |
| llm (툴 내부 LLM: HyDE·요약·Judge) | 38.11 |
| kakao (로컬+블로그검색) | 12.20 |
| embed (리랭크 임베딩) | 1.05 |
| naver (웹수확) | 0.14 |

→ 벽시계 기준 **tool_sec(18.3s)가 전체(31.4s)의 ~58%**, 그중 체감상 **크롤(scrape)·툴 LLM**이 지배. 캐시·서버 튜닝의 1차 타깃.

### 사용된 질문 (5턴)
1. 비 오는 날 혼자 가기 좋은 연남동 카페 — 31.5s
2. 이번 주말 성수동에서 친구랑 갈 맛집 추천해줘 — 32.5s
3. 망원동 브런치 카페 추천 — 32.5s
4. (후속턴) 그중에 웨이팅 없는 곳만 다시 골라줘 — 2.1s *(같은 세션 2턴째, 재수집 없이 응답 → 빠름)*
5. 망원동 브런치 카페 추천 — 29.6s

*(질문은 `loadtest.py`의 12개 시나리오에서 `random.seed(7)`로 결정적 선택)*

---

## 2. 참고 — 수동 단발 1턴 (`POST /api/chat`, "분당 정자동 점심 맛집 추천해줘")

| 지표 | 값 |
|---|---|
| kind | recommendation |
| 추천 개수 | 8곳 (응답 `feed`) |
| **elapsed** | **33.604 s** |
| **llm_sec** | **8.691 s** |
| **tool_sec** | **23.792 s** |
| first_status | 2.872 s |
| llm_calls / tool_calls | 4 / 4 |

---

## 3. /healthz (측정 종료 시점)

```json
{"ok":true,"revision":"dev","active_sessions":0,"inflight":0,"rss_mb":-1.0,
 "tool_files":{"files":886,"mb":47.76}}
```

- `tool_files`: 886개 / 47.76 MB — 턴마다 `tool_file/`에 산출물이 쌓임(런타임, gitignore). 서버에선 누적·정리 정책 필요.
- `rss_mb: -1.0` — 로컬에 psutil 미설치로 메모리 미측정. 서버(컨테이너)에선 실측 예정.

---

## 비교 체크리스트 (다음 측정 때 같은 축으로)
- [ ] 서버(EC2/GCE, Docker, nginx) 동일 5턴 — latency_p50/p95, first_status_p50, avg_tool_sec, rss_mb
- [ ] 캐시 적용 후 — 특히 **scrape/kakao 구간**과 tool_sec 감소폭
- [ ] 동시성 ↑ (users 3·5·10) — p95·error_rate·tool_files 누적·rss 추이
