"""Layer 1 — 외부 클라이언트.

각 API를 감싸는 얇은 래퍼. 툴로 노출하지 않는다.
  llm_async     유틸 LLM 비동기 호출
  embed_texts   텍스트 임베딩 (리랭크용)
  kakao_keyword / kakao_all   카카오 로컬 검색
  in_same_region  구(區) 단위 지역 일치 판정
  naver_search  네이버 블로그/뉴스/웹문서 검색
  scrape_urls   본문 병렬 크롤 (+ 협찬 판정)
"""

import asyncio
import itertools
import os
import re
import time
from urllib.parse import quote, urlparse

import httpx
import lxml.etree
import lxml.html
import requests
from google import genai
from google.genai import errors, types

from . import cache
from .core import (
    FAIL_PREFIX,
    KAKAO_SEM,
    LLM_SEM,
    NAVER_SEM,
    SCRAPE_SEM,
    strip_tags,
    track,
)

UTIL_MODEL = os.getenv("WH_UTIL_MODEL", "gemini-3.1-flash-lite")

# 유틸 LLM 백엔드 스왑 — 기본은 호스티드 Gemini. WH_LLM_BACKEND=local이면 유틸
# LLM(llm_async: HyDE·이름추출·요약·포매터)을 vLLM(OpenAI 호환)으로 라우팅한다.
# 에이전트 LLM은 agent.AGENT_BACKEND(WH_AGENT_BACKEND)로 별도 스왑한다 — 툴은 Gemini,
# 메인 에이전트만 로컬처럼 독립 전환이 가능하다. 임베딩은 항상 Gemini(아래 _client).
# env를 안 주면 현행(gemini)과 100% 동일하게 동작한다.
LLM_BACKEND = os.getenv("WH_LLM_BACKEND", "gemini").lower()
LOCAL_MODEL = os.getenv("WH_LOCAL_MODEL", "")           # 예: openai/Qwen/Qwen3.8-27B-FP8
LOCAL_API_BASE = os.getenv("WH_LOCAL_API_BASE", "")     # 예: https://<pod>-8000.proxy.runpod.net/v1
LOCAL_API_KEY = os.getenv("WH_LOCAL_API_KEY", "EMPTY")  # vLLM은 보통 키 검사를 안 한다

# 임베딩은 백엔드와 무관하게 Gemini를 쓰므로 GOOGLE_API_KEY는 항상 필요하다.
_client = genai.Client(api_key=os.environ["GOOGLE_API_KEY"])

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)

# 본문 영역 후보(우선순위 순). lxml xpath — BeautifulSoup 대비 파싱이 10배+ 빠르다.
_BODY_XPATHS = [
    '//div[contains(@class, "se-main-container")]',  # 네이버 스마트에디터 ONE
    '//*[@id="postViewArea"]',                       # 네이버 구버전 에디터
    '//div[@id="post-view"]',
    "//article",                                     # 일반 웹페이지
    "//main",
]


# ---------------------------------------------------------------- LLM


@track("llm")
async def llm_async(
    prompt: str, *, json_mode: bool = False, temperature: float = 0.0
) -> str:
    """유틸 LLM 비동기 호출. 병렬 처리용. 백엔드는 WH_LLM_BACKEND로 스왑한다."""
    async with LLM_SEM:
        if LLM_BACKEND == "local":
            return await _llm_local(prompt, json_mode=json_mode, temperature=temperature)
        return await _llm_gemini(prompt, json_mode=json_mode, temperature=temperature)


async def _llm_gemini(prompt: str, *, json_mode: bool, temperature: float) -> str:
    config = types.GenerateContentConfig(temperature=temperature)
    if json_mode:
        config.response_mime_type = "application/json"
    resp = await _client.aio.models.generate_content(
        model=UTIL_MODEL, contents=prompt, config=config
    )
    return resp.text


