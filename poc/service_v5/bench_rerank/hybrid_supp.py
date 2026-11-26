"""보완 실험 — hybrid_result.md의 결과 검증·보완.

고정 캐시(hybrid_cache.json) 위에서만 계산한다. 라이브 수집·임베딩 없음(완전 결정적).
서비스 코드(wh_poc/)는 건드리지 않는다.

1. 가중합 검증: cos=-1 포함 여부, 정규화 분포, α 방향, 수정판(무후기 매장 정규화 제외).
2. BM25 공정성 변형 (a 지역·업종어 제거 / b kiwi 형태소 / c a+b) × (단독·RRF·가중합).
3. 질문별 방법별 맞힌 정답 수 + 첫 정답 순위.

※ 형태소 변형(b/c)에 kiwipiepy 필요(서비스 의존성 아님, 벤치 전용):
   uv pip install kiwipiepy
"""
import os, re, json, math, statistics

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "hybrid_cache.json")
KEEP = 15

# ── hybrid_bench.py와 동일한 헬퍼 ──
def norm(s): return re.sub(r"[\s\-_()·.,'\"]", "", str(s)).lower()
def match(a, names): return next((n for n in names if norm(a) in norm(n) or norm(n) in norm(a)), None)
def cos(a, b):
    d = sum(x * y for x, y in zip(a, b)); na = math.sqrt(sum(x * x for x in a)); nb = math.sqrt(sum(x * x for x in b))
    return d / (na * nb) if na and nb else 0.0
def regex_tok(s): return re.findall(r"[가-힣a-z0-9]+", str(s).lower())

# kiwi 형태소 (명사 NN* / 형용사 VA* / 동사 VV* / 어근 XR)
from kiwipiepy import Kiwi
_kiwi = Kiwi()
def kiwi_tok(s):
    return [t.form for t in _kiwi.tokenize(str(s)) if t.tag[:2] in ("NN", "VV", "VA") or t.tag == "XR"]

# 지역어·업종어 스톱리스트 (변형 a/c용). 세부 업종·속성어(피자/횟집/칼국수/부대찌개/고기집/바다/혼밥/감성)는 남긴다.
REGION = {"창원", "마산", "귀산", "신림", "신림역", "가포", "합성동", "역"}
GENERIC = {"맛집", "추천", "추천해줘", "해줘", "식당", "주변", "근처", "좋은", "좋", "하기", "하",
           "있는", "있", "좀", "보이는", "보이", "카페", "커피"}
STOP = REGION | GENERIC

def scores_cos(case):
    fv = case["facet_vecs"]; pv = case["place_vecs"]
    return {n: (max(cos(f, pv[n]) for f in fv) if n in pv else -1.0) for n in case["places"]}

def bm25(case, doc_tok, q_tok, k1=1.2, b=0.75):
    docs = {n: doc_tok(case["concat"].get(n, "")) for n in case["places"]}
    corpus = {n: t for n, t in docs.items() if t}
    N = len(corpus)
    if N == 0:
        return {n: 0.0 for n in case["places"]}
    avgdl = sum(len(t) for t in corpus.values()) / N
    df = {}
    for t in corpus.values():
        for w in set(t): df[w] = df.get(w, 0) + 1
    qterms = list(dict.fromkeys(q_tok))
    out = {}
    for n in case["places"]:
        toks = docs[n]
        if not toks or not qterms:
            out[n] = 0.0; continue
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

def rank(places, score):
    idx = {n: i for i, n in enumerate(places)}
    return sorted(places, key=lambda n: (-score[n], idx[n]))
def ranks_of(order): return {n: i + 1 for i, n in enumerate(order)}

def rank_rrf(case, cos_sc, bm_sc, k):
    cr = ranks_of(rank(case["places"], cos_sc)); br = ranks_of(rank(case["places"], bm_sc))
    return rank(case["places"], {n: 1 / (k + cr[n]) + 1 / (k + br[n]) for n in case["places"]})

def _minmax_over(d, keys):
    vals = [d[k] for k in keys]
    if not vals: return {k: 0.0 for k in d}
    lo, hi = min(vals), max(vals)
    out = {}
    for k in d:
        out[k] = 0.0 if k not in keys else (0.0 if hi == lo else (d[k] - lo) / (hi - lo))
    return out

