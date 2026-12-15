# experiments — 실험 결과·데이터 모음

코드가 아니라 **측정 결과·평가 데이터**를 버전별로 모아둔 곳. 실행 코드는 `app/`에 있다.

## v3 — `v3/`
`r1.json` ~ `r4.json` — v3(초기 `wh_poc` 패키지 + eval 하네스) 시절의 평가 반복 회차 결과.
각 회차의 정확한 설정 차이는 코드/커밋으로 확정되지 않음 → **확인 필요**. (당시 코드는 `archive/service_v3/`)

## v4 — `v4/`
Gemini 파이프라인을 단계별로 쌓으며 측정한 A~I 실험 결과(정답단위/케이스 recall·MRR). 종합 표는
`archive/service_v4/experiments/metrics.md`. 각 파일:

| 파일 | 실험 (metrics.md 기준) |
|---|---|
| `A_baseline_kakao.json` | 카카오 로컬만, 자르기 없이 전량 수집 |
| `B_harvest.json` | + 네이버 웹수확(로컬 노포 보강) |
| `C_hyde_snippet.json` | + HyDE 스니펫 임베딩 리랭크 |
| `D_funnel_body.json` | 본문 임베딩 리랭크 (회귀 → 폐기) |
| `E_hyde_sponsor.json` | HyDE 담백화 + 협찬 필터 |
| `F_snippet_hyde_sponsor.json` | 스니펫 리랭크 + 새 HyDE + 협찬 필터 |
| `G_llm_judge.json` | 리랭커를 LLM-judge로 |
| `H_hybrid.json` | 임베딩+키워드 하이브리드 (실패) |
| `I_hyde_local.json` | 맛집신호 HyDE + 프랜차이즈/업종 필터 (파일명 `local`과 metrics.md 설명 차이 → 확인 필요) |
| `eval_*.json` | 개별 평가 실행 산출물 |
| `eval_run.json`, `rerank_eval_out.json` | 리랭크 평가 중간 산출물 |

## v5 — `v5/` (현행 app의 측정)
- `ppt_logs/ablation_q1q2.txt` — 리랭크 Recall@15·@8, Judge 기여 ablation (11문항·정답24·1회).
- `ppt_logs/eval_concat15.json`, `eval_multihyde.json` — 당시 정답 22개 기준 단계별 recall 실행 로그.
- `ppt_logs/hyde_example_gapo.json`, `judge_example_gapo.json` — 발표용 HyDE 문서·Judge 점수 예시(가포).
- `vllm_logs/BENCH_SUMMARY.md` — 로컬 추론(gemma-4-31B / Qwen3.8-27B-FP8) 비교·speculative decoding 속도.

## product_beta — `product_beta/`
EC2 비공개 베타의 배포 전/후 성능 측정.
- `BASELINE.md` — 로컬·캐시 없음 기준선 (2026-12-06).
- `RESULTS.md` — 서버 배포 후 캐시·janitor 적용 전/후 부하 측정 (2026-12-06).

## vllm — `vllm/`
`report_hosted_vllm_Qwen_Qwen3.6-35B-A3B_20260731_213453.json` — 2026-07-31 초기 로컬 추론 실험
(모델 `Qwen3.6-35B-A3B`, 6문항, recall 0.15). v5의 백엔드 비교(`Qwen3.8-27B-FP8`)와는 **다른 초기 회차**다.
