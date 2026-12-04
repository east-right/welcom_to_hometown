"""리랭크 점수 방식 선택 (쿼리 통일판) — 쿼리를 HyDE facet으로 통일, 점수 방식만 비교.

이전 hybrid는 Cos=facet / BM25=user_query로 '쿼리'까지 달랐다. 여기선 쿼리를 HyDE facet 3개로
통일하고 점수 방식(Cos / BM25 / RRF / 가중합)만 바꾼다. hybrid_cache.json만으로 완전 오프라인·결정적.

모든 방법 쿼리 = HyDE facet 3개 (각 facet로 점수 내고 매장별 max).
서비스 코드 미수정. 실행: python hybrid_hyde.py
"""
import os, re, json, math, sys, statistics

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "hybrid_cache.json")
KEEP = 15

def norm(s): return re.sub(r"[\s\-_()·.,'\"]", "", str(s)).lower()
def match(a, names): return next((n for n in names if norm(a) in norm(n) or norm(n) in norm(a)), None)
def cos(a, b):
    d = sum(x * y for x, y in zip(a, b)); na = math.sqrt(sum(x * x for x in a)); nb = math.sqrt(sum(x * x for x in b))
    return d / (na * nb) if na and nb else 0.0
def rank(places, score):
    idx = {n: i for i, n in enumerate(places)}
    return sorted(places, key=lambda n: (-score[n], idx[n]))
def ranks_of(order): return {n: i + 1 for i, n in enumerate(order)}

from kiwipiepy import Kiwi
_kiwi = Kiwi()
def kiwi_tok(s): return [t.form for t in _kiwi.tokenize(str(s)) if t.tag[:2] in ("NN", "VV", "VA") or t.tag == "XR"]
REGION = {"창원", "마산", "귀산", "신림", "신림역", "가포", "합성동", "역"}
GENERIC = {"맛집", "추천", "추천해줘", "해줘", "식당", "주변", "근처", "좋은", "좋", "하기", "하",
           "있는", "있", "좀", "보이는", "보이", "카페", "커피"}
STOP = REGION | GENERIC

# ── Cos: facet별 cos 중 max (캐시 벡터) ──
def scores_cos(case):
    fv = case["facet_vecs"]; pv = case["place_vecs"]
    return {n: (max(cos(f, pv[n]) for f in fv) if n in pv else -1.0) for n in case["places"]}

# ── BM25: 매장 concat 문서에 facet 3개를 쿼리로, 매장별 max ──
def _bm25_corpus(case):
    docs = {n: kiwi_tok(case["concat"].get(n, "")) for n in case["places"]}
    corpus = {n: t for n, t in docs.items() if t}
    N = len(corpus)
    avgdl = (sum(len(t) for t in corpus.values()) / N) if N else 0
    df = {}
    for t in corpus.values():
        for w in set(t): df[w] = df.get(w, 0) + 1
    return docs, N, avgdl, df

def _bm25_one(docs, N, avgdl, df, places, qterms, k1=1.2, b=0.75):
    out = {}
    for n in places:
        toks = docs[n]
        if not toks or not qterms or N == 0: out[n] = 0.0; continue
        tf = {}
        for w in toks: tf[w] = tf.get(w, 0) + 1
        dl = len(toks); s = 0.0
        for w in dict.fromkeys(qterms):
            if w not in tf: continue
            idf = math.log(1 + (N - df.get(w, 0) + 0.5) / (df.get(w, 0) + 0.5))
            f = tf[w]
            s += idf * (f * (k1 + 1)) / (f + k1 * (1 - b + b * dl / avgdl))
        out[n] = s
    return out

def scores_bm25(case, strip_stop=False):
    docs, N, avgdl, df = _bm25_corpus(case)
    facet_qs = []
    for ftext in case["facets"]:
        q = kiwi_tok(ftext)
        if strip_stop: q = [t for t in q if t not in STOP]
        facet_qs.append(q)
    best = {n: 0.0 for n in case["places"]}
    for q in facet_qs:
        per = _bm25_one(docs, N, avgdl, df, case["places"], q)
        for n in case["places"]:
            if per[n] > best[n]: best[n] = per[n]
    return best

def scores_bm25_userq(case, strip_stop):
    """비교용 — 쿼리=user_query (이전 실험 방식)."""
    docs, N, avgdl, df = _bm25_corpus(case)
    q = kiwi_tok(case["user_query"])
    if strip_stop: q = [t for t in q if t not in STOP]
    return _bm25_one(docs, N, avgdl, df, case["places"], q)

# ── 결합 ──
def rank_rrf(case, cos_sc, bm_sc, k):
    cr = ranks_of(rank(case["places"], cos_sc)); br = ranks_of(rank(case["places"], bm_sc))
    return rank(case["places"], {n: 1 / (k + cr[n]) + 1 / (k + br[n]) for n in case["places"]})

def _minmax_over(d, keys):
    vals = [d[k] for k in keys]
    if not vals: return {k: 0.0 for k in d}
    lo, hi = min(vals), max(vals)
    return {k: (0.0 if k not in keys else (0.0 if hi == lo else (d[k] - lo) / (hi - lo))) for k in d}

def rank_wsum(case, cos_sc, bm_sc, alpha):
    have = [n for n in case["places"] if n in case["place_vecs"]]  # 후기 있는 매장만 정규화
    cn = _minmax_over(cos_sc, have); bn = _minmax_over(bm_sc, have); hs = set(have)
    sc = {n: (alpha * cn[n] + (1 - alpha) * bn[n]) if n in hs else -1.0 for n in case["places"]}
    return rank(case["places"], sc)