# 로컬 LLM 호출별 서빙 지연 지표(스트리밍 계측). eval이 케이스마다 pop해서 비운다.
#   ttft  첫 토큰까지(prefill 지배)   e2el  전체(첫→마지막)
#   tpot  토큰당 decode 시간 = (e2el-ttft)/(out_tok-1)   out_tok  출력 토큰 수
_LLM_LAT: list[dict] = []


def pop_llm_latency() -> list[dict]:
    """누적된 로컬 LLM 지연 기록을 반환하고 비운다."""
    global _LLM_LAT
    recs, _LLM_LAT = _LLM_LAT, []
    return recs


async def _llm_local(prompt: str, *, json_mode: bool, temperature: float) -> str:
    """vLLM OpenAI 호환 엔드포인트 호출. 에이전트의 LiteLlm과 같은 litellm을 쓴다
    (새 의존성 없음). json_mode는 OpenAI식 response_format으로 매핑한다.

    스트리밍으로 받아 첫/마지막 토큰 시각을 재고 TTFT·E2EL·TPOT·출력토큰을 _LLM_LAT에
    기록한다(로컬 서빙 지연 계측). 스트리밍이라도 최종 텍스트는 동일하게 합쳐 반환한다.

    Qwen3 같은 추론 모델은 기본으로 답 앞에 <think> 사고과정을 붙인다. 유틸 LLM은
    HyDE 문서·요약처럼 '결과 텍스트'만 필요하므로 chat_template_kwargs로 thinking을 꺼
    Gemini(비추론)와 같은 형태의 출력을 받는다. thinking 미지원 모델은 이 인자를 무시한다."""
    import litellm

    kwargs = {
        "model": LOCAL_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": temperature,
        "api_base": LOCAL_API_BASE or None,
        "api_key": LOCAL_API_KEY or None,
        "extra_body": {"chat_template_kwargs": {"enable_thinking": False}},
        "stream": True,
        "stream_options": {"include_usage": True},  # 마지막 청크에 usage 실림
    }
    if json_mode:
        kwargs["response_format"] = {"type": "json_object"}

    t0 = time.perf_counter()
    ttft = None
    parts: list[str] = []
    usage = None
    resp = await litellm.acompletion(**kwargs)
    async for chunk in resp:
        if getattr(chunk, "usage", None):        # usage 전용 청크는 choices가 빔
            usage = chunk.usage
        try:
            delta = chunk.choices[0].delta.content
        except (IndexError, AttributeError):
            delta = None
        if delta:
            if ttft is None:
                ttft = time.perf_counter() - t0
            parts.append(delta)
    e2el = time.perf_counter() - t0
    if ttft is None:
        ttft = e2el

    out_tok = getattr(usage, "completion_tokens", 0) or 0
    _LLM_LAT.append({
        "ttft": ttft,
        "e2el": e2el,
        "out_tok": out_tok,
        "tpot": (e2el - ttft) / (out_tok - 1) if out_tok > 1 else 0.0,
        "tps": out_tok / e2el if e2el else 0.0,
    })
    return "".join(parts)


# ---------------------------------------------------------------- 임베딩

EMBED_MODEL = os.getenv("WH_EMBED_MODEL", "gemini-embedding-001")
EMBED_DIM = 768  # 3072 기본에서 축소 — 벡터가 가벼워지고 코사인도 빨라진다

# 임베딩 쿼터(global_embed_content_requests_per_minute_per_base_model)는 전 고객이
# 공유하는 글로벌 RPM 풀이다. 배치를 딜레이 없이 gather로 동시에 쏘면 순간 요청률이
# 튀어 429가 난다. 두 겹으로 막는다:
#   ① 페이싱   — 요청 간 최소 간격(1/RPS)을 강제해 버스트를 눌러 우리 기여분을 줄인다.
#   ② 백오프   — 그래도 429가 나면(공유 풀이라 우리 밖 트래픽으로도 남) 지수 백오프로
#                물러났다 재시도해 케이스를 통째로 실패시키지 않는다.
EMBED_RPS = float(os.getenv("WH_EMBED_RPS", "6"))         # 초당 임베딩 요청 상한
EMBED_MAX_RETRY = int(os.getenv("WH_EMBED_MAX_RETRY", "5"))
_embed_gate = asyncio.Lock()
_embed_next = 0.0  # 다음 요청 허용 시각(event loop monotonic clock)


