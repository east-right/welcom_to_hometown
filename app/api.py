"""FastAPI 웹 어댑터 — Chat 엔진을 HTTP/JSON으로 노출한다.

  GET  /                   → 프론트(web/index.html)
  WS   /ws/chat            → 질문 → 진행 이벤트(status) 스트림 → 추천 카드 (웹 화면이 사용)
  POST /api/chat           → 질문 → 추천 카드 (한 번에 응답. 부하 테스트·폴백용)
  POST /api/reset          → 세션 대화 초기화
  POST /api/feedback       → 추천 카드 👍/👎
  POST /api/event          → 암묵 피드백 (지도 링크 클릭 등)
  GET/POST /api/invite     → 비공개 베타 초대 코드 확인/입력
  GET  /healthz            → 상태 (활성 세션, 메모리, 중간 파일)
  GET  /admin              → 운영 대시보드 (?token=WH_ADMIN_TOKEN)
  GET  /api/admin/metrics  → 대시보드 숫자 (JSON)

  실행: uvicorn api:app --reload    (app 디렉터리에서)
"""
import asyncio
import json
import os
import traceback
import time
from pathlib import Path

import httpx
import requests
from fastapi import (FastAPI, Header, HTTPException, Query, Request, Response, WebSocket,
                     WebSocketDisconnect)
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from google.genai import errors as genai_errors
from pydantic import BaseModel, Field

import guard
import ops
from wh_poc import Chat, cache, set_verbose
from wh_poc.core import TOOL_FILE_DIR

WEB_DIR = Path(__file__).parent / "web"
TURN_TIMEOUT = float(os.getenv("WH_TURN_TIMEOUT", "180"))
ADMIN_TOKEN = os.getenv("WH_ADMIN_TOKEN", "")
BUILD_SHA = os.getenv("WH_BUILD_SHA", "dev")  # 배포 스크립트가 git 커밋 해시를 넣는다

# 정리 작업(janitor): 오래 안 쓴 세션과 오래된 중간 파일을 주기적으로 지운다.
# 처음 배포 땐 둘 다 지우지 않아 세션 수·파일 수·메모리가 계속 늘었다.
SESSION_TTL_MIN = float(os.getenv("WH_SESSION_TTL_MIN", "30"))     # 마지막 질문 후 이 시간 지나면 세션 삭제
TOOL_FILE_TTL_MIN = float(os.getenv("WH_TOOL_FILE_TTL_MIN", "360"))  # 만든 지 이 시간 지난 중간 파일 삭제
JANITOR_SEC = float(os.getenv("WH_JANITOR_SEC", "300"))             # 정리 주기
JANITOR_ON = os.getenv("WH_JANITOR", "1") != "0"

app = FastAPI(title="Welcome to Hometown")
set_verbose(False)

# 멀티턴이라 session_id별로 Chat(대화 상태)을 유지한다. CLI(run.py)와 같은 엔진.
# 프로세스 메모리에 있으므로 인스턴스는 1개로 띄운다(Cloud Run --max-instances=1).
_sessions: dict[str, Chat] = {}
_last_seen: dict[str, float] = {}   # session_id → 마지막 질문 시각
_busy: set[str] = set()             # 지금 턴을 처리 중인 세션 (정리 대상에서 제외)
_janitor_stats = {"runs": 0, "sessions_evicted": 0, "files_deleted": 0, "mb_freed": 0.0}


def _session(sid: str) -> Chat:
    if sid not in _sessions:
        _sessions[sid] = Chat(show_status=False, show_tools=False)
    _last_seen[sid] = time.time()
    return _sessions[sid]


def _janitor_once() -> dict:
    now = time.time()
    evicted = 0
    for sid, seen in list(_last_seen.items()):
        if sid not in _busy and now - seen > SESSION_TTL_MIN * 60:
            _sessions.pop(sid, None)
            _last_seen.pop(sid, None)
            evicted += 1
    files, freed = 0, 0
    if TOOL_FILE_DIR.exists():
        for f in TOOL_FILE_DIR.iterdir():
            try:
                st = f.stat()
                if f.is_file() and now - st.st_mtime > TOOL_FILE_TTL_MIN * 60:
                    f.unlink()
                    files += 1
                    freed += st.st_size
            except OSError:
                pass
    r = {"sessions_evicted": evicted, "files_deleted": files, "mb_freed": round(freed / 2**20, 2),
         "sessions_left": len(_sessions)}
    _janitor_stats["runs"] += 1
    _janitor_stats["sessions_evicted"] += evicted
    _janitor_stats["files_deleted"] += files
    _janitor_stats["mb_freed"] = round(_janitor_stats["mb_freed"] + r["mb_freed"], 2)
    if evicted or files:
        print(json.dumps({"severity": "INFO", "event": "janitor", **r}), flush=True)
    return r


