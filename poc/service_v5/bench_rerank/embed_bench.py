"""HyDE 코사인 점수 변별력 개선 실험 — task_type / 개별 임베딩.

0단계: 기존 hybrid_cache.json(baseline, task_type 없음·concat·facet max)로 진단.
변형: 1 기준선 / 2 task_type(Q·DOC) / 3 스니펫 개별 임베딩 / 4 = 2+3.

제약:
- 서비스 코드(wh_poc/) 미수정. 이 스크립트(bench_rerank/)만.
- hybrid_cache.json의 후보명·HyDE facet을 그대로 재사용. 임베딩만 변형별로 새로 만든다.
- 모델 gemini-embedding-001 / 768차원 동일.
- hybrid_cache는 per-snippet을 보관하지 않아(concat만), 변형 3·4용 개별 스니펫은
  '같은 후보명'으로 1회 재수집해 embed_snips.json에 고정(완전 결정적). 4변형 모두 이 동일
  스니펫 위에서 비교한다. baseline(변형1)이 hybrid 83.3%와 일치하는지 리포트로 대조한다.

벡터 캐시(embed_vecs.pkl)와 스니펫 캐시(embed_snips.json)는 gitignore(재생성 가능).
실행: python embed_bench.py           (캐시 있으면 재사용)
      python embed_bench.py --refetch (스니펫 재수집)
      python embed_bench.py --reembed (임베딩 재생성)
"""
import os, re, json, math, sys, time, pickle, asyncio, statistics

from dotenv import load_dotenv
load_dotenv(r"C:\VSCode\wh_poc\.env"); os.environ["WH_LLM_BACKEND"] = "gemini"
HERE = os.path.dirname(os.path.abspath(__file__)); V5 = os.path.dirname(HERE)
sys.path.insert(0, V5)
from wh_poc.clients import daum_blog, _client
from google.genai import types

CACHE = os.path.join(HERE, "hybrid_cache.json")
SNIPS = os.path.join(HERE, "embed_snips.json")
VECS = os.path.join(HERE, "embed_vecs.pkl")
KEEP = 15; RERANK_SNIPPETS = 10; EMBED_MODEL = "gemini-embedding-001"; EMBED_DIM = 768

def norm(s): return re.sub(r"[\s\-_()·.,'\"]", "", str(s)).lower()
def match(a, names): return next((n for n in names if norm(a) in norm(n) or norm(n) in norm(a)), None)
def cos(a, b):
    d = sum(x * y for x, y in zip(a, b)); na = math.sqrt(sum(x * x for x in a)); nb = math.sqrt(sum(x * x for x in b))
    return d / (na * nb) if na and nb else 0.0

# ── 임베딩 (task_type 지정 가능, 호출수·텍스트수 집계) ──
_cnt = {"calls": 0, "texts": 0}
async def embed(texts, task_type=None):
    if not texts: return []
    out = []
    for i in range(0, len(texts), 100):
        batch = texts[i:i + 100]
        cfg = {"output_dimensionality": EMBED_DIM}
        if task_type: cfg["task_type"] = task_type
        for attempt in range(5):
            try:
                resp = await _client.aio.models.embed_content(
                    model=EMBED_MODEL, contents=batch, config=types.EmbedContentConfig(**cfg))
                out += [e.values for e in resp.embeddings]
                _cnt["calls"] += 1; _cnt["texts"] += len(batch)
                break
            except Exception as e:
                if "429" in str(e) and attempt < 4:
                    await asyncio.sleep(2 ** attempt); continue
                raise
        await asyncio.sleep(0.17)  # ~6 RPS 페이싱
    return out

# ── 스니펫 재수집 (hybrid 후보명으로, 1회 고정) ──
async def refetch(cache, region_by_q):
    snips = {}
    for c in cache:
        q = c["question"]; region = region_by_q[q]; names = c["places"]
        qs = [f"{region} {n}".strip() for n in names]
        raw = await asyncio.gather(*[daum_blog(x, display=10, sort=s) for x in qs for s in ("accuracy", "recency")])
        d = {}
        for i, n in enumerate(names):
            m = raw[i * 2][0] + raw[i * 2 + 1][0]; seen = set(); t = []
            for b in m:
                if b["link"] in seen: continue
                seen.add(b["link"])
                if n in b["title"] or n in b["description"]:
                    t.append(f"{b['title']} {b['description']}".strip())
            d[n] = t[:RERANK_SNIPPETS]
        snips[q] = d
        print(f"  재수집 [{q[:16]:18}] 후보 {len(names)} / 후기보유 {sum(1 for v in d.values() if v)}")
    json.dump(snips, open(SNIPS, "w", encoding="utf-8"), ensure_ascii=False)
    return snips