async def _embed_pace() -> None:
    """요청 사이에 최소 1/RPS 간격을 둔다. 동시 배치도 이 게이트로 줄세운다."""
    global _embed_next
    async with _embed_gate:
        now = asyncio.get_event_loop().time()
        if now < _embed_next:
            await asyncio.sleep(_embed_next - now)
            now = _embed_next
        _embed_next = now + 1.0 / EMBED_RPS


@track("embed")
async def embed_texts(texts: list[str]) -> list[list[float]]:
    """텍스트 목록을 임베딩 벡터로. 100개씩 배치로 병렬 호출한다.

    RAG처럼 저장해두는 게 아니라, 한 요청 안에서 리랭크에 쓰고 버리는 일회성 벡터다.
    """
    if not texts:
        return []

    async def one_batch(batch: list[str]) -> list[list[float]]:
        for attempt in range(EMBED_MAX_RETRY):
            await _embed_pace()
            try:
                async with LLM_SEM:
                    resp = await _client.aio.models.embed_content(
                        model=EMBED_MODEL,
                        contents=batch,
                        config=types.EmbedContentConfig(
                            output_dimensionality=EMBED_DIM
                        ),
                    )
                return [e.values for e in resp.embeddings]
            except errors.APIError as e:
                if e.code != 429 or attempt + 1 == EMBED_MAX_RETRY:
                    raise
                await asyncio.sleep(2**attempt)  # 1, 2, 4, 8초…

    chunks = [texts[i : i + 100] for i in range(0, len(texts), 100)]
    batched = await asyncio.gather(*[one_batch(c) for c in chunks])
    return [v for b in batched for v in b]


# ---------------------------------------------------------------- 카카오

@track("kakao")
def kakao_keyword(
    query: str,
    page: int = 1,
    category_code: str = "",
    x: str | float | None = None,
    y: str | float | None = None,
    radius: int | None = None,
) -> tuple[list[dict], bool]:
    """카카오 로컬 키워드 검색 1페이지. (결과, is_end) 반환.

    카카오는 상호명·카테고리·태그 문자열 매칭이라 서술형 검색어에 약하다.
    페이지당 15개, 전체 노출 가능 문서는 45개가 상한.

    x, y를 주면 그 좌표 기준으로 검색하고 응답에 distance(m)가 붙는다.
    """
    params = {"query": query, "size": 15, "page": page}
    if category_code:
        # 카카오는 단일 코드만 받는다. 여러 개가 오면 첫 번째만.
        params["category_group_code"] = category_code.split(",")[0].strip()
    if x is not None and y is not None:
        params["x"] = str(x)
        params["y"] = str(y)
        if radius:
            params["radius"] = min(int(radius), 20000)

    resp = requests.get(
        "https://dapi.kakao.com/v2/local/search/keyword.json",
        headers={"Authorization": f"KakaoAK {os.environ['KAKAO_REST_API_KEY']}"},
        params=params,
        timeout=5,
    )
    resp.raise_for_status()
    body = resp.json()

    places = [
        {
            "id": d["id"],
            "name": d["place_name"],
            "category": d["category_name"],
            "address": d["road_address_name"] or d["address_name"],
            "phone": d.get("phone", ""),
            "url": d["place_url"],
            "x": float(d["x"]),
            "y": float(d["y"]),
            "distance": int(d["distance"]) if d.get("distance") else None,
            "source": "kakao_local",
        }
        for d in body["documents"]
    ]
    return places, body["meta"]["is_end"]


