"""리랭크 결합 방식 비교 — Cos 단독 / BM25 단독 / RRF / 정규화 가중합.

설계:
  - 서비스 코드(wh_poc/)는 건드리지 않는다. 비교 전용 벤치.
  - rerank_bench.py의 스니펫 수집(gather_snips)·정답 매칭(norm/match)·Recall 계산을 그대로 재사용.
  - 질문별 후보·스니펫·HyDE facet·임베딩을 '한 번만' 만들어 hybrid_cache.json에 캐싱.
    4가지 방법을 모두 같은 캐시 위에서 계산 → LLM/검색 비결정성 제거(완전 결정적·재실행 무료).

실행:
  python hybrid_bench.py            # 캐시 있으면 그걸로 계산, 없으면 빌드 후 계산
  python hybrid_bench.py --rebuild  # 캐시 새로 빌드(라이브 수집+LLM+임베딩, Gemini 필요)
"""
import asyncio, os, re, math, json, sys, statistics

from dotenv import load_dotenv
load_dotenv(r"C:\VSCode\wh_poc\.env"); os.environ["WH_LLM_BACKEND"] = "gemini"

HERE = os.path.dirname(os.path.abspath(__file__))   # bench_rerank/
V5 = os.path.dirname(HERE)                            # app/
sys.path.insert(0, V5)

from wh_poc.tools import collect_places, RERANK_SNIPPETS
from wh_poc.clients import daum_blog, llm_async, embed_texts
from wh_poc.core import load_json, set_verbose
from wh_poc import prompts
set_verbose(False)

KEEP = 15
CACHE = os.path.join(HERE, "hybrid_cache.json")

# ── rerank_bench.py에서 그대로 가져온 헬퍼 (정규식·매칭·코사인 동일) ──
def norm(s): return re.sub(r"[\s\-_()·.,'\"]", "", str(s)).lower()
def match(a, names): return next((n for n in names if norm(a) in norm(n) or norm(n) in norm(a)), None)
def cos(a, b):
    d = sum(x * y for x, y in zip(a, b)); na = math.sqrt(sum(x * x for x in a)); nb = math.sqrt(sum(x * x for x in b))
    return d / (na * nb) if na and nb else 0.0

# BM25 토크나이저 — 기존 toks와 같은 정규식 [가-힣a-z0-9]+ (단, TF 보존 위해 set이 아닌 list)
def bm25_tokens(s): return re.findall(r"[가-힣a-z0-9]+", str(s).lower())


async def gather_snips(query, cc, region):
    """rerank_bench.py의 수집 로직 그대로."""
    ctx = type("C", (), {})(); ctx.state = {}
    await collect_places(query, ctx, category_code=cc)
    places = load_json(ctx.state["last_places_file"])
    qs = [f"{region} {p['name']}".strip() for p in places]
    raw = await asyncio.gather(*[daum_blog(x, display=10, sort=s) for x in qs for s in ("accuracy", "recency")])
    hits = {}
    for i, p in enumerate(places):
        m = raw[i * 2][0] + raw[i * 2 + 1][0]; seen = set(); t = []
        for b in m:
            if b["link"] in seen: continue
            seen.add(b["link"])
            if p["name"] in b["title"] or p["name"] in b["description"]: t.append(b)
        hits[p["name"]] = t[:RERANK_SNIPPETS]
    return [p["name"] for p in places], hits


# ── 1단계: 캐시 빌드 (라이브 1회) ──────────────────────────────
async def build_cache():
    cases = json.load(open(os.path.join(HERE, "inputs.json"), encoding="utf-8"))
    gold = {c["question"]: c["answer"] for c in json.load(open(os.path.join(V5, "eval_data", "test.json"), encoding="utf-8"))}
    out = []
    for c in cases:
        q = c["user_query"]
        names, hits = await gather_snips(c["query"], c["cc"], c["region"])
        concat = {n: " ".join(f"{b['title']} {b['description']}" for b in hits[n]).strip() for n in names}
        have = [n for n in names if concat[n]]
        # HyDE facet — tools.py와 동일(멀티 3-facet, 실패 시 단일 폴백)
        try:
            facets = json.loads(await llm_async(prompts.HYDE_MULTI.format(user_query=q), json_mode=True))
            facets = [f.strip() for f in facets if isinstance(f, str) and f.strip()]
        except (json.JSONDecodeError, TypeError):
            facets = []
        if not facets:
            single = (await llm_async(prompts.HYDE_REVIEW.format(user_query=q))).strip()
            facets = [single or q]
        vecs = await embed_texts(facets + [concat[n] for n in have])
        facet_vecs = vecs[: len(facets)]
        place_vecs = {n: vecs[len(facets) + i] for i, n in enumerate(have)}
        out.append({
            "question": c["question"], "user_query": q, "answer": gold.get(c["question"], []),
            "places": names, "concat": concat, "facets": facets,
            "facet_vecs": facet_vecs, "place_vecs": place_vecs,
        })
        print(f"  캐시 빌드 [{c['question'][:18]:20}] 후보 {len(names)} / 후기보유 {len(have)} / facet {len(facets)}")
    json.dump(out, open(CACHE, "w", encoding="utf-8"), ensure_ascii=False)
    print(f"→ 캐시 저장: {CACHE}  ({len(out)}질문)")
    return out