# ── 4변형 임베딩 생성 ──
async def build_vecs(cache, snips):
    data = {}; per_variant = {}  # per_variant[case_q] = embeddings bundle
    t0 = time.perf_counter()
    for c in cache:
        q = c["question"]; facets = c["facets"]
        names = [n for n in c["places"] if snips[q].get(n)]
        concat = {n: " ".join(snips[q][n]) for n in names}
        flat, owner = [], []
        for n in names:
            for s in snips[q][n]: flat.append(s); owner.append(n)
        fac_plain = await embed(facets, None)
        fac_q = await embed(facets, "RETRIEVAL_QUERY")
        con_plain = await embed([concat[n] for n in names], None)
        con_doc = await embed([concat[n] for n in names], "RETRIEVAL_DOCUMENT")
        snp_plain = await embed(flat, None)
        snp_doc = await embed(flat, "RETRIEVAL_DOCUMENT")
        data[q] = {
            "names": names, "owner": owner,
            "fac_plain": fac_plain, "fac_q": fac_q,
            "con_plain": {n: v for n, v in zip(names, con_plain)},
            "con_doc": {n: v for n, v in zip(names, con_doc)},
            "snp_plain": snp_plain, "snp_doc": snp_doc,
            "n_place": len(names), "n_snip": len(flat),
        }
        print(f"  임베딩 [{q[:16]:18}] 매장 {len(names)} / 스니펫 {len(flat)}")
    data["_meta"] = {"calls": _cnt["calls"], "texts": _cnt["texts"], "sec": time.perf_counter() - t0}
    pickle.dump(data, open(VECS, "wb"))
    return data

# ── 변형별 매장 점수 ──
def sc_concat(facvecs, convecs, names_all):
    return {n: (max(cos(f, convecs[n]) for f in facvecs) if n in convecs else -1.0) for n in names_all}

def sc_snip(facvecs, snp_vecs, owner, names_all):
    best = {}
    for v, n in zip(snp_vecs, owner):
        s = max(cos(f, v) for f in facvecs)
        if s > best.get(n, -2): best[n] = s
    return {n: best.get(n, -1.0) for n in names_all}

VARIANTS = ["V1 기준선", "V2 task_type", "V3 개별임베딩", "V4 2+3"]
def variant_scores(bundle, names_all):
    return {
        "V1 기준선":    sc_concat(bundle["fac_plain"], bundle["con_plain"], names_all),
        "V2 task_type": sc_concat(bundle["fac_q"], bundle["con_doc"], names_all),
        "V3 개별임베딩": sc_snip(bundle["fac_plain"], bundle["snp_plain"], bundle["owner"], names_all),
        "V4 2+3":       sc_snip(bundle["fac_q"], bundle["snp_doc"], bundle["owner"], names_all),
    }

# ── 지표 ──
def rank(places, score):
    idx = {n: i for i, n in enumerate(places)}
    return sorted(places, key=lambda n: (-score[n], idx[n]))

def metrics(cache, data):
    N = sum(len(c["answer"]) for c in cache)
    res = {v: {"hit": 0, "pool_hit": 0, "pool_tot": 0, "case": 0, "rr": 0.0,
               "margins": [], "gaps": []} for v in VARIANTS}
    for c in cache:
        q = c["question"]; places = c["places"]; ans = c["answer"]
        sv = variant_scores(data[q], places)
        pool_answers = [a for a in ans if match(a, places)]  # 풀에 들어온 정답
        for v in VARIANTS:
            score = sv[v]; order = rank(places, score); pos = {n: i + 1 for i, n in enumerate(order)}
            mranks, in15 = [], 0
            for a in ans:
                n = match(a, order)
                if n:
                    mranks.append(pos[n])
                    if pos[n] <= KEEP: in15 += 1
            res[v]["hit"] += in15
            res[v]["pool_tot"] += len(pool_answers); res[v]["pool_hit"] += in15
            if in15 > 0: res[v]["case"] += 1
            res[v]["rr"] += (1.0 / min(mranks)) if mranks else 0.0
            # margin: 정답 매장 평균 cos − 나머지 평균 cos (점수 있는 매장만)
            ansn = set(filter(None, (match(a, places) for a in ans)))
            have = [n for n in places if score[n] > -1.0]
            ascore = [score[n] for n in have if n in ansn]
            oscore = [score[n] for n in have if n not in ansn]
            if ascore and oscore:
                res[v]["margins"].append(statistics.mean(ascore) - statistics.mean(oscore))
            # 1위−15위 점수 차
            top = [score[n] for n in order[:KEEP]]
            if len(top) >= KEEP: res[v]["gaps"].append(top[0] - top[KEEP - 1])
    for v in VARIANTS:
        r = res[v]
        r["ans_recall"] = r["hit"] / N
        r["pool_recall"] = r["pool_hit"] / r["pool_tot"] if r["pool_tot"] else 0
        r["case_recall"] = r["case"] / len(cache)
        r["mrr"] = r["rr"] / len(cache)
        r["margin"] = statistics.mean(r["margins"]) if r["margins"] else 0
        r["gap"] = statistics.mean(r["gaps"]) if r["gaps"] else 0
    return res, N