def kakao_all(
    query: str, category_code: str = "", x=None, y=None, radius=None
) -> list[dict]:
    """카카오가 노출 가능한 만큼(최대 45개) 전부 받는다.
    페이지당 15개 × 최대 3페이지. is_end면 조기 종료."""
    places, seen = [], set()
    for page in (1, 2, 3):
        batch, is_end = kakao_keyword(
            query, page=page, category_code=category_code, x=x, y=y, radius=radius
        )
        for p in batch:
            if p["id"] not in seen:
                seen.add(p["id"])
                places.append(p)
        if is_end:
            break
    return places


# ---------------------------------------------------------------- 수확 보강 (지역 일치 판정)

def in_same_region(place: dict, base: list[dict]) -> bool:
    """place가 base(카카오 결과)와 같은 구(區)에 있는지.

    웹수확에는 다른 지역이 섞인다 — '가포' 검색에 청주 흥덕구 '가포산로' 리스트가
    딸려오는 식. 도로명 접두로 걸러보면 지역마다 도로명 구성이 달라 일관되지 않아
    구 단위만 본다.
    """
    parts = place["address"].split()
    if len(parts) < 3:
        return False
    base_gu = {b["address"].split()[2] for b in base if len(b["address"].split()) > 2}
    return parts[2] in base_gu


# ---------------------------------------------------------------- 크롤링

# 협찬/체험단 판정용. 내돈내산 후기는 자기 사진을 올려 이미지가 네이버(pstatic)에 재호스팅되지만,
# 협찬 배지는 대행사 서버(레뷰·리뷰노트 등)에서 들고 와 첫 사진 URL이 비네이버다.
_STICKER_HOSTS = ("storep-phinf", "simg.pstatic", "ssl.pstatic", "dthumb")  # 이모티콘·지도카드
_SPONSOR_WORDS = ("협찬", "소정의", "원고료", "제공받", "대가를", "업체로부터", "지원받", "고료를")


def _is_sponsored(doc) -> bool:
    """네이버 블로그 글이 협찬/체험단인지 추정한다(doc은 lxml 엘리먼트).

    스티커·지도카드를 건너뛴 '첫 사진'의 도메인이 네이버(pstatic/naver)가 아니면 협찬으로 본다
    (배지를 대행사 서버에서 불러온 경우). 본문 앞부분의 고지 문구도 함께 본다.
    """
    cont = doc
    for xp in _BODY_XPATHS:
        nodes = doc.xpath(xp)
        if nodes:
            cont = nodes[0]
            break

    for img in cont.xpath(".//img"):
        u = img.get("data-lazy-src") or img.get("src") or img.get("data-src") or ""
        if u.startswith("//"):
            u = "https:" + u
        dom = urlparse(u).netloc
        if not dom or any(h in dom for h in _STICKER_HOSTS):
            continue  # 이모티콘·카드는 사진이 아니므로 건너뛴다
        if "pstatic" not in dom and "naver" not in dom:
            return True  # 첫 사진이 비네이버 → 협찬 배지
        break  # 첫 사진이 네이버 → 사진 신호로는 정상

    return any(w in cont.text_content()[:600] for w in _SPONSOR_WORDS)