# ── 2단계: 4가지 방법 (캐시 위에서, 완전 오프라인·결정적) ─────────
def scores_cos(case):
    """HyDE multi, facet별 max cos. 후기 없는 매장은 -1."""
    fv = case["facet_vecs"]; pv = case["place_vecs"]
    return {n: (max(cos(f, pv[n]) for f in fv) if n in pv else -1.0) for n in case["places"]}

def scores_bm25(case, k1=1.2, b=0.75):
    """매장 concat 문서 코퍼스에 BM25. 쿼리=user_query. 후기 없는 매장은 0(최하위)."""
    docs = {n: bm25_tokens(case["concat"].get(n, "")) for n in case["places"]}
    corpus = {n: t for n, t in docs.items() if t}
    N = len(corpus)
    if N == 0:
        return {n: 0.0 for n in case["places"]}
    avgdl = sum(len(t) for t in corpus.values()) / N
    df = {}
    for t in corpus.values():
        for w in set(t): df[w] = df.get(w, 0) + 1
    qterms = list(dict.fromkeys(bm25_tokens(case["user_query"])))  # 쿼리는 유니크 term
    out = {}
    for n in case["places"]:
        toks = docs[n]
        if not toks:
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
    """점수 내림차순 정렬 → 이름 리스트. 동점은 원래 순서(안정)로."""
    idx = {n: i for i, n in enumerate(places)}
    return sorted(places, key=lambda n: (-score[n], idx[n]))

def ranks_of(order):
    return {n: i + 1 for i, n in enumerate(order)}

def rank_rrf(case, k):
    cr = ranks_of(rank(case["places"], scores_cos(case)))
    br = ranks_of(rank(case["places"], scores_bm25(case)))
    rrf = {n: 1.0 / (k + cr[n]) + 1.0 / (k + br[n]) for n in case["places"]}
    return rank(case["places"], rrf)

def _minmax(d):
    vals = list(d.values()); lo, hi = min(vals), max(vals)
    if hi == lo: return {k: 0.0 for k in d}
    return {k: (v - lo) / (hi - lo) for k, v in d.items()}

def rank_wsum(case, alpha):
    cn = _minmax(scores_cos(case)); bn = _minmax(scores_bm25(case))
    sc = {n: alpha * cn[n] + (1 - alpha) * bn[n] for n in case["places"]}
    return rank(case["places"], sc)

def rank_cos(case):  return rank(case["places"], scores_cos(case))
def rank_bm25(case): return rank(case["places"], scores_bm25(case))


# ── 지표 ──────────────────────────────────────────────────────
def evaluate(cache, ranker):
    """정답단위 Recall@15, 케이스단위 Recall@15, MRR(리랭크 전체 리스트 기준)."""
    N = sum(len(c["answer"]) for c in cache)
    ans_hit = 0; case_hit = 0; rr_sum = 0.0
    per_answer = []  # (question, answer, rank or None)
    for c in cache:
        order = ranker(c)
        pos = ranks_of(order)
        matched_ranks = []
        case_in15 = 0
        for a in c["answer"]:
            n = match(a, order)
            r = pos[n] if n else None
            per_answer.append((c["question"], a, r))
            if r is not None:
                matched_ranks.append(r)
                if r <= KEEP:
                    ans_hit += 1; case_in15 += 1
        if case_in15 > 0: case_hit += 1
        rr_sum += (1.0 / min(matched_ranks)) if matched_ranks else 0.0
    return {
        "ans_recall": ans_hit / N, "ans_hit": ans_hit, "N": N,
        "case_recall": case_hit / len(cache), "case_hit": case_hit, "n_case": len(cache),
        "mrr": rr_sum / len(cache), "per_answer": per_answer,
    }


