# 고향 탐색 LLM 서비스 (Welcome to HomeTown)

자연어로 물으면 **숨은 조건까지 반영해 지역 맛집을 찾아 추천 카드로 돌려주는** 멀티턴 LLM 에이전트.
Google ADK로 구현했고, 카카오·네이버·블로그에서 후보를 모아 멀티HyDE 리랭크와 LLM Judge로 상위 매장을 고른다.

---

## 왜 만들었나

**상용 챗봇 서비스**(ChatGPT·Perplexity 등)는 "부모님 모시고 가기 좋은 곳", "혼밥하기 좋은 식당",
"바다 보이는 커피"처럼 **질문에 숨은 조건이 있는 지역 장소 추천**에 약하다 — 지역 로컬 노포를 놓치거나,
조건(동반자·분위기·상황)을 무시한 유명 체인을 나열하기 쉽다.
그래서 **실시간 지역 검색 + 후기 근거 + 조건 적합도 채점**을 결합한 추천 파이프라인을 직접 만들었다.

---

## 핵심 결과

> 측정 조건을 숫자 옆에 함께 적는다. 모든 값은 레포 안 결과 파일에서 확인한 것이다.

| 지표 | 전 → 후 | 측정 조건 | 근거 |
|---|---|---|---|
| 리랭크 Recall@15 (원쿼리 임베딩 → 멀티HyDE) | 66.7% → **87.5%** | 11문항·정답 24개·1회 | [ablation_q1q2.txt](experiments/v5/ppt_logs/ablation_q1q2.txt) |
| LLM Judge 기여 Recall@8 (리랭크 컷 → Judge) | 41.7% → **62.5%** (+20.8%p) | 11문항·정답 24개·1회 | [ablation_q1q2.txt](experiments/v5/ppt_logs/ablation_q1q2.txt) |
| 최종 recall — 상용 챗봇 서비스 대비 | 우리 **70.8%** / ChatGPT 58.3% / Perplexity 41.7% | 11문항·정답 24개·1회 | [summary.md 표1](app/bench_rerank/summary.md) |
| 수집 Recall (카카오 단독 → 웹수확 추가) | 83.3% → **95.8%** | v4·12문항·정답 24개 | [metrics.md](archive/service_v4/experiments/metrics.md) |
| 로컬 추론 MTP 응답 시간 (디폴트 → MTP) | 66.9초 → **46.0초** (−31%) | gemma-4-31B·가포 단일 질문·조합1 | [summary.md 표4](app/bench_rerank/summary.md) |

- 소표본(11문항·정답 24개)·대부분 1회 측정이라 **방향성 근거**로 본다. 리랭크 비교는 측정 간 재현성이 높고(동일 캐시), 최종 recall은 라이브 수집 편차가 섞인다.
- 자세한 비교·방법은 [`app/bench_rerank/summary.md`](app/bench_rerank/summary.md), [`experiments/`](experiments/) 참고.

---

## 아키텍처 · 흐름

```
사용자 질문
   │
   ▼
[agent]  자연어 → 검색어 압축 + region_prefix 판단 + info/context 선택
   ▼
[collect_places]  카카오 로컬(≤45) + 네이버 웹수확(노포 보강) + 프랜차이즈·업종 필터
   │              → 후보 풀 파일로 저장  (너무 넓으면 too_broad → 되물음)
   ▼
[collect_info]  블로그 스니펫 → 멀티HyDE 리랭크 top15 → 본문 크롤·요약(협찬 제외)
   │            → LLM Judge가 전수 0~100점 스코어링 → 점수순 정렬
   ▼
[agent]  근거 파일 확인 → 점수 상위 FINAL_K곳으로 추천 카드 구성
   ▼
응답 (message + places[] 카드: 매장명·점수·선정 이유·주소·강점/주의)
```

모든 툴 결과는 파일로 떨구고 경로만 반환한다 — 원본이 컨텍스트에 안 올라가 할루시네이션 여지가 줄고,
에이전트는 필요할 때만 `read_file`로 읽는다. 에이전트에 노출되는 툴은 5개(`get_today`,
`collect_places`, `collect_info`, `collect_context`, `read_file`). 파이프라인 상세는 [`app/docs/PIPELINE.md`](app/docs/PIPELINE.md).

---

## 핵심 설계 결정

- **발견/취득 분리**: 카카오 로컬로 후보를 잡고, 네이버 웹검색 스니펫에서 상호명을 뽑아(LLM) 카카오
  역조회로 로컬 노포를 보강 → 수집 Recall 83.3%(카카오 단독) → 95.8%(웹수확 추가). (v4·12문항·24정답)
- **멀티HyDE 리랭크**: 요청을 서로 다른 3관점(전통노포 / 인기웨이팅 / 미디어검증)의 '기준 문서'로
  생성·임베딩해 매장 후기와 **max 유사도**로 상위 15를 뽑는다. 질문 문장이 아니라 가상 후기를 쓰는 게
  HyDE — 후기끼리 같은 텍스트 공간이라 유사도가 잘 맞는다. (Recall@15 66.7%→87.5%)
- **LLM Judge 전수 스코어링**: 리랭크 top15 요약을 질의와 함께 읽혀 0~100점을 **전부** 매기고
  (bi-encoder → cross-encoder 2단), 점수순으로 최종 추천을 코드가 구성한다 — LLM이 상위 몇 개만 고르고
  자르는 lazy-cut을 막아 결정적·재현 가능. (Recall@8 +20.8%p)
- **협찬 필터**: 크롤한 블로그 대표 이미지가 네이버(pstatic)가 아니면 대행사 협찬으로 보고 요약 입력에서
  제외 → 마케팅 카피 차단.
