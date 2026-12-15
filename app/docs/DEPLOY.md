# 비공개 베타 배포 (서버 한 대: EC2 또는 GCE)

구성: `nginx(HTTPS·웹소켓) → app(FastAPI, Docker)` + 운영 기록은 서버 안 SQLite(Docker 볼륨).
파일은 `app/deploy/`에 있다.

```
브라우저 ──HTTPS/WSS──▶ nginx :443 ──▶ app :8080 (FastAPI + ADK)
                         │                 ├─ Gemini / 카카오 / 네이버
                         │                 └─ SQLite /data/ops.db (턴·피드백·이벤트 기록, ops-data 볼륨)
                         └─ /admin: 기본 인증 + 토큰
```

## 0. 미리 준비 (서버 만들기 전)

1. **비용 상한**
   - AWS: Billing → Budgets에서 월 예산(예: $20)과 알림 / GCP: 결제 → 예산 및 알림
   - Gemini: AI Studio에서 사용량 한도 확인
   - 앱 자체 상한: `.env`의 `WH_DAILY_TURN_CAP`(기본 하루 300턴)
2. **초대 코드**: `.env`의 `WH_INVITE_CODES`에 넣을 코드 정하기 (예: `gapo2026`)

## 1. 서버 만들기

**EC2**
- AMI: Ubuntu 24.04 / 유형: `t3.small`(2GB) / 스토리지 20GB
- 보안 그룹 인바운드: 22(**내 IP만**), 80, 443(전체)
- 탄력적 IP(Elastic IP)를 할당해 인스턴스에 연결 (재시작해도 IP 고정)

**GCE (대신 쓸 경우)**
- 머신: `e2-small`, Ubuntu 24.04, 방화벽: HTTP/HTTPS 허용, 고정 외부 IP 예약

> t3/e2는 버스트형이라 CPU 크레딧이 떨어지면 느려진다. 부하 테스트 숫자를 볼 때
> 모니터링에서 CPU 크레딧 잔량도 같이 확인한다(앱이 느린 건지 인스턴스가 묶인 건지 구분).

## 2. 설치 (서버에서)

```bash
ssh ubuntu@<서버 IP>
git clone https://github.com/east-right/welcom_to_hometown.git
cd welcom_to_hometown/app/deploy
cp .env.example .env && nano .env && chmod 600 .env   # 키·DB 주소·관리자 토큰·초대 코드
bash setup_server.sh      # 처음엔 Docker 설치 후 재접속 안내가 나온다 → 다시 접속해서 한 번 더 실행
```

끝나면 `http://<서버 IP>` 접속 → 초대 코드 입력 → 질문 하나.

## 3. HTTPS (도메인이 있을 때)

1. 도메인 DNS에 A 레코드: `hometown.<도메인>` → 서버 IP (무료로 하려면 duckdns.org)
2. `.env`의 `DOMAIN`을 그 주소로 바꾸고 `bash deploy.sh` (nginx가 새 도메인으로 뜬다)
3. `bash enable_https.sh <내 이메일>` → 인증서 발급, https 전환, 자동 갱신 cron 등록

## 4. 코드 수정 후 재배포

```bash
cd welcom_to_hometown/app/deploy && bash deploy.sh
```

`deploy.sh`는 커밋 해시를 이미지에 넣고, `/healthz`의 `revision`이 그 해시로 바뀌는지까지 확인한다.
60초 안에 확인되지 않으면 **직전 이미지로 자동 롤백**하고 실패(exit 1)로 끝난다 — CI에서도 실패로 보인다.
커밋 안 된 수정이 섞인 빌드는 revision 끝에 `-dirty`가 붙는다.

### 배포 자동화 (선택 — 현재 미사용)

**현재는 자동 배포가 아니다.** 아래 Secrets가 **미등록**이라, `main`에 push하면
`.github/workflows/deploy.yml`은 **검사만**(import·healthz·스크립트 문법) 하고 배포 단계는 경고를 남기고 건너뛴다.
실제 배포는 EC2에서 `bash deploy.sh`로 직접 한다. 아래 Secrets를 등록하면(수동 배포가 한 번 성공한 뒤)
push 시 SSH 접속 → `deploy.sh` 자동 실행으로 켤 수 있다.