METHODS = [
    ("Cos 단독 (HyDE multi)",        rank_cos),
    ("BM25 단독",                    rank_bm25),
    ("RRF k=10",                     lambda c: rank_rrf(c, 10)),
    ("RRF k=30",                     lambda c: rank_rrf(c, 30)),
    ("RRF k=60",                     lambda c: rank_rrf(c, 60)),
    ("가중합 α=0.2",                  lambda c: rank_wsum(c, 0.2)),
    ("가중합 α=0.4",                  lambda c: rank_wsum(c, 0.4)),
    ("가중합 α=0.6",                  lambda c: rank_wsum(c, 0.6)),
    ("가중합 α=0.8",                  lambda c: rank_wsum(c, 0.8)),
]


async def main():
    rebuild = "--rebuild" in sys.argv
    if rebuild or not os.path.exists(CACHE):
        print("[캐시 빌드] 라이브 수집+LLM+임베딩 (1회)…")
        cache = await build_cache()
    else:
        cache = json.load(open(CACHE, encoding="utf-8"))
        print(f"[캐시 로드] {CACHE} ({len(cache)}질문)")

    N = sum(len(c["answer"]) for c in cache)
    print(f"\n{'='*72}\n방법별 결과 (정답 {N}개 / {len(cache)}질문, 정답 1개 ≈ {100/N:.1f}%p)\n{'='*72}")
    print(f"{'방법':24} {'정답 Recall@15':>16} {'케이스 Recall@15':>18} {'MRR':>8}")
    results = {}
    for name, ranker in METHODS:
        r = evaluate(cache, ranker); results[name] = r
        print(f"{name:24} {r['ans_hit']:2}/{N}={r['ans_recall']*100:5.1f}%   "
              f"{r['case_hit']:2}/{r['n_case']}={r['case_recall']*100:5.1f}%   {r['mrr']:.3f}")

    # 판단: 정답 Recall 최고 → Cos와 1개 이하 차이면 Cos 유지 → 동률이면 MRR
    cos_r = results["Cos 단독 (HyDE multi)"]
    best = max(results.items(), key=lambda kv: (kv[1]["ans_hit"], kv[1]["mrr"]))
    print(f"\n정답 Recall 최고: {best[0]} ({best[1]['ans_hit']}/{N})")
    diff = best[1]["ans_hit"] - cos_r["ans_hit"]
    print(f"Cos 단독 대비 차이: {diff:+d}개 ({diff*100/N:+.1f}%p)")
    if diff <= 1:
        print("→ 판단: 차이 1개 이하 = '차이 없음'. 더 단순한 Cos 단독 유지.")
    else:
        print(f"→ 판단: {best[0]} 채택 검토 (차이 2개 이상).")

    # 방법 간 정답 순위 변화 — Cos vs 각 방법에서 같은 정답의 순위 비교
    print(f"\n{'='*72}\n순위 변화 큰 정답 (Cos 순위 → 다른 방법 순위)\n{'='*72}")
    cos_pa = {(q, a): r for q, a, r in cos_r["per_answer"]}
    shifts = []
    for name, ranker in METHODS:
        if name.startswith("Cos"): continue
        for q, a, r in results[name]["per_answer"]:
            r0 = cos_pa.get((q, a))
            if r is None or r0 is None: continue
            # top15 경계를 넘나든 경우 가중치
            cross = (r0 <= KEEP) != (r <= KEEP)
            shifts.append((abs(r - r0) + (100 if cross else 0), name, q, a, r0, r))
    shifts.sort(reverse=True)
    seen = set()
    for _, name, q, a, r0, r in shifts[:12]:
        key = (q, a)
        if key in seen: continue
        seen.add(key)
        tag = "경계넘음" if (r0 <= KEEP) != (r <= KEEP) else ""
        print(f"  [{q[:14]:16}] {a:12} Cos {r0:2}위 → {name} {r:2}위  {tag}")

    json.dump({k: {kk: vv for kk, vv in v.items() if kk != "per_answer"} for k, v in results.items()},
              open(os.path.join(HERE, "hybrid_scores.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n→ 지표 저장: hybrid_scores.json")

asyncio.run(main())
