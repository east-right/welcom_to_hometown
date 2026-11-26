"""facet 재생성 편차 — 후보·스니펫 고정, HyDE facet만 5회 재생성해 Cos / RRF(c) 안정성 측정.

고정(hybrid_cache): 후보명, 스니펫 concat, 매장 임베딩(place_vecs). → 재임베딩 안 함.
재생성: HyDE facet만 매 회차 새로 생성(llm_async, 파이프라인 그대로 temp=0)·재임베딩.
BM25(c 변형: kiwi 형태소 + 지역·업종어 제거)는 facet과 무관해 회차 간 고정.
지표: 풀 기준 Recall@15 (풀 정답 21개). 회차별 + 평균 + 최소~최대.

서비스 코드 미수정. 실행: python facet_variance.py
"""
import os, re, math, json, sys, asyncio, statistics, hashlib

from dotenv import load_dotenv
load_dotenv(r"C:\VSCode\wh_poc\.env"); os.environ["WH_LLM_BACKEND"] = "gemini"
HERE = os.path.dirname(os.path.abspath(__file__)); V5 = os.path.dirname(HERE)
sys.path.insert(0, V5)
from wh_poc.clients import llm_async, embed_texts
from wh_poc import prompts
from kiwipiepy import Kiwi

CACHE = os.path.join(HERE, "hybrid_cache.json")
KEEP = 15; ROUNDS = 5

def norm(s): return re.sub(r"[\s\-_()·.,'\"]", "", str(s)).lower()
def match(a, names): return next((n for n in names if norm(a) in norm(n) or norm(n) in norm(a)), None)
def cos(a, b):
    d = sum(x * y for x, y in zip(a, b)); na = math.sqrt(sum(x * x for x in a)); nb = math.sqrt(sum(x * x for x in b))
    return d / (na * nb) if na and nb else 0.0
def rank(places, score):
    idx = {n: i for i, n in enumerate(places)}
    return sorted(places, key=lambda n: (-score[n], idx[n]))
def ranks_of(order): return {n: i + 1 for i, n in enumerate(order)}

_kiwi = Kiwi()
def kiwi_tok(s): return [t.form for t in _kiwi.tokenize(str(s)) if t.tag[:2] in ("NN", "VV", "VA") or t.tag == "XR"]
REGION = {"창원", "마산", "귀산", "신림", "신림역", "가포", "합성동", "역"}
GENERIC = {"맛집", "추천", "추천해줘", "해줘", "식당", "주변", "근처", "좋은", "좋", "하기", "하",
           "있는", "있", "좀", "보이는", "보이", "카페", "커피"}
STOP = REGION | GENERIC

def bm25(concat_by_name, places, q_tok, k1=1.2, b=0.75):
    docs = {n: kiwi_tok(concat_by_name.get(n, "")) for n in places}
    corpus = {n: t for n, t in docs.items() if t}
    N = len(corpus)
    if N == 0: return {n: 0.0 for n in places}
    avgdl = sum(len(t) for t in corpus.values()) / N
    df = {}
    for t in corpus.values():
        for w in set(t): df[w] = df.get(w, 0) + 1
    qterms = list(dict.fromkeys(q_tok)); out = {}
    for n in places:
        toks = docs[n]
        if not toks or not qterms: out[n] = 0.0; continue
        tf = {}
        for w in toks: tf[w] = tf.get(w, 0) + 1
        dl = len(toks); s = 0.0
        for w in qterms:
            if w not in tf: continue
            idf = math.log(1 + (N - df.get(w, 0) + 0.5) / (df.get(w, 0) + 0.5))
            f = tf[w]
            s += idf * (f * (k1 + 1)) / (f + k1 * (1 - b + b * dl / avgdl))
        out[n] = s
    return out

def rrf(cos_order, bm_order, k):
    cr = ranks_of(cos_order); br = ranks_of(bm_order)
    places = cos_order
    return rank(places, {n: 1 / (k + cr[n]) + 1 / (k + br[n]) for n in places})

async def gen_facets(uq):
    try:
        f = json.loads(await llm_async(prompts.HYDE_MULTI.format(user_query=uq), json_mode=True))
        f = [x.strip() for x in f if isinstance(x, str) and x.strip()]
    except (json.JSONDecodeError, TypeError):
        f = []
    if not f:
        f = [(await llm_async(prompts.HYDE_REVIEW.format(user_query=uq))).strip() or uq]
    return f

def pool_recall(order, pool_ans):
    pos = ranks_of(order); hit = 0
    for a in pool_ans:
        n = match(a, order)
        if n and pos[n] <= KEEP: hit += 1
    return hit

async def main():
    cache = json.load(open(CACHE, encoding="utf-8"))
    # 풀 정답 + BM25(c) 고정 순위 precompute
    pool_ans = {}; bm_order = {}; Npool = 0
    for c in cache:
        q = c["question"]; places = c["places"]
        pa = [a for a in c["answer"] if match(a, places)]
        pool_ans[q] = pa; Npool += len(pa)
        bq = [t for t in kiwi_tok(c["user_query"]) if t not in STOP]
        bm_order[q] = rank(places, bm25(c["concat"], places, bq))
    print(f"[고정] 풀 정답 {Npool}개 / {len(cache)}질문. BM25(c)·place_vecs 고정, facet만 {ROUNDS}회 재생성.\n")

    rows = []  # (round, cos_hit, rrf_hit, facet_sig)
    for r in range(1, ROUNDS + 1):
        cos_hit = rrf_hit = 0; sigs = []
        for c in cache:
            q = c["question"]; places = c["places"]; pv = c["place_vecs"]
            facets = await gen_facets(c["user_query"])
            sigs.append(hashlib.md5("||".join(facets).encode()).hexdigest()[:6])
            fvecs = await embed_texts(facets)
            cos_sc = {n: (max(cos(f, pv[n]) for f in fvecs) if n in pv else -1.0) for n in places}
            cos_order = rank(places, cos_sc)
            rrf_order = rrf(cos_order, bm_order[q], 60)
            cos_hit += pool_recall(cos_order, pool_ans[q])
            rrf_hit += pool_recall(rrf_order, pool_ans[q])
        fsig = hashlib.md5("|".join(sigs).encode()).hexdigest()[:6]
        rows.append((r, cos_hit, rrf_hit, fsig))
        print(f"  회차 {r}: Cos {cos_hit}/{Npool}={cos_hit/Npool*100:.1f}%  |  RRF(c,k=60) {rrf_hit}/{Npool}={rrf_hit/Npool*100:.1f}%  (facet서명 {fsig})")

    cos_vals = [h / Npool * 100 for _, h, _, _ in rows]
    rrf_vals = [h / Npool * 100 for _, _, h, _ in rows]
    print(f"\n  === 요약 (풀 {Npool}개 기준 Recall@15) ===")
    print(f"  Cos 단독   : 평균 {statistics.mean(cos_vals):.1f}%  범위 {min(cos_vals):.1f}~{max(cos_vals):.1f}%  (표준편차 {statistics.pstdev(cos_vals):.2f})")
    print(f"  RRF(c,k=60): 평균 {statistics.mean(rrf_vals):.1f}%  범위 {min(rrf_vals):.1f}~{max(rrf_vals):.1f}%  (표준편차 {statistics.pstdev(rrf_vals):.2f})")
    uniq = len(set(fsig for _, _, _, fsig in rows))
    print(f"  facet 서명 고유값 {uniq}/{ROUNDS}  → {'회차마다 facet 달라짐' if uniq > 1 else '5회 모두 동일(temp=0 결정적)'}")

asyncio.run(main())