def _extract_body(html: str, max_chars: int) -> dict:
    """HTML에서 본문 텍스트와 협찬 여부를 뽑는다. 파서는 raw lxml — 파싱·텍스트추출을 C에서
    해 BeautifulSoup보다 10배+ 빠르고 GIL을 풀어줘 to_thread에서 실제 병렬로 돈다."""
    # 빈 응답·깨진 문서는 예외 대신 실패 문자열로 돌려준다 (scrape_urls의 약속: 예외를 던지지 않음).
    # 카카오 장애 주입 훈련에서 대체 경로가 평소 안 긁던 URL을 긁다가 빈 응답을 만나
    # lxml ParserError("Document is empty")로 턴 7건이 통째로 실패한 것을 막는다.
    if not html or not html.strip():
        return {"text": f"{FAIL_PREFIX}빈 문서", "sponsored": False}
    try:
        doc = lxml.html.fromstring(html)
    except (lxml.etree.ParserError, ValueError) as e:
        return {"text": f"{FAIL_PREFIX}파싱 실패: {type(e).__name__}", "sponsored": False}
    sponsored = _is_sponsored(doc)  # 태그 정리 전에 이미지·고지 판정
    for tag in doc.xpath("//script | //style | //nav | //footer"):
        tag.getparent().remove(tag)

    text = ""
    for xp in _BODY_XPATHS:
        nodes = doc.xpath(xp)
        if nodes:
            candidate = re.sub(r"\s+", " ", nodes[0].text_content()).strip()
            if len(candidate) > 150:
                text = candidate
                break
    if not text:
        body = doc.xpath("//body")
        text = re.sub(r"\s+", " ", (body[0] if body else doc).text_content()).strip()

    if len(text) < 150:
        return {"text": f"{FAIL_PREFIX}본문 추출 실패", "sponsored": sponsored}
    return {"text": text[:max_chars] if max_chars else text, "sponsored": sponsored}


async def scrape_urls(urls: list[str], max_chars: int = 0) -> list[dict]:
    """URL 병렬 크롤링 → [{'url', 'text', 'sponsored'}].

    실패해도 예외를 던지지 않고 text에 FAIL_PREFIX로 시작하는 문자열을 담는다.
    sponsored는 네이버 블로그 협찬 추정 플래그(블로그가 아니면 의미 없음).
    max_chars가 0이면 본문 전체를 담는다.
    """

    @track("scrape")
    async def fetch_one(client: httpx.AsyncClient, url: str) -> dict:
        m = re.search(r"blog\.naver\.com/([^/?]+)/(\d+)", url)
        target = (
            f"https://blog.naver.com/PostView.naver?blogId={m.group(1)}&logNo={m.group(2)}"
            if m
            else url
        )

        async with SCRAPE_SEM:
            try:
                resp = await client.get(target)
                resp.raise_for_status()
            except httpx.HTTPError as e:
                return {"text": f"{FAIL_PREFIX}열기 실패: {type(e).__name__}", "sponsored": False}

        # 파싱(CPU 바운드)은 to_thread로 빼 이벤트 루프를 막지 않는다.
        return await asyncio.to_thread(_extract_body, resp.text, max_chars)

    # 요청 간 캐시: 같은 글은 다시 긁지 않는다. 실패(FAIL_PREFIX)는 저장하지 않아 다음에 재시도된다.
    results: list[dict | None] = [cache.get("scrape", f"{max_chars}|{u}") for u in urls]
    todo = [i for i, r in enumerate(results) if r is None]
    if todo:
        async with httpx.AsyncClient(
            headers={"User-Agent": _USER_AGENT}, timeout=6.0, follow_redirects=True
        ) as client:
            fetched = await asyncio.gather(*(fetch_one(client, urls[i]) for i in todo))
        for i, d in zip(todo, fetched):
            results[i] = d
            if not d["text"].startswith(FAIL_PREFIX):
                cache.put("scrape", f"{max_chars}|{urls[i]}", d)

    return [{"url": u, **d} for u, d in zip(urls, results)]


# ---------------------------------------------------------------- 네이버 검색

# 검색 키 — 2번째 키(NAVER_CLIENT_ID_2)가 있으면 라운드로빈으로 부하를 나눈다.
# 429는 앱 키당 걸리므로 키를 번갈아 쓰면 각 키가 자기 한도 안에 머물러 재시도가 준다.
_NAVER_KEYS = [(os.environ["NAVER_CLIENT_ID"], os.environ["NAVER_CLIENT_SECRET"])]
if os.getenv("NAVER_CLIENT_ID_2") and os.getenv("NAVER_CLIENT_SECRET_2"):
    _NAVER_KEYS.append(
        (os.environ["NAVER_CLIENT_ID_2"], os.environ["NAVER_CLIENT_SECRET_2"])
    )