def rank_wsum(case, cos_sc, bm_sc, alpha, fixed):
    """fixed=True면 무후기 매장(place_vecs 없음)을 정규화에서 제외하고 최하위로 고정."""
    if fixed:
        have = [n for n in case["places"] if n in case["place_vecs"]]
    else:
        have = list(case["places"])
    cn = _minmax_over(cos_sc, have); bn = _minmax_over(bm_sc, have)
    sc = {}
    haveset = set(have)
    for n in case["places"]:
        sc[n] = (alpha * cn[n] + (1 - alpha) * bn[n]) if n in haveset else -1.0
    return rank(case["places"], sc)

# ── 지표 ──
def evaluate(cache, ranker):
    N = sum(len(c["answer"]) for c in cache)
    ans_hit = case_hit = 0; rr_sum = 0.0; perq = []
    for c in cache:
        order = ranker(c); pos = ranks_of(order)
        mranks = []; in15 = 0; firstrank = None
        for a in c["answer"]:
            n = match(a, order); r = pos[n] if n else None
            if r is not None:
                mranks.append(r)
                if r <= KEEP: in15 += 1
        if mranks: firstrank = min(mranks)
        ans_hit += in15
        if in15 > 0: case_hit += 1
        rr_sum += (1.0 / min(mranks)) if mranks else 0.0
        perq.append({"q": c["question"], "n_ans": len(c["answer"]), "hit15": in15, "first": firstrank})
    return {"ans_hit": ans_hit, "N": N, "ans_recall": ans_hit / N,
            "case_hit": case_hit, "case_recall": case_hit / len(cache),
            "mrr": rr_sum / len(cache), "perq": perq}

def base_cos(cache): return lambda c: rank(c["places"], scores_cos(c))


