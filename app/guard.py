"""비공개 베타 보호 장치 — 초대 코드, IP별 요청 제한, 하루 전체 턴 상한.

한 턴마다 Gemini·카카오·네이버 호출이 여러 번 일어나므로, 링크가 퍼졌을 때
비용과 외부 API 한도를 지키는 게 목적이다. 상태는 프로세스 메모리에 두므로
서버가 재시작되면 카운터가 초기화된다(인스턴스 1대 운영 전제).

  WH_INVITE_CODES   쉼표로 구분한 초대 코드. 비어 있으면 누구나 사용 가능.
  WH_RATE_PER_MIN   IP당 분당 질문 수 (기본 4)
  WH_RATE_PER_DAY   IP당 하루 질문 수 (기본 40)
  WH_DAILY_TURN_CAP 서비스 전체 하루 질문 수 (기본 300) — 비용 상한
"""

import os
import time
from collections import defaultdict, deque

# "#"으로 시작하는 조각은 버린다: .env에서 값 옆에 붙인 주석이 값으로 들어오는 경우 방어
INVITE_CODES = {c.strip() for c in os.getenv("WH_INVITE_CODES", "").split("#")[0].split(",")
                if c.strip()}
RATE_PER_MIN = int(os.getenv("WH_RATE_PER_MIN", "4"))
RATE_PER_DAY = int(os.getenv("WH_RATE_PER_DAY", "40"))
DAILY_TURN_CAP = int(os.getenv("WH_DAILY_TURN_CAP", "300"))
ADMIN_TOKEN = os.getenv("WH_ADMIN_TOKEN", "")

COOKIE = "wh_invite"

_recent: dict[str, deque] = defaultdict(deque)   # ip → 최근 60초 요청 시각
_daily: dict[str, int] = defaultdict(int)        # ip → 오늘 요청 수
_day = time.strftime("%Y-%m-%d")
_total_today = 0

MESSAGES = {
    "invite": "초대 코드가 필요해요. 화면 위에서 코드를 입력해 주세요.",
    "rate_min": "질문이 조금 빨라요. 1분 정도 뒤에 다시 물어봐 주세요.",
    "rate_day": "오늘 사용할 수 있는 질문을 다 쓰셨어요. 내일 다시 찾아주세요!",
    "cap": "오늘 베타 이용량이 가득 찼어요. 내일 다시 열려요.",
}


def invite_required() -> bool:
    return bool(INVITE_CODES)


def invite_ok(code: str | None) -> bool:
    return not INVITE_CODES or (code or "") in INVITE_CODES


def is_admin(token: str | None) -> bool:
    return bool(ADMIN_TOKEN) and token == ADMIN_TOKEN


def client_ip(headers, fallback: str) -> str:
    """nginx가 넣어 주는 X-Real-IP를 우선 쓴다(프록시 뒤에서는 접속 IP가 nginx다)."""
    return (headers.get("x-real-ip")
            or (headers.get("x-forwarded-for") or "").split(",")[0].strip()
            or fallback)


def check(ip: str, *, invite: str | None, admin: bool) -> str | None:
    """통과면 None, 막히면 이유 키(MESSAGES의 키)."""
    global _day, _total_today
    if admin:  # 부하 테스트·운영자는 관리자 토큰으로 제한을 건너뛴다
        return None
    if not invite_ok(invite):
        return "invite"

    today = time.strftime("%Y-%m-%d")
    if today != _day:
        _day, _total_today = today, 0
        _daily.clear()
    if _total_today >= DAILY_TURN_CAP:
        return "cap"
    if _daily[ip] >= RATE_PER_DAY:
        return "rate_day"
    now = time.time()
    q = _recent[ip]
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= RATE_PER_MIN:
        return "rate_min"

    q.append(now)
    _daily[ip] += 1
    _total_today += 1
    return None


def stats() -> dict:
    return {"total_today": _total_today, "daily_cap": DAILY_TURN_CAP,
            "ips_today": len(_daily), "invite_required": invite_required()}