1. GitHub 저장소 → Settings → Secrets and variables → Actions → New repository secret
   - `EC2_HOST`: 서버 공인 IP(탄력적 IP)
   - `EC2_USER`: `ubuntu`
   - `EC2_SSH_KEY`: `.pem` 파일 내용 전체 (`-----BEGIN ...` 부터 끝까지)
2. EC2 보안 그룹의 22번(SSH)을 GitHub 러너가 들어올 수 있게 연다.
   러너 IP는 매번 바뀌므로 `0.0.0.0/0`으로 열고, 비밀번호 로그인 없이 **키 파일 로그인만** 허용한다(EC2 기본값).
   더 안전하게 하려면 SSH 대신 AWS SSM Run Command로 바꾼다(다음 단계 개선 과제).
3. 서버는 `main` 브랜치를 받아 둔다(`git checkout main`).
4. 이후 수정은 `main`에 push → Actions 탭에서 결과 확인 → `/healthz`의 `revision`이 새 커밋인지 확인.

Secrets가 없으면 검사만 돌고 배포는 건너뛴다.

## 5. 운영

| 볼 곳 | 방법 |
|---|---|
| 대시보드 | `https://<주소>/admin?token=<WH_ADMIN_TOKEN>` (+ setup 때 만든 아이디/비번) |
| 상태 | `curl https://<주소>/healthz` → revision, 세션 수, 메모리, 중간 파일 |
| 앱 로그 | `docker compose logs -f app` (턴마다 JSON 한 줄) |
| DB 분석 | 서버에서 `bash ops_db.sh` → 내 PC로 `scp`해서 SQL로 분석 (아래 "기록 내려받기") |

### 기록 내려받기

```bash
# 서버에서
cd welcom_to_hometown/app/deploy && bash ops_db.sh
# 내 PC에서 (출력된 scp 명령 그대로)
scp -i <키.pem> ubuntu@<서버IP>:~/welcom_to_hometown/app/deploy/backups/ops_<시각>.db .
sqlite3 ops_<시각>.db "SELECT status, COUNT(*), AVG(elapsed) FROM turns GROUP BY status;"
```

EC2를 지우면 볼륨도 사라진다. **종료 전에 반드시 한 번 내려받는다.**

## 6. 부하 테스트 (내 PC에서)

```bash
cd app
python loadtest.py --url https://<주소> --admin-token <WH_ADMIN_TOKEN> --users 3 --max-turns 10   # 처음엔 작게
python loadtest.py --url https://<주소> --admin-token <WH_ADMIN_TOKEN> --users 5 10 --max-turns 40
```

관리자 토큰을 넘기면 초대 코드·요청 제한을 건너뛰고, 대시보드에서 `loadtest`로 따로 집계된다.
한 턴에 외부 API 호출이 여러 번 일어나므로 `--max-turns`를 꼭 건다.

### 운영 훈련 (서버에서 한 번에)

```bash
cd ~/welcom_to_hometown/app
nohup bash deploy/ops_drill.sh > drill.log 2>&1 &          # 전체 (약 30분, 약 270턴)
PHASES="C D" nohup bash deploy/ops_drill.sh > drill.log 2>&1 &   # 일부만
grep "==" drill.log; cat drill_*/REPORT.txt                  # 진행·결과
```

| 단계 | 내용 |
|---|---|
| 0 | 실제 질문 1건으로 LLM 크레딧·키 점검 (단계마다 반복, 실패하면 전체 중단) |
| A | 5→10→20→30명 계단식 — 처리량이 꺾이는 지점과 병목 |
| B | 같은 조건(10명·30턴)으로 캐시 끔/켬 비교 |
| C | 카카오 키를 일부러 고장 → 대체 경로·사용자 안내 확인 |
| D | 깨진 버전을 `deploy.sh`로 배포 → 자동 롤백·다운타임 확인 |