def main():
    cache = json.load(open(CACHE, encoding="utf-8"))
    N = sum(len(c["answer"]) for c in cache)
    print(f"[캐시] {len(cache)}질문 / 정답 {N}개 (1개≈{100/N:.1f}%p)\n")

    # ───────── 1. 가중합 검증 ─────────
    print("=" * 74); print("1. 가중합 검증"); print("=" * 74)
    print("α 적용 방향: score = α·cos_norm + (1-α)·bm25_norm  (α가 cos에 곱해짐)")
    # α=1 → cos 순위와 동일? α=0 → bm25 순위와 동일? (현재 정규화 기준)
    c0 = cache[3]  # 가포
    cs, bs = scores_cos(c0), bm25(c0, regex_tok, regex_tok(c0["user_query"]))
    a1 = rank_wsum(c0, cs, bs, 1.0, fixed=False); a0 = rank_wsum(c0, cs, bs, 0.0, fixed=False)
    print(f"  검증(가포): α=1.0 top3={a1[:3]}  |  cos top3={rank(c0['places'], cs)[:3]}")
    print(f"  검증(가포): α=0.0 top3={a0[:3]}  |  bm25 top3={rank(c0['places'], bs)[:3]}")

    print("\n  [질문별] 무후기 매장 수, cos_norm 분포 (현재=cos -1포함 / 수정=무후기 제외)")
    print(f"  {'질문':20} {'무후기':>5} {'현재 cosN(min/med/max)':>26} {'수정 cosN(min/med/max)':>26}")
    for c in cache:
        cs = scores_cos(c)
        no_snip = sum(1 for n in c["places"] if n not in c["place_vecs"])
        cur = _minmax_over(cs, list(c["places"]))
        have = [n for n in c["places"] if n in c["place_vecs"]]
        fix = _minmax_over(cs, have)
        cv = sorted(cur[n] for n in c["places"])
        fv = sorted(fix[n] for n in have)
        def mmm(x): return f"{min(x):.2f}/{statistics.median(x):.2f}/{max(x):.2f}"
        print(f"  {c['question'][:20]:20} {no_snip:5} {mmm(cv):>26} {mmm(fv):>26}")

    print("\n  [가중합 recall@15] 현재 정규화 vs 수정 정규화")
    print(f"  {'α':>5} {'현재(cos -1포함)':>18} {'수정(무후기제외)':>18}")
    for al in (0.2, 0.4, 0.6, 0.8):
        cur = evaluate(cache, lambda c, a=al: rank_wsum(c, scores_cos(c), bm25(c, regex_tok, regex_tok(c["user_query"])), a, fixed=False))
        fix = evaluate(cache, lambda c, a=al: rank_wsum(c, scores_cos(c), bm25(c, regex_tok, regex_tok(c["user_query"])), a, fixed=True))
        print(f"  {al:5} {cur['ans_hit']:2}/{N}={cur['ans_recall']*100:5.1f}% MRR{cur['mrr']:.3f}  "
              f"{fix['ans_hit']:2}/{N}={fix['ans_recall']*100:5.1f}% MRR{fix['mrr']:.3f}")

    # ───────── 2. BM25 공정성 변형 ─────────
    print("\n" + "=" * 74); print("2. BM25 공정성 변형 (a 지역·업종어 제거 / b kiwi 형태소 / c a+b)"); print("=" * 74)
    def q_base(c):  return regex_tok(c["user_query"])
    def q_a(c):     return [t for t in regex_tok(c["user_query"]) if t not in STOP]
    def q_b(c):     return kiwi_tok(c["user_query"])
    def q_c(c):     return [t for t in kiwi_tok(c["user_query"]) if t not in STOP]
    variants = [
        ("기존 (regex, 원쿼리)", regex_tok, q_base),
        ("(a) 지역·업종어 제거", regex_tok, q_a),
        ("(b) kiwi 형태소", kiwi_tok, q_b),
        ("(c) a+b", kiwi_tok, q_c),
    ]
    print(f"  {'변형':22} {'BM25단독':>14} {'RRF k=60':>14} {'가중합α0.6(수정)':>18}")
    for name, dtok, qfn in variants:
        bm_only = evaluate(cache, lambda c, d=dtok, q=qfn: rank(c["places"], bm25(c, d, q(c))))
        rrf = evaluate(cache, lambda c, d=dtok, q=qfn: rank_rrf(c, scores_cos(c), bm25(c, d, q(c)), 60))
        ws = evaluate(cache, lambda c, d=dtok, q=qfn: rank_wsum(c, scores_cos(c), bm25(c, d, q(c)), 0.6, fixed=True))
        print(f"  {name:22} {bm_only['ans_hit']:2}/{N}={bm_only['ans_recall']*100:4.1f}%  "
              f"{rrf['ans_hit']:2}/{N}={rrf['ans_recall']*100:4.1f}%  "
              f"{ws['ans_hit']:2}/{N}={ws['ans_recall']*100:4.1f}%")
    # 변형 a에서 질문별 쿼리 토큰(지역·업종 제거 후) — 빈 쿼리 확인용
    print("\n  [변형 a] 제거 후 남은 쿼리 토큰:")
    for c in cache:
        print(f"    {c['question'][:20]:20} → {q_a(c)}")

    # ───────── 3. 질문별 방법별 (맞힌 정답 수 / 첫 정답 순위) ─────────
    print("\n" + "=" * 74); print("3. 질문별 방법별 — 맞힌 정답 수(@15) / 첫 정답 순위"); print("=" * 74)
    methods = [
        ("Cos", lambda c: rank(c["places"], scores_cos(c))),
        ("BM25", lambda c: rank(c["places"], bm25(c, regex_tok, regex_tok(c["user_query"])))),
        ("RRF60", lambda c: rank_rrf(c, scores_cos(c), bm25(c, regex_tok, regex_tok(c["user_query"])), 60)),
        ("Wsum0.6fix", lambda c: rank_wsum(c, scores_cos(c), bm25(c, regex_tok, regex_tok(c["user_query"])), 0.6, fixed=True)),
    ]
    evals = {name: evaluate(cache, r) for name, r in methods}
    hdr = f"  {'질문':22} {'정답':>4} " + " ".join(f"{n:>12}" for n, _ in methods)
    print(hdr)
    for i, c in enumerate(cache):
        row = f"  {c['question'][:22]:22} {len(c['answer']):4} "
        for name, _ in methods:
            pq = evals[name]["perq"][i]
            fr = pq["first"] if pq["first"] is not None else "-"
            row += f"{str(pq['hit15'])+'/'+str(pq['n_ans'])+' @'+str(fr):>12} "
        print(row)
    # 하이브리드가 cos보다 나은 질문
    print("\n  [하이브리드>Cos 질문] (hit15 기준)")
    found = False
    for i, c in enumerate(cache):
        cos_h = evals["Cos"]["perq"][i]["hit15"]
        for name in ("BM25", "RRF60", "Wsum0.6fix"):
            if evals[name]["perq"][i]["hit15"] > cos_h:
                print(f"    {c['question'][:22]:22} Cos {cos_h} < {name} {evals[name]['perq'][i]['hit15']}")
                found = True
    if not found:
        print("    없음 — 모든 질문에서 하이브리드가 Cos를 초과하지 못함(동률 이하).")

main()