_naver_cycle = itertools.cycle(_NAVER_KEYS)


@track("naver")
async def naver_search(
    query: str, kind: str = "blog", display: int = 10, sort: str = "sim"
) -> tuple[list[dict], str]:
    """네이버 검색 API 비동기 호출.

    blog / news / webkr 모두 응답 구조가 같아 하나로 처리한다.
    kind: 'blog'(블로그) / 'news'(뉴스) / 'webkr'(웹문서)
    sort: 'sim'(정확도) / 'date'(최신). webkr은 sort를 무시한다.

    키가 여러 개면 호출·재시도마다 라운드로빈해 429를 분산한다.
    반환: (결과 리스트, 상태). 상태는 'ok' / 'empty' / '429'
    """
    async with NAVER_SEM:
        for attempt in range(3):
            cid, csec = next(_naver_cycle)  # 호출·재시도마다 키 교대
            try:
                async with httpx.AsyncClient(timeout=5) as client:
                    resp = await client.get(
                        f"https://openapi.naver.com/v1/search/{kind}",
                        headers={
                            "X-Naver-Client-Id": cid,
                            "X-Naver-Client-Secret": csec,
                        },
                        params={"query": query, "display": display, "sort": sort},
                    )
            except httpx.TransportError:
                # connect/read 타임아웃 등 일시적 전송 오류 — 부하가 몰리면 간헐 발생한다.
                # 한 콜의 타임아웃이 쿼리 전체를 죽이지 않도록 흡수하고 다음 키로 재시도,
                # 다 실패하면 빈 결과로 degrade한다(수집이 그만큼 얕아질 뿐).
                if attempt + 1 < 3:
                    await asyncio.sleep(0.3 * (attempt + 1))
                    continue
                return [], "error"
            if resp.status_code == 429:
                # 429는 키(앱)당 걸리므로, 아직 안 써본 키가 남았으면 sleep 없이 즉시
                # 다른 키로 재시도한다. 모든 키가 429일 때만(=진짜 과부하) 백오프한다.
                if attempt + 1 < len(_NAVER_KEYS):
                    continue
                await asyncio.sleep(0.5 * (attempt + 1))
                continue
            if resp.status_code == 401 and len(_NAVER_KEYS) > 1:
                # 스코프 없는/잘못된 키 — 크래시 말고 다음 키로 교대 재시도
                continue
            resp.raise_for_status()
            break
        else:
            return [], "429"

    items = resp.json().get("items", [])
    if not items:
        return [], "empty"

    return [
        {
            "title": strip_tags(i.get("title", "")),
            "description": strip_tags(i.get("description", "")),
            "link": i.get("link", ""),
            "date": i.get("postdate", "") or i.get("pubDate", ""),
        }
        for i in items
    ], "ok"


def _naver_category(cat: str) -> str:
    """네이버 지역 검색 카테고리('한식>국밥', '카페,디저트')를 카카오 형식
    ('음식점 > 한식 > 국밥')에 가깝게 맞춘다. 도메인 판정(_domain)·프랜차이즈 판정이
    카카오 형식을 전제로 하기 때문이다."""
    segs = [c.strip() for c in cat.replace(",", ">").split(">") if c.strip()]
    if any("카페" in c for c in segs):
        return " > ".join(["음식점", "카페", *segs])
    if any(k in cat for k in ("명소", "관광", "문화", "공원", "박물관", "전시", "여행")):
        return " > ".join(["관광명소", *segs])
    return " > ".join(["음식점", *segs])