async def _janitor_loop():
    while True:
        await asyncio.sleep(JANITOR_SEC)
        try:
            _janitor_once()
        except Exception as e:  # 정리 실패가 서비스를 멈추지 않게
            print(json.dumps({"severity": "ERROR", "event": "janitor_error", "error": str(e)}),
                  flush=True)


@app.on_event("startup")
async def _start_janitor():
    if JANITOR_ON:
        asyncio.create_task(_janitor_loop())


def _to_card(p: dict) -> dict:
    """PlaceCard → 프론트 카드. 카테고리로 도메인(배지)을 추정한다."""
    cat = p.get("category", "")
    if p.get("period"):
        domain = "festival"
    elif "카페" in cat:
        domain = "cafe"
    elif "관광" in cat or "명소" in cat:
        domain = "spot"
    else:
        domain = "restaurant"
    return {
        "domain": domain,
        "name": p.get("name", ""),
        "reason": p.get("reason", ""),
        "address": p.get("address", ""),
        "highlights": p.get("highlights", []),
        "period": p.get("period", ""),
        "caution": p.get("caution", ""),
        "source": p.get("url", ""),
    }


class ChatRequest(BaseModel):
    session_id: str = Field(max_length=64)
    message: str = Field(max_length=500)
    visitor_id: str = Field(default="", max_length=64)


class ResetRequest(BaseModel):
    session_id: str


class EventRequest(BaseModel):
    session_id: str = Field(max_length=64)
    visitor_id: str = Field(default="", max_length=64)
    type: str = Field(max_length=32)          # place_click | ...
    turn: int = 0
    place: str = Field(default="", max_length=200)


class InviteRequest(BaseModel):
    code: str = Field(max_length=64)


class FeedbackRequest(BaseModel):
    session_id: str
    visitor_id: str = ""
    turn: int
    place: str
    value: int = Field(ge=-1, le=1)


class ChatResponse(BaseModel):
    reply: str
    kind: str = "chat"
    turn: int = 0
    feed: list | None = None


_inflight = 0  # 지금 처리 중인 턴 수 (동접 지표)

ERROR_REPLY = {
    "timeout": "검색이 너무 오래 걸려서 멈췄어요. 조건을 조금 줄여서 다시 물어봐 주세요.",
    "error": "잠깐 문제가 생겼어요. 잠시 후 다시 시도해 주세요.",
    # 아래는 오류 분류별 안내. 사용자가 '다시 눌러볼지 / 나중에 올지' 판단할 수 있게 한다.
    "llm_credit": "지금 서비스 이용량이 많아 잠시 쉬고 있어요. 몇 분 뒤에 다시 물어봐 주세요.",
    "llm_rate_limit": "질문이 한꺼번에 몰려 잠깐 밀렸어요. 10초쯤 뒤에 다시 물어봐 주세요.",
    "upstream": "외부 검색 서비스가 응답하지 않아 답을 만들지 못했어요. 잠시 후 다시 시도해 주세요.",
}

# ── 오류 분류 + LLM 회로 차단 ──────────────────────────────────────────────
# 부하 테스트 중 Gemini 선불 크레딧이 바닥나(402) 165건이 전부 "잠깐 문제가 생겼어요"로만
# 보였다. 운영자도 원인을 DB를 뒤져서야 알았다. 그래서
#   1) 예외를 llm_credit / llm_rate_limit / llm_error / upstream / internal로 분류해 기록하고
#   2) 분류별로 사용자 안내를 다르게 하고
#   3) LLM 한도 오류가 나면 잠시 LLM 호출 자체를 멈춘다(회로 차단). 어차피 실패할 호출을
#      계속 보내 로그와 지연만 늘리지 않기 위해서다. 시간이 지나면 자동으로 다시 시도한다.
LLM_PAUSE_SEC = {
    "llm_credit": float(os.getenv("WH_PAUSE_ON_CREDIT_SEC", "60")),
    "llm_rate_limit": float(os.getenv("WH_PAUSE_ON_RATE_LIMIT_SEC", "10")),
}
_llm_pause = {"until": 0.0, "reason": "", "count": 0}