402·429가 보이면 즉시 중단하고, 끝나면(중간 실패 포함) `.env`·코드·이미지를 원래대로 되돌린다.
결과 폴더(`drill_*`)에는 운영 DB 사본이 들어 있으니 git에 올리지 않는다.

## 설정 이유 (면접에서 설명할 수 있게)

| 설정 | 이유 |
|---|---|
| 서버 1대, 워커 1개 | 대화 세션을 프로세스 메모리에 둔다. 여러 대로 늘리려면 세션을 DB로 옮겨야 한다(ADK `DatabaseSessionService`) |
| nginx `proxy_read_timeout 3600s`(웹소켓) / `300s`(HTTP) | 한 턴이 수십 초다. nginx 기본 60초면 긴 턴이 끊긴다 |
| 비공개 베타(초대 코드) | 블로그 본문 요약을 공개로 노출하지 않고, Gemini 비용과 외부 API 한도를 지킨다 |
| IP별 분당·일일 제한 + 전체 일일 상한 | 링크가 퍼져도 비용이 상한을 넘지 않게 |
| 대시보드 이중 잠금 | nginx 기본 인증 + 앱 토큰. SSH는 키 로그인만 (CI/CD 전에는 내 IP만) |
| 세션 TTL·중간 파일 정리(janitor) | 처음 배포 땐 세션과 `/tmp` 중간 파일을 지우지 않아 사용할수록 메모리가 늘었다. 5분마다 30분 넘게 쉰 세션, 6시간 지난 파일을 지운다. 처리 중인 세션은 건너뛴다 |
| 요청 간 캐시(블로그 본문·검색) | 한 턴 시간의 대부분이 블로그 크롤이다. 질의와 무관한 본문·검색 결과만 SQLite에 캐시하고, 질의가 들어가는 LLM 요약은 캐시하지 않는다. 실패·429는 저장하지 않는다. `WH_CACHE=0`으로 끄고 전후를 비교할 수 있다 |
| CI/CD: push → 검사 → SSH 배포 | 하루에 여러 번 고치고 재배포한다. 배포가 겹치지 않게 concurrency로 막고, 배포 후 커밋 해시로 새 버전이 실제로 떴는지 확인한다 |
| SQLite + Docker 볼륨 | 베타 규모(수천 행)엔 충분하고 설치·계정이 필요 없다. 재배포해도 볼륨은 유지되고, EC2를 지울 때만 사라지므로 그 전에 내려받는다. 서버를 여러 대로 늘릴 땐 Postgres(`WH_OPS_DB_URL`)로 바꾼다 |
| 스왑 2GB | 2GB 인스턴스에서 Docker 빌드 중 메모리 부족 방지 |
| 배포 자동 롤백 | 훈련에서 깨진 버전을 올리자 헬스체크가 115초 연속 실패했고(**자동 롤백 도입 전**), 이전 스크립트는 알리기만 하고 깨진 버전을 그대로 뒀다. 배포 전 이미지를 `:rollback`으로 보관하고, 확인 실패 시 되돌린다 |
| 오류 분류 + LLM 회로 차단 | 훈련 중 Gemini 선불 크레딧이 바닥나(402) 165건이 모두 같은 "문제가 생겼어요"로 보였다. 예외를 `llm_credit`·`llm_rate_limit`·`llm_error`·`upstream`·`internal`로 나눠 기록·안내하고, LLM 한도 오류면 60초(429는 10초) 동안 LLM을 부르지 않고 바로 안내한다. 상태는 `/healthz`의 `llm` |
| 카카오 장애 시 네이버 지역 검색 대체 | 카카오 키 하나가 고장 나자 추천 15턴 중 13턴이 통째로 실패했다. 카카오가 실패하면 네이버 지역 검색(최대 5개)으로 후보를 모으고 답변에 그 사실을 알린다. 한 번 실패하면 60초간 카카오를 부르지 않는다 |

## 7. 종료

- EC2: 인스턴스 종료 + 탄력적 IP 해제(연결 안 된 EIP는 과금된다)
- GCE: VM 삭제 + 고정 IP 해제