# ── 지표 (풀 21 / 전체 24 / MRR) ──
def evaluate(cache, ranker):
    N = sum(len(c["answer"]) for c in cache)
    Npool = sum(len([a for a in c["answer"] if match(a, c["places"])]) for c in cache)
    hit = pool_hit = 0; rr = 0.0; perq = []
    for c in cache:
        order = ranker(c); pos = ranks_of(order)
        pool_ans = [a for a in c["answer"] if match(a, c["places"])]
        mranks = []; in15 = 0; pin15 = 0
        for a in c["answer"]:
            n = match(a, order)
            if n:
                mranks.append(pos[n])
                if pos[n] <= KEEP: in15 += 1
        for a in pool_ans:
            n = match(a, order)
            if n and pos[n] <= KEEP: pin15 += 1
        hit += in15; pool_hit += pin15
        rr += (1.0 / min(mranks)) if mranks else 0.0
        perq.append({"q": c["question"], "first": (min(mranks) if mranks else None), "hit15": in15})
    return {"hit": hit, "N": N, "pool_hit": pool_hit, "Npool": Npool,
            "recall": hit / N, "pool_recall": pool_hit / Npool, "mrr": rr / len(cache), "perq": perq}


def main():
    cache = json.load(open(CACHE, encoding="utf-8"))
    N = sum(len(c["answer"]) for c in cache)
    Npool = sum(len([a for a in c["answer"] if match(a, c["places"])]) for c in cache)
    print(f"[캐시] {len(cache)}질문 / 전체 정답 {N} / 풀 정답 {Npool} (1개≈{100/Npool:.1f}%p). 쿼리=HyDE facet 통일.\n")

    cos_r = lambda c: rank(c["places"], scores_cos(c))
    def build(strip):
        bm = lambda c: rank(c["places"], scores_bm25(c, strip))
        rows = [("Cos 단독(기준선)", cos_r),
                (f"BM25 단독", bm)]
        for k in (10, 30, 60):
            rows.append((f"RRF k={k}", lambda c, k=k: rank_rrf(c, scores_cos(c), scores_bm25(c, strip), k)))
        for a in (0.2, 0.4, 0.6, 0.8):
            rows.append((f"가중합 α={a}", lambda c, a=a: rank_wsum(c, scores_cos(c), scores_bm25(c, strip), a)))
        return rows

    for strip, title in [(False, "A. 기본 (facet 쿼리 전체)"), (True, "B. 변형 (facet에서 지역·업종어 제거)")]:
        print("=" * 76); print(title); print("=" * 76)
        print(f"  {'방법':18} {'풀 R@15':>14} {'전체 R@15':>14} {'MRR':>7}")
        for name, r in build(strip):
            if name.startswith("Cos") and strip:  # Cos는 변형과 무관(스킵 표기)
                continue
            e = evaluate(cache, r)
            print(f"  {name:18} {e['pool_hit']:2}/{Npool}={e['pool_recall']*100:5.1f}% "
                  f"{e['hit']:2}/{N}={e['recall']*100:5.1f}% {e['mrr']:.3f}")
        print()

    # ── #4 이전 실험 비교: BM25 쿼리 user_query vs HyDE facet ──
    print("=" * 76); print("#4 BM25 쿼리 비교 (단독, kiwi 토크나이저)"); print("=" * 76)
    print(f"  {'BM25 쿼리':28} {'풀 R@15':>14} {'전체 R@15':>14} {'MRR':>7}")
    comps = [
        ("user_query (이전)", lambda c: rank(c["places"], scores_bm25_userq(c, False))),
        ("user_query − 지역/업종 (이전 c)", lambda c: rank(c["places"], scores_bm25_userq(c, True))),
        ("HyDE facet (이번)", lambda c: rank(c["places"], scores_bm25(c, False))),
        ("HyDE facet − 지역/업종 (이번 변형)", lambda c: rank(c["places"], scores_bm25(c, True))),
    ]
    for name, r in comps:
        e = evaluate(cache, r)
        print(f"  {name:28} {e['pool_hit']:2}/{Npool}={e['pool_recall']*100:5.1f}% "
              f"{e['hit']:2}/{N}={e['recall']*100:5.1f}% {e['mrr']:.3f}")

    # ── #3 순위 변화 사례 (Cos vs 가장 센 결합) ──
    print("\n" + "=" * 76); print("#3 순위 변화 (Cos vs BM25단독/HyDE facet)"); print("=" * 76)
    cos_pos = {}
    for c in cache:
        o = cos_r(c); p = ranks_of(o)
        for a in c["answer"]:
            n = match(a, o)
            if n: cos_pos[(c["question"], a)] = p[n]
    bm_r = lambda c: rank(c["places"], scores_bm25(c, False))
    shifts = []
    for c in cache:
        o = bm_r(c); p = ranks_of(o)
        for a in c["answer"]:
            n = match(a, o)
            if not n: continue
            r0 = cos_pos.get((c["question"], a))
            if r0 is None: continue
            cross = (r0 <= KEEP) != (p[n] <= KEEP)
            shifts.append((abs(p[n] - r0) + (100 if cross else 0), c["question"], a, r0, p[n]))
    shifts.sort(reverse=True)
    for _, q, a, r0, r in shifts[:5]:
        tag = "경계넘음" if (r0 <= KEEP) != (r <= KEEP) else ""
        print(f"  [{q[:16]:18}] {a:12} Cos {r0:2}위 → BM25(facet) {r:2}위 {tag}")

main()