class CircuitOpen(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def classify_error(e: BaseException) -> str:
    """예외 → 운영 분류. 판단 근거는 예외 타입과 HTTP 상태 코드."""
    if isinstance(e, genai_errors.APIError):
        if e.code == 402:
            return "llm_credit"
        if e.code == 429:
            return "llm_rate_limit"
        return "llm_error"
    if isinstance(e, (httpx.HTTPError, requests.RequestException)):
        return "upstream"   # 카카오·네이버·블로그 등 외부 API
    return "internal"


async def run_turn(*, session_id: str, message: str, visitor_id: str, source: str,
                   channel: str, on_status=None) -> ChatResponse:
    """한 턴 실행 + 기록. HTTP와 웹소켓이 같은 경로를 탄다."""
    global _inflight
    chat_ = _session(session_id)
    turn = len(chat_.history) + 1
    t0 = time.perf_counter()
    first_status: float | None = None

    async def _status(name: str, text: str):
        nonlocal first_status
        if first_status is None:
            first_status = time.perf_counter() - t0
        if on_status:
            await on_status(name, text)

    status, error, out, err_class = "ok", "", None, ""
    inflight_at_start = _inflight
    _inflight += 1
    _busy.add(session_id)
    try:
        if time.time() < _llm_pause["until"]:
            raise CircuitOpen(_llm_pause["reason"])
        out = await asyncio.wait_for(chat_.send(message, on_status=_status),
                                     timeout=TURN_TIMEOUT)
    except asyncio.TimeoutError:
        status, error = "timeout", f"turn exceeded {TURN_TIMEOUT:.0f}s"
    except CircuitOpen as e:
        err_class = e.reason
        left = _llm_pause["until"] - time.time()
        status, error = "error", f"[{err_class}] CircuitOpen: LLM 호출 생략, 남은 {left:.0f}s"
    except Exception as e:  # 운영 중 원인 파악을 위해 분류·예외 종류·발생 위치까지 남긴다
        err_class = classify_error(e)
        tb = traceback.extract_tb(e.__traceback__)
        where = " <- ".join(f"{Path(f.filename).name}:{f.lineno}" for f in reversed(tb[-3:]))
        status, error = "error", f"[{err_class}] {type(e).__name__}: {e} @ {where}"
        if err_class in LLM_PAUSE_SEC:
            _llm_pause.update(until=time.time() + LLM_PAUSE_SEC[err_class],
                              reason=err_class, count=_llm_pause["count"] + 1)
            print(json.dumps({"severity": "WARNING", "event": "llm_paused", "reason": err_class,
                              "pause_sec": LLM_PAUSE_SEC[err_class], "error": str(e)[:200]},
                             ensure_ascii=False), flush=True)
    finally:
        _inflight -= 1
        _busy.discard(session_id)
    elapsed = time.perf_counter() - t0

    tracer = chat_.tracer
    trace = None
    if tracer:
        # 정상 종료면 end_turn이 turns에 넣었고, 실패면 진행 중이던 기록(_cur)이 남아 있다.
        trace = tracer.turns[-1] if status == "ok" and tracer.turns else tracer._cur
        tracer._cur = None
    result = (out or {}).get("result") or {}
    ops.record_turn(
        session_id=session_id, visitor_id=visitor_id, source=source[:20], channel=channel,
        turn=turn, query=message, status=status, elapsed=elapsed, result=result,
        trace=trace, error=error, first_status=first_status, inflight=inflight_at_start,
    )

    if status != "ok":
        reply = ERROR_REPLY.get(err_class) or ERROR_REPLY[status]
        return ChatResponse(reply=reply, kind="error", turn=turn)
    cards = [_to_card(p) for p in result.get("places", [])]
    return ChatResponse(
        reply=result.get("message", ""),
        kind=result.get("kind", "chat"),
        turn=turn,
        feed=cards or None,
    )


def _blocked(reason: str) -> ChatResponse:
    return ChatResponse(reply=guard.MESSAGES[reason], kind=f"blocked:{reason}", turn=0)


@app.post("/api/chat", response_model=ChatResponse)
async def chat(req: ChatRequest, request: Request,
               x_wh_source: str = Header(default="user"),
               x_wh_admin: str = Header(default="")) -> ChatResponse:
    ip = guard.client_ip(request.headers, request.client.host if request.client else "")
    reason = guard.check(ip, invite=request.cookies.get(guard.COOKIE),
                         admin=guard.is_admin(x_wh_admin))
    if reason:
        ops.record_block(reason, ip, req.visitor_id)
        return _blocked(reason)
    return await run_turn(session_id=req.session_id, message=req.message,
                          visitor_id=req.visitor_id, source=x_wh_source, channel="http")


@app.websocket("/ws/chat")
async def ws_chat(ws: WebSocket):
    """한 연결 = 한 브라우저 탭. 메시지마다 진행 이벤트를 흘려보내고 마지막에 결과를 보낸다.

    클라이언트 → {"session_id", "visitor_id", "message"}
    서버 → {"type": "status", "text"} … {"type": "result", ...ChatResponse}
    """
    await ws.accept()
    try:
        while True:
            data = await ws.receive_json()
            try:
                req = ChatRequest(**data)
            except Exception:
                await ws.send_json({"type": "result", **ERROR_REPLY_RESP})
                continue
            ip = guard.client_ip(ws.headers, ws.client.host if ws.client else "")
            reason = guard.check(ip, invite=ws.cookies.get(guard.COOKIE), admin=False)
            if reason:
                ops.record_block(reason, ip, req.visitor_id)
                await ws.send_json({"type": "result", **_blocked(reason).model_dump()})
                continue

            async def on_status(name: str, text: str):
                await ws.send_json({"type": "status", "step": name, "text": text})

            resp = await run_turn(session_id=req.session_id, message=req.message,
                                  visitor_id=req.visitor_id, source="user",
                                  channel="ws", on_status=on_status)
            await ws.send_json({"type": "result", **resp.model_dump()})
    except (WebSocketDisconnect, RuntimeError):
        # 탭을 닫으면 끊긴다. 진행 중인 턴은 run_turn 안에서 끝까지 돌고 기록된다.
        pass


ERROR_REPLY_RESP = {"reply": "요청 형식이 올바르지 않아요.", "kind": "error", "turn": 0, "feed": None}


@app.get("/api/invite")
def invite_status(request: Request) -> dict:
    return {"required": guard.invite_required(),
            "ok": guard.invite_ok(request.cookies.get(guard.COOKIE))}


@app.post("/api/invite")
def invite_enter(req: InviteRequest, response: Response) -> dict:
    if not guard.invite_ok(req.code.strip()):
        raise HTTPException(status_code=403, detail="초대 코드가 맞지 않아요")
    response.set_cookie(guard.COOKIE, req.code.strip(), max_age=60 * 60 * 24 * 30,
                        httponly=True, samesite="lax")
    return {"ok": True}


@app.post("/api/event")
async def event(req: EventRequest) -> dict:
    ops.record_event(req.session_id, req.visitor_id, req.type, req.turn, req.place)
    return {"ok": True}


@app.post("/api/reset")
async def reset(req: ResetRequest) -> dict:
    _sessions.pop(req.session_id, None)
    _last_seen.pop(req.session_id, None)
    return {"ok": True}


@app.post("/api/feedback")
async def feedback(req: FeedbackRequest) -> dict:
    ops.record_feedback(req.session_id, req.turn, req.place, req.value,
                        visitor_id=req.visitor_id)
    return {"ok": True}


@app.get("/healthz")
def healthz() -> dict:
    return {
        "ok": True,
        "revision": BUILD_SHA,
        "uptime_min": round((time.time() - ops.STARTED_AT) / 60, 1),
        "active_sessions": len(_sessions),
        "inflight": _inflight,
        "rss_mb": ops.rss_mb(),
        "tool_files": ops.dir_stats(TOOL_FILE_DIR),
        "janitor": {"on": JANITOR_ON, "session_ttl_min": SESSION_TTL_MIN,
                    "file_ttl_min": TOOL_FILE_TTL_MIN, **_janitor_stats},
        "cache": cache.summary(),
        # LLM 회로 차단 상태 — paused_sec > 0이면 지금 LLM을 부르지 않고 바로 안내 중
        "llm": {"paused_sec": max(0, round(_llm_pause["until"] - time.time())),
                "reason": _llm_pause["reason"], "pauses": _llm_pause["count"]},
    }


def _check_token(token: str) -> None:
    if not ADMIN_TOKEN or token != ADMIN_TOKEN:
        raise HTTPException(status_code=404)


@app.get("/api/admin/metrics")
def admin_metrics(token: str = Query(""), since_min: float = Query(0),
                  source: str | None = Query(None)) -> dict:
    _check_token(token)
    since = time.time() - since_min * 60 if since_min else 0.0
    return {
        "health": healthz(),
        "guard": guard.stats(),
        "metrics": ops.metrics(since=since, source=source),
        "recent": ops.recent(30),
    }


@app.get("/admin")
def admin(token: str = Query("")) -> FileResponse:
    _check_token(token)
    return FileResponse(Path(__file__).parent / "ops_web" / "admin.html")


@app.get("/")
def index() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


app.mount("/", StaticFiles(directory=WEB_DIR), name="web")
