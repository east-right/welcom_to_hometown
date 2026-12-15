# app/eval_data — 평가셋(정답셋)

`eval.py`가 단계별 recall을 재는 데 쓰는 정답셋. 질문마다 "맞는 가게"를 직접 조사해 구성했다.

| 파일 | 내용 |
|---|---|
| `test.json` | **현행 평가셋 — 11문항 / 정답 24곳.** `eval.py`의 기본 입력. |
| `test_LLM_da.json` | **11문항 / 정답 24곳 + 상용 챗봇 서비스(ChatGPT·Perplexity·Gemini) 추천 포함.** 상용 대비 비교(`app/bench_rerank/summary.md` 표1)에 쓴다. 정답셋 자체는 `test.json`과 동일. |

## 왜 루트 `data/test.json`은 12문항인가
루트 [`data/test.json`](../../data/) 은 **옛 세트(12문항)** 로, 현행 `eval_data/test.json`(11문항)보다
`"신림역 근처 부모님 모시고 가기 좋은 식당 추천좀"` 1문항이 더 있다. 평가셋을 11문항/24정답으로 통일하면서
현행본은 `eval_data/`로 옮겼고, 루트 `data/`는 과거 기록으로 남겨뒀다(삭제하지 않음). 두 파일은 내용이 다르다.
