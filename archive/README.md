# archive — 이전 구현 (v1 → v4)

지역 맛집 추천 에이전트의 변천 기록. **현재 실행 코드는 저장소 루트의 `app/`** 에 있고
(= 구 `service_v5`), 여기 `archive/`는 그 이전 버전들의 코드를 히스토리 보존용으로 모아둔 것이다.
각 버전의 실험 결과(JSON)는 코드와 분리해 `experiments/`로 옮겼다.

| 버전 | 한 줄 요약 | 결과물 위치 |
|---|---|---|
| `service_v1` | 초기 프로토타입. 단일 평면 모듈(agents·engine·tools·schema) 구성 | — |
| `service_v2` | 레이어드 리팩토링. domain·application·infrastructure·interface로 관심사 분리 | — |
| `service_v3` | `wh_poc` 패키지화 + eval 하네스 도입(반복 평가 r1~r4) | `experiments/v3/` |
| `service_v4` | Gemini 파이프라인 확립 — 멀티HyDE 리랭크·LLM Judge·funnel 평가(A~I 실험). 현 `app/`의 직전 버전 | `experiments/v4/` |

> v5(현 `app/`)는 v4를 복사해 **로컬 vLLM 백엔드 스왑**(에이전트·유틸 LLM을 Gemini ↔ 자체 호스팅 오픈웨이트로 교체)을 추가한 버전이다.
> archive의 코드는 실행 대상이 아니며, import 경로가 현재 레이아웃과 맞지 않을 수 있다(기록용).
