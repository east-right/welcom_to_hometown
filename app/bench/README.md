# app/bench — 파이프라인 측정용 스크립트

`wh_poc`를 import해 **파이프라인 일부를 직접 호출하며 시간·recall을 재는** 일회성 측정 스크립트.
서비스 로직이 아니라 실험 도구다. `app/`에서 실행하며 Gemini 키와 라이브 수집이 필요하다(외부 API 호출).

| 파일 | 하는 일 |
|---|---|
| `_ablation.py` | 리랭크 방법별 Recall@8/@15 + LLM Judge 기여도 측정(리랭크 컷 vs Judge). `experiments/v5/ppt_logs/ablation_q1q2.txt`의 근거 |
| `_kcompare.py` | 같은 수집 위에서 `RERANK_KEEP` 15 vs 20의 리랭크·최종 recall 비교 (KEEP 값 선택 근거) |
| `_keeptime.py` | `RERANK_KEEP` 값별 `collect_info` 소요 시간 측정 (top15를 고른 이유) |

> 결과 산출물·캐시는 gitignore 대상이라 레포에 올라가지 않는다. 리랭크 방법 비교의 정리본은
> [`app/bench_rerank/summary.md`](../bench_rerank/summary.md).