def stage0(cache):
    """기존 hybrid_cache baseline으로 0단계 진단."""
    print("=" * 90); print("0단계 진단 (기존 hybrid_cache, baseline = task_type없음·concat·facet max)"); print("=" * 90)
    print(f"  {'질문':20} {'풀정답':>6} {'cos min/med/max':>20} {'1위-15위차':>10} {'margin':>8} {'장르바닥':>8}")
    rows = []
    # 장르 바닥값: 이 질문 facet vs 다른 질문 매장벡터 평균 cos
    for c in cache:
        q = c["question"]; places = c["places"]; ans = c["answer"]
        fac = c["facet_vecs"]; pv = c["place_vecs"]
        score = {n: (max(cos(f, pv[n]) for f in fac) if n in pv else -1.0) for n in places}
        have = [n for n in places if score[n] > -1.0]
        sv = sorted((score[n] for n in have), reverse=True)
        pool_ans = [a for a in ans if match(a, places)]
        ansn = set(filter(None, (match(a, places) for a in ans)))
        ascore = [score[n] for n in have if n in ansn]; oscore = [score[n] for n in have if n not in ansn]
        margin = (statistics.mean(ascore) - statistics.mean(oscore)) if ascore and oscore else float("nan")
        order = sorted(have, key=lambda n: -score[n])
        gap = score[order[0]] - score[order[KEEP - 1]] if len(order) >= KEEP else float("nan")
        # 장르 바닥: 다른 질문 매장벡터와 이 facet의 평균 cos
        floors = []
        for other in cache:
            if other["question"] == q: continue
            for n, vv in other["place_vecs"].items():
                floors.append(max(cos(f, vv) for f in fac))
        floor = statistics.mean(floors) if floors else float("nan")
        rows.append((q, len(pool_ans), min(sv), statistics.median(sv), max(sv), gap, margin, floor))
        print(f"  {q[:20]:20} {len(pool_ans):2}/{len(ans):<3} "
              f"{min(sv):.3f}/{statistics.median(sv):.3f}/{max(sv):.3f}  {gap:8.3f} {margin:8.3f} {floor:8.3f}")
    return rows


async def main():
    cache = json.load(open(CACHE, encoding="utf-8"))
    region_by_q = {c["question"]: c["region"] for c in json.load(open(os.path.join(HERE, "inputs.json"), encoding="utf-8"))}
    stage0(cache)

    snips = json.load(open(SNIPS, encoding="utf-8")) if (os.path.exists(SNIPS) and "--refetch" not in sys.argv) else await refetch(cache, region_by_q)
    if os.path.exists(VECS) and "--reembed" not in sys.argv and "--refetch" not in sys.argv:
        data = pickle.load(open(VECS, "rb")); print("[벡터 캐시 로드]")
    else:
        print("[임베딩 생성] task_type·개별임베딩 포함…")
        data = await build_vecs(cache, snips)

    res, N = metrics(cache, data)
    meta = data.get("_meta", {})
    print("\n" + "=" * 90); print(f"변형별 결과 (정답 {N}개, 1개≈{100/N:.1f}%p)"); print("=" * 90)
    print(f"  {'변형':14} {'정답R@15':>10} {'풀R@15':>12} {'케이스R':>8} {'MRR':>7} {'margin':>8} {'1-15차':>8}")
    for v in VARIANTS:
        r = res[v]
        print(f"  {v:14} {r['hit']:2}/{N}={r['ans_recall']*100:4.1f}% "
              f"{r['pool_hit']:2}/{r['pool_tot']}={r['pool_recall']*100:4.1f}% "
              f"{r['case']:2}/{len(cache)}={r['case_recall']*100:4.0f}% {r['mrr']:.3f} {r['margin']:+.3f} {r['gap']:.3f}")

    # 비용 (변형별 질문당 임베딩 텍스트 수)
    nplace = statistics.mean(d["n_place"] for q, d in data.items() if q != "_meta")
    nsnip = statistics.mean(d["n_snip"] for q, d in data.items() if q != "_meta")
    print(f"\n비용 — 질문당 임베딩 텍스트 수(평균): facets 3")
    print(f"  V1/V2(concat): 3 + 매장 {nplace:.0f} ≈ {3+nplace:.0f}/질문")
    print(f"  V3/V4(개별):   3 + 스니펫 {nsnip:.0f} ≈ {3+nsnip:.0f}/질문  (약 {nsnip/nplace:.1f}배)")
    print(f"  전체 임베딩 build: API 호출 {meta.get('calls','?')}회 / 텍스트 {meta.get('texts','?')}개 / {meta.get('sec',0):.1f}초")

asyncio.run(main())