@track("naver")
async def naver_local(query: str, display: int = 5) -> list[dict]:
    """네이버 지역 검색 — 카카오 로컬이 장애일 때 쓰는 대체 경로.

    네이버 지역 검색은 한 번에 최대 5개라 카카오(최대 45개)보다 후보가 훨씬 적다.
    그래서 평소엔 쓰지 않고, 카카오가 실패했을 때 '아무것도 못 주는 것'보다 나은
    차선으로만 쓴다. 반환 형식은 kakao_keyword와 같다(source='naver_local').
    """
    async with NAVER_SEM:
        for _ in range(len(_NAVER_KEYS) + 1):
            cid, csec = next(_naver_cycle)
            try:
                async with httpx.AsyncClient(timeout=5) as client:
                    resp = await client.get(
                        "https://openapi.naver.com/v1/search/local.json",
                        headers={"X-Naver-Client-Id": cid, "X-Naver-Client-Secret": csec},
                        params={"query": query, "display": min(display, 5), "sort": "random"},
                    )
            except httpx.TransportError:
                continue
            if resp.status_code == 200:
                break
            if resp.status_code in (401, 429):
                continue
            return []
        else:
            return []

    places = []
    for i in resp.json().get("items", []):
        name = strip_tags(i.get("title", ""))
        address = i.get("address") or i.get("roadAddress", "")
        try:  # 좌표는 WGS84 × 10^7 정수 문자열
            x, y = int(i["mapx"]) / 1e7, int(i["mapy"]) / 1e7
        except (KeyError, ValueError):
            x = y = None
        if not name or not address:
            continue
        places.append({
            "id": f"naver:{name}|{address}",
            "name": name,
            "category": _naver_category(i.get("category", "")),
            "address": address,
            "phone": i.get("telephone", ""),
            "url": f"https://map.naver.com/p/search/{quote(' '.join([*address.split()[1:2], name]))}",
            "x": x,
            "y": y,
            "distance": None,
            "source": "naver_local",
        })
    return places


async def daum_blog(
    query: str, display: int = 10, sort: str = "accuracy"
) -> tuple[list[dict], str]:
    """daum_blog_live + 요청 간 캐시. 정상(ok/empty) 결과만 저장하고 오류·429는 저장하지 않는다."""
    key = f"{query}|{display}|{sort}"
    hit = cache.get("daum", key)
    if hit is not None:
        return hit[0], hit[1]
    docs, status = await daum_blog_live(query, display, sort)
    if status in ("ok", "empty"):
        cache.put("daum", key, [docs, status])
    return docs, status


async def daum_blog_live(
    query: str, display: int = 10, sort: str = "accuracy"
) -> tuple[list[dict], str]:
    """카카오(다음) 블로그 검색. 카카오 REST 키를 그대로 쓴다.

    같은 상호명이라도 네이버와 인덱스가 달라 잡히는 글이 다르다 — 로컬 노포는 다음
    쪽이 더 풍부한 경우가 많다. naver_search와 같은 (결과, 상태) 형태로 반환한다.
    sort: 'accuracy'(정확도) / 'recency'(최신). size 최대 50.
    """
    async with KAKAO_SEM:
        try:
            async with httpx.AsyncClient(timeout=5) as client:
                resp = await client.get(
                    "https://dapi.kakao.com/v2/search/blog",
                    headers={"Authorization": f"KakaoAK {os.environ['KAKAO_REST_API_KEY']}"},
                    params={"query": query, "size": display, "sort": sort},
                )
        except httpx.TransportError:
            return [], "error"

    if resp.status_code != 200:
        return [], str(resp.status_code)
    docs = resp.json().get("documents", [])
    if not docs:
        return [], "empty"

    return [
        {
            "title": strip_tags(d.get("title", "")),
            "description": strip_tags(d.get("contents", "")),
            "link": d.get("url", ""),
            "date": d.get("datetime", ""),
        }
        for d in docs
    ], "ok"