- **모델 교체 가능 구조**: 에이전트·유틸 LLM은 환경변수 하나로 Gemini ↔ 로컬 추론(자체 호스팅 오픈웨이트)을
  바꾼다. 임베딩은 항상 Gemini. 로컬 추론 비교·속도는 [`experiments/v5/vllm_logs/BENCH_SUMMARY.md`](experiments/v5/vllm_logs/BENCH_SUMMARY.md).

> 레이어 분리: 의존 방향이 안쪽으로 향한다 — `interface → agent → tools → (clients · prompts) → core`.
> 도메인(core)은 외부 I/O·라이브러리를 모르고, 조립은 진입점에서 한 번만.

---

## 배포 · 운영

- **구성**: AWS EC2(`t3.small`, Ubuntu) 1대 · `nginx(HTTPS·웹소켓) → app(FastAPI, Docker)` · 운영 기록은 SQLite.
- **배포는 수동이다.** GitHub Actions(`deploy.yml`)는 **검사만** 한다 — import 스모크 · `/healthz`·`/` 200 확인 ·
  셸 문법 검사. 서버 접속 Secrets(`EC2_HOST`/`EC2_SSH_KEY`)가 **미등록**이라 배포 단계는 건너뛰고 경고만 남긴다.
  실제 배포는 EC2에서 `cd app/deploy && git pull && bash deploy.sh`로 직접 한다.
- **배포 안전장치**: `deploy.sh`는 배포 전 이미지를 `:rollback`으로 보관하고, 재시작 후 `/healthz`의
  `revision`이 새 커밋으로 바뀌는지 확인한다. **60초 안에 확인되지 않으면 직전 이미지로 자동 롤백**하고 실패로 끝낸다.
- **운영 기록·부하 테스트**: 턴마다 지연·단계별 시간·상태를 SQLite+JSON 로그로 남긴다. 캐시 적용 전/후
  부하 측정은 [`experiments/product_beta/RESULTS.md`](experiments/product_beta/RESULTS.md), 배포·운영 상세는
  [`app/docs/DEPLOY.md`](app/docs/DEPLOY.md).
- 다른 CI: PR 올리면 `sonarcloud-analyze.yml`이 SonarCloud 정적 분석을 돌린다(결과는 참고용, `continue-on-error`).

---

## 폴더 안내

| 폴더 | 내용 |
|---|---|
| [`app/`](app/) | 실행되는 현행 코드 — 에이전트(`wh_poc/`)·API·벤치·배포·docs |
| [`experiments/`](experiments/) | 버전별 실험 결과·데이터 (v3·v4·v5·product_beta·vllm). [README](experiments/README.md) |
| [`notebooks/`](notebooks/) | 탐색용 주피터 노트북 (기록용, 현재 구조와 경로가 다를 수 있음) |
| [`archive/`](archive/) | v1~v4 이전 구현 (히스토리 보존). [README](archive/README.md) |
| [`data/`](data/) · [`app/eval_data/`](app/eval_data/) | 평가셋(정답셋). 각 폴더 README 참고 |

---

## 실행

```bash
# 1) 의존성
uv sync                      # uv 없으면: pip install uv

# 2) 리포 루트에 .env
#   GOOGLE_API_KEY=제미나이_키        (LLM + 임베딩)
#   KAKAO_REST_API_KEY=카카오_REST_키
#   NAVER_CLIENT_ID=... / NAVER_CLIENT_SECRET=...

# 3) 실행 (app/ 에서)
cd app
uv run python run.py                      # 대화형
uv run python run.py "신림역 백반집 추천해줘"  # 단발 질의
uv run python eval.py                     # 정답셋 단계별 recall 평가 (eval_data/test.json)
uv run uvicorn api:app --reload           # 웹 + FastAPI
```

- 키 발급: 제미나이 https://aistudio.google.com/apikey · 카카오 https://developers.kakao.com (REST API) ·
  네이버 https://developers.naver.com/apps (검색 API 추가)

---

## 평가 방법 · 한계

**정답셋** — 11문항 / 정답 24곳. 질문별 "맞는 가게"를 직접 조사해 구성했고(`app/eval_data/test.json`),
상용 챗봇 서비스 추천을 포함한 비교용 세트가 `test_LLM_da.json`이다.

**단계별 recall** — 정답이 어느 단계에서 샜는지 분리해 본다:

| 단계 | 재는 것 |
|---|---|
| `recall_pool` | 정답이 수집 후보 풀에 있나 (검색어·소스 문제) |
| `recall_filter` | 프랜차이즈·업종 필터 뒤에도 남아있나 |
| `recall_rerank` | 정답이 리랭크 top-15에 있나 (리랭커 문제) |
| `recall_final` | 정답이 최종 추천에 있나 (최종 선정 문제) |

**한계** — 소표본(11문항·24곳), 대부분 1회 측정, 라이브 수집(카카오·네이버·블로그 실시간)이라 최종 recall엔
런투런 편차가 섞인다. 서버 운영 훈련 수치(동시 사용자 한계·폴백·롤백 소요시간)는 근거 로그가 레포에
없어 README에 싣지 않았다.

---

## 기간 · 라이선스

- **기간**: 2026.07 – 2026.09 개발, 2026.12 EC2 비공개 베타 배포.
- **라이선스**: 코드는 MIT([`LICENSE`](LICENSE)). 카카오·네이버·블로그에서 수집한 결과물은 각 서비스
  약관을 따르며 본 라이선스 대상이 아니다.
