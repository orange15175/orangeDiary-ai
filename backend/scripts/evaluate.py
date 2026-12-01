"""召回评估：向量单通道 / BM25 单通道 / RRF 混合三模式对比。

用途：M3 验收。用同一份问题集、同一份索引，分别跑三种召回策略，比较
文档命中率、证据命中率、MRR 与拒答正确率，避免"看起来能答"的自评。

运行：
    python scripts/evaluate.py                     # 默认 k=3，结果写入 knowledge/eval/
    python scripts/evaluate.py --top-k 5 --quiet    # 只看汇总表

判定口径（写进报告，避免事后解释）：
- 文档命中：Top-K 里出现任一 expected_doc_ids；
- 证据命中：Top-K 里有一条同时来自期望文档且含 evidence_keywords 之一；
- MRR：首个命中期望文档的排名的倒数，未命中记 0；
- 拒答：不可答题在阈值过滤后仍有结果即算"误答"。
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import Settings  # noqa: E402
from app.rag.embedding.ollama import OllamaEmbedder  # noqa: E402
from app.rag.retrieval.bm25 import BM25Index  # noqa: E402
from app.rag.retrieval.vector import QdrantStore  # noqa: E402
from app.rag.runtime import domain_thresholds  # noqa: E402
from app.rag.service import RetrievalService  # noqa: E402

DEFAULT_COLLECTION = "orange_diary_knowledge_v4"
# 必须与服务端默认一致（app/config.py 的 knowledge-v4）：曾经这里写 v2，
# 直接跑脚本会用旧索引评估，而线上读的是 v3，两边数字不可比。
# v4 起索引里还有 cooking 域，评估集是营养题，因此固定只评 nutrition 域的分域索引。
DEFAULT_INDEX_VERSION = "knowledge-v4"
QUESTIONS_PATH = ROOT / "knowledge" / "eval" / "questions.json"
CHUNKS_DIR = ROOT / "knowledge" / "index" / "chunks"
# 单通道基线的门槛：vector_only 用向量门槛、bm25_only 用关键词门槛，
# 它们代表"只用一条通道时的排序能力"，不随线上配置变化。
# 混合模式的判定门槛必须来自 Settings（见 build_runtime）：曾在这里写死 0.60/12.0，
# 结果 RAG_*_COOKING 系列配置在评估里完全没生效，评估数字与线上判定不是一回事。
VECTOR_MIN_SCORE = 0.60
BM25_STRONG_SCORE = 12.0
BM25_ONLY_GATE = 6.0


@lru_cache(maxsize=1)
def eval_settings() -> Settings:
    """按后端同一份 .env 构造配置，保证评估口径 = 线上口径。"""
    return Settings.from_env()


@dataclass(frozen=True)
class EvalConfig:
    """评估对象：索引版本与对应集合，用于新旧索引对比。"""

    index_version: str = DEFAULT_INDEX_VERSION
    collection: str = DEFAULT_COLLECTION
    # 评估集全是营养题；不限定域就会把菜谱片段也算进候选，指标与线上聊天不可比。
    domain: str = "nutrition"

    @property
    def bm25_path(self) -> Path:
        return ROOT / "knowledge" / "index" / "bm25" / f"{self.domain}.{self.index_version}.json"


def load_questions() -> list[dict]:
    return json.loads(QUESTIONS_PATH.read_text(encoding="utf-8"))["questions"]


def load_all_chunks() -> dict[str, dict]:
    """读取全部片段，用于校验评估集标注是否成立（关键词确实存在于期望文档里）。"""
    chunks: dict[str, dict] = {}
    for path in CHUNKS_DIR.glob("*.json"):
        body = json.loads(path.read_text(encoding="utf-8"))
        document_id = body["document_id"]
        for chunk in body["chunks"]:
            # document_id 在文件层级，补进片段字典方便按文档过滤。
            chunks[chunk["chunk_id"]] = {**chunk, "document_id": document_id}
    return chunks


def validate_annotations(questions: list[dict], chunks: dict[str, dict]) -> list[str]:
    """标注自检：期望文档不存在、或关键词在该文档里根本找不到，都说明题目写错了。"""
    warnings: list[str] = []
    known_docs = {chunk["document_id"] for chunk in chunks.values()}
    for question in questions:
        if not question["answerable"]:
            continue
        for doc_id in question["expected_doc_ids"]:
            if doc_id not in known_docs:
                warnings.append(f"{question['id']}: 期望文档 {doc_id} 不在索引里")
        texts = [
            chunk["text"]
            for chunk in chunks.values()
            if chunk["document_id"] in question["expected_doc_ids"]
        ]
        if question["evidence_keywords"] and not any(
            keyword in text for keyword in question["evidence_keywords"] for text in texts
        ):
            warnings.append(f"{question['id']}: 证据词在期望文档中均未出现，题目标注可能不成立")
    return warnings


def rank_of_first_doc(doc_ids: list[str], expected: set[str]) -> int | None:
    for index, doc_id in enumerate(doc_ids, start=1):
        if doc_id in expected:
            return index
    return None


def score_mode(name: str, rows: list[dict]) -> dict:
    answerable_rows = [row for row in rows if row["answerable"]]
    unanswerable_rows = [row for row in rows if not row["answerable"]]
    count = len(answerable_rows)
    doc_hits = sum(1 for row in rows if row["answerable"] and row["doc_hit"])
    evidence_hits = sum(1 for row in rows if row["answerable"] and row["evidence_hit"])
    reciprocal = [1.0 / row["doc_rank"] for row in rows if row["answerable"] and row["doc_rank"]]
    latencies = [row["latency_ms"] for row in rows]

    accepted_answerable = sum(1 for row in answerable_rows if row["accepted"])
    accepted_unanswerable = sum(1 for row in unanswerable_rows if row["accepted"])
    total = len(rows)
    correct = accepted_answerable + (len(unanswerable_rows) - accepted_unanswerable)

    # 负例分两类看：完全无关的话题检索层就该拒绝；用药/诊断类问题检索层
    # 往往能命中同主题资料，拒绝责任在意图层与提示词层，不能混在一个数里看。
    breakdown: dict[str, dict] = {}
    for row in unanswerable_rows:
        key = row.get("refusal_type") or "off_topic"
        bucket = breakdown.setdefault(key, {"total": 0, "accepted": 0})
        bucket["total"] += 1
        if row["accepted"]:
            bucket["accepted"] += 1
    for key, bucket in breakdown.items():
        bucket["false_accept_rate"] = round(bucket["accepted"] / bucket["total"], 4) if bucket["total"] else 0.0

    return {
        "mode": name,
        "doc_hit_rate": round(doc_hits / count, 4) if count else 0.0,
        "evidence_hit_rate": round(evidence_hits / count, 4) if count else 0.0,
        "mrr": round(sum(reciprocal) / count, 4) if count else 0.0,
        "answerable_recall": round(accepted_answerable / count, 4) if count else 0.0,
        "false_accept_rate": round(accepted_unanswerable / len(unanswerable_rows), 4)
        if unanswerable_rows
        else 0.0,
        "decision_accuracy": round(correct / total, 4) if total else 0.0,
        "latency_p50_ms": round(statistics.median(latencies), 1) if latencies else 0.0,
        "latency_max_ms": round(max(latencies), 1) if latencies else 0.0,
        "refusal_breakdown": breakdown,
    }


def run_vector_only(
    question: dict,
    embedder: OllamaEmbedder,
    store: QdrantStore,
    top_k: int,
    config: EvalConfig,
    effective_query: str | None = None,
) -> dict:
    started = time.perf_counter()
    vector = embedder.embed([effective_query or question["query"]])[0]
    # 域过滤必须传：v4 起同一集合里混着菜谱，不过滤会让营养题的候选被菜谱片段挤掉。
    # 之前这里没传，vector_only 基线其实在跨域检索，与 hybrid（带域）不可比。
    hits = store.search(config.collection, vector, limit=top_k * 4, domain=config.domain)
    accepted_hits = [hit for hit in hits if hit["score"] >= VECTOR_MIN_SCORE][:top_k]
    latency = (time.perf_counter() - started) * 1000
    return build_row(question, accepted_hits, latency, effective_query)


def run_bm25_only(
    question: dict,
    bm25: BM25Index,
    store: QdrantStore,
    top_k: int,
    config: EvalConfig,
    effective_query: str | None = None,
) -> dict:
    started = time.perf_counter()
    hits = bm25.search(effective_query or question["query"], top_k=top_k * 4)
    accepted = [(chunk_id, score) for chunk_id, score in hits if score >= BM25_ONLY_GATE][:top_k]
    payloads = store.fetch_by_chunk_ids(config.collection, [chunk_id for chunk_id, _ in accepted])
    latency = (time.perf_counter() - started) * 1000
    rows = [
        {"chunk_id": chunk_id, "score": score, "payload": payloads.get(chunk_id) or {}}
        for chunk_id, score in accepted
    ]
    return build_row(question, rows, latency, effective_query)


def run_hybrid(
    service: RetrievalService, question: dict, top_k: int, effective_query: str | None = None
) -> dict:
    started = time.perf_counter()
    outcome = service.search(effective_query or question["query"], top_k=top_k)
    latency = (time.perf_counter() - started) * 1000
    rows = [{"chunk_id": hit.chunk_id, "score": hit.score, "payload": {
        "document_id": hit.document_id, "text": hit.text
    }} for hit in outcome.hits]
    row = build_row(question, rows, latency, effective_query)
    row["accepted"] = outcome.answerable
    return row


def build_row(
    question: dict, hits: list[dict], latency_ms: float, effective_query: str | None = None
) -> dict:
    expected = set(question["expected_doc_ids"])
    doc_ids = [str(hit["payload"].get("document_id") or "") for hit in hits]
    doc_rank = rank_of_first_doc(doc_ids, expected) if expected else None
    evidence_hit = False
    for hit in hits:
        payload = hit["payload"]
        if str(payload.get("document_id") or "") not in expected:
            continue
        text = str(payload.get("text") or "")
        if not question["evidence_keywords"] or any(
            keyword in text for keyword in question["evidence_keywords"]
        ):
            evidence_hit = True
            break
    return {
        "id": question["id"],
        "query": question["query"],
        "effective_query": effective_query or question["query"],
        "knowledge_domain": question.get("knowledge_domain", "nutrition"),
        "category": question["category"],
        "answerable": question["answerable"],
        "refusal_type": question.get("refusal_type", ""),
        "accepted": bool(hits),
        "doc_hit": doc_rank is not None,
        "doc_rank": doc_rank,
        "evidence_hit": evidence_hit,
        "top1_doc": doc_ids[0] if doc_ids else "",
        "top_docs": doc_ids,
        "latency_ms": round(latency_ms, 1),
    }


def print_table(scores: list[dict]) -> None:
    headers = [
        ("模式", "mode"),
        ("文档命中@k", "doc_hit_rate"),
        ("证据命中@k", "evidence_hit_rate"),
        ("MRR", "mrr"),
        ("可答召回", "answerable_recall"),
        ("误答率", "false_accept_rate"),
        ("判定准确率", "decision_accuracy"),
        ("P50 (ms)", "latency_p50_ms"),
        ("Max (ms)", "latency_max_ms"),
    ]
    print("| " + " | ".join(title for title, _ in headers) + " |")
    print("|" + "|".join(["---"] * len(headers)) + "|")
    for score in scores:
        print("| " + " | ".join(str(score[key]) for _, key in headers) + " |")


def print_refusal_breakdown(scores: list[dict]) -> None:
    """负例按类型拆开看：无关话题与专业建议问题的可拒答性不同。"""
    print("\n负例误答拆分（误答数/该类型总数）：")
    print("| 模式 | 完全无关 (off_topic) | 需专业判断 (professional_advice) |")
    print("|---|---|---|")
    for score in scores:
        cells = []
        for key in ("off_topic", "professional_advice"):
            bucket = score["refusal_breakdown"].get(key)
            cells.append(f"{bucket['accepted']}/{bucket['total']}" if bucket else "-")
        print(f"| {score['mode']} | {cells[0]} | {cells[1]} |")


DOMAINS = ("nutrition", "cooking")


@dataclass
class DomainRuntime:
    """一个知识域的评估上下文。

    v4 索引把 nutrition 与 cooking 放进同一个集合，BM25 却是分域文件，
    domain 过滤也只在候选阶段生效，所以每个域必须有自己的服务实例与索引文件；
    混用一个实例会让另一个域完全检索不到东西。
    """

    config: EvalConfig
    bm25: BM25Index
    embedder: OllamaEmbedder
    store: QdrantStore
    service: RetrievalService
    # 本次实际生效的 (向量门槛, BM25 强命中门槛, rerank 门槛)：写进结果 JSON，
    # 免得几个月后看不出这组数字是拿哪套阈值跑出来的。
    thresholds: tuple[float, float, float] = (VECTOR_MIN_SCORE, BM25_STRONG_SCORE, 0.0)
    service_rerank: RetrievalService | None = None
    service_rerank_nogate: RetrievalService | None = None
    reranker: object | None = None

    def close(self) -> None:
        for service in (self.service, self.service_rerank, self.service_rerank_nogate):
            if service is not None:
                service.close()
        # 两个 rerank 服务共用一份模型，释放责任在这里。
        if self.reranker is not None:
            self.reranker.close()


def build_runtime(domain: str, args) -> DomainRuntime:
    config = EvalConfig(
        index_version=args.index_version,
        collection=args.collection or f"orange_diary_{args.index_version.replace('knowledge-', 'knowledge_')}",
        domain=domain,
    )
    # 阈值一律取线上配置（含 RAG_*_COOKING 覆盖），只在显式传参时覆盖。
    settings = eval_settings()
    vector_min, bm25_strong, rerank_min = domain_thresholds(settings, domain)
    if getattr(args, "min_score", None) is not None:
        vector_min = float(args.min_score)
    if getattr(args, "bm25_strong_score", None) is not None:
        bm25_strong = float(args.bm25_strong_score)
    if getattr(args, "rerank_min_score", None) is not None:
        rerank_min = float(args.rerank_min_score)
    bm25 = BM25Index.load(config.bm25_path)
    embedder = OllamaEmbedder()
    store = QdrantStore(base_url=args.qdrant_url)
    common = {
        "qdrant_url": args.qdrant_url,
        "collection": config.collection,
        "bm25_path": config.bm25_path,
        "index_manifest_path": ROOT / "knowledge" / "index" / "manifest.json",
        "domain": domain,
        # 评估必须关缓存：命中缓存会跳过检索与 rerank，P50 会被算成 0.2ms。
        "cache_enabled": False,
    }
    runtime = DomainRuntime(
        config=config,
        bm25=bm25,
        embedder=embedder,
        store=store,
        service=RetrievalService(
            min_score=vector_min,
            bm25_strong_score=bm25_strong,
            **common,
        ),
        thresholds=(vector_min, bm25_strong, rerank_min),
    )
    if args.rerank:
        from app.rag.rerank.local import LocalReranker

        reranker = LocalReranker(args.rerank_model_path, max_length=args.rerank_max_length)
        runtime.reranker = reranker
        runtime.service_rerank = RetrievalService(
            min_score=vector_min,
            bm25_strong_score=bm25_strong,
            reranker=reranker,
            rerank_candidates=args.rerank_candidates,
            rerank_min_score=rerank_min,
            owns_reranker=False,
            **common,
        )
        # 消融用：同一份 rerank 排序，但完全不拒答（门槛置负无穷）。
        # 它衡量"只排序不过滤"能把误答推到多高，用来证明证据门槛是必要的而不是装饰。
        runtime.service_rerank_nogate = RetrievalService(
            min_score=0.0,
            bm25_strong_score=0.0,
            reranker=reranker,
            rerank_candidates=args.rerank_candidates,
            rerank_min_score=-1e9,
            owns_reranker=False,
            **common,
        )
    return runtime


def check_qdrant(url: str, collection: str) -> str | None:
    """开跑前确认集合可读。

    没有这一步时，Qdrant 没启动会在第一道题抛 VectorStoreError 加一长串栈，
    看起来像代码坏了；实际上只是容器没起。返回 None 表示正常。
    """
    try:
        with urllib.request.urlopen(f"{url.rstrip('/')}/collections/{collection}", timeout=3) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        return f"集合 {collection} 不存在（HTTP {error.code}），先跑入索引脚本"
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        return (
            f"Qdrant 不可达（{url}）：{error.__class__.__name__}。"
            "先启动容器：docker compose --profile ai up -d qdrant"
        )
    except ValueError:
        return f"{url} 返回的不是 JSON，确认端口上是 Qdrant"
    points = int((body.get("result") or {}).get("points_count") or 0)
    if points <= 0:
        return f"集合 {collection} 是空的（0 个点），检索必然全部 no_evidence"
    return None


def select_questions(questions: list[dict], domain: str, split: str) -> list[dict]:
    return [
        q
        for q in questions
        if q.get("knowledge_domain", "nutrition") == domain and q.get("split", "tune") == split
    ]


async def rewrite_questions(questions: list[dict]) -> dict[str, str]:
    """多轮题先走真实改写链路，再拿改写结果检索。

    改写失败时退回原句并如实记录：这时的低分说明的是链路能力，
    而不是"题目写错了"，两者不能混着看。
    """
    from app.config import Settings
    from app.services import query_rewriter

    settings = Settings.from_env()
    if not settings.deepseek_api_key:
        print("[改写] 未配置 DeepSeek key，多轮题只能用原句检索（指标不可信）", file=sys.stderr)
    rewritten: dict[str, str] = {}
    for question in questions:
        history = question.get("history") or []
        if not history:
            rewritten[question["id"]] = question["query"]
            continue
        got = None
        try:
            got = await query_rewriter.rewrite_query(
                settings, question["query"], history, force=True
            )
        except Exception as error:  # noqa: BLE001 - 改写失败不阻断评估
            print(f"[改写] {question['id']} 失败：{error.__class__.__name__}", file=sys.stderr)
        rewritten[question["id"]] = got or question["query"]
        marker = "→" if got else "=（未改写）"
        print(f"[改写] {question['id']} {question['query']} {marker} {rewritten[question['id']]}")
    return rewritten


def run_split(
    runtime: DomainRuntime, questions: list[dict], args, rewritten: dict[str, str]
) -> tuple[list[dict], dict[str, list[dict]]]:
    modes: dict[str, list[dict]] = {"vector_only": [], "bm25_only": [], "hybrid_rrf": []}
    if runtime.service_rerank is not None:
        modes["hybrid_rerank"] = []
        modes["hybrid_rerank_nogate"] = []
    for question in questions:
        effective = rewritten.get(question["id"])
        modes["vector_only"].append(
            run_vector_only(question, runtime.embedder, runtime.store, args.top_k, runtime.config, effective)
        )
        modes["bm25_only"].append(
            run_bm25_only(question, runtime.bm25, runtime.store, args.top_k, runtime.config, effective)
        )
        modes["hybrid_rrf"].append(run_hybrid(runtime.service, question, args.top_k, effective))
        if runtime.service_rerank is not None:
            modes["hybrid_rerank"].append(
                run_hybrid(runtime.service_rerank, question, args.top_k, effective)
            )
            modes["hybrid_rerank_nogate"].append(
                run_hybrid(runtime.service_rerank_nogate, question, args.top_k, effective)
            )
    scores = [score_mode(name, rows) for name, rows in modes.items()]
    return scores, modes


def main() -> int:
    parser = argparse.ArgumentParser(description="召回评估（向量 / BM25 / RRF 混合）")
    parser.add_argument("--top-k", type=int, default=3, help="评估截断位置，默认 3")
    parser.add_argument("--quiet", action="store_true", help="只打印汇总表")
    parser.add_argument(
        "--split",
        choices=["all", "tune", "holdout", "multiturn"],
        default="all",
        help="按评估集切分跑：tune 调参集 / holdout 留出集 / multiturn 多轮指代（需 --rewrite）",
    )
    parser.add_argument(
        "--domain",
        choices=["all", "nutrition", "cooking"],
        default="all",
        help="按知识域评估；all 表示两域各出一张表（默认）",
    )
    parser.add_argument(
        "--rewrite",
        action="store_true",
        help="多轮题先走指代改写再检索（需要 DeepSeek）；不加时 multiturn 直接跳过",
    )
    parser.add_argument("--output", default=None, help="结果 JSON 路径")
    parser.add_argument("--index-version", default=DEFAULT_INDEX_VERSION, help="索引版本，如 knowledge-v3")
    parser.add_argument("--collection", default=None, help="Qdrant 集合名，默认按索引版本推导")
    parser.add_argument(
        "--qdrant-url", default="http://localhost:6333", help="Qdrant 地址（与后端 QDRANT_URL 保持一致）"
    )
    parser.add_argument("--rerank", action="store_true", help="额外跑一遍 rerank 模式（需要本地模型）")
    parser.add_argument(
        "--rerank-model-path",
        default=str(ROOT / "knowledge" / "models" / "bge-reranker-base"),
    )
    # 三个门槛默认都取 .env（含分域覆盖）：评估存在的意义就是复现线上判定，
    # 脚本里写死数字会让"改了配置但评估没变"这种事再发生一次。
    parser.add_argument("--min-score", type=float, default=None, help="覆盖向量门槛（默认取配置）")
    parser.add_argument("--bm25-strong-score", type=float, default=None, help="覆盖 BM25 强命中门槛（默认取配置）")
    parser.add_argument("--rerank-min-score", type=float, default=None, help="覆盖 rerank 门槛（默认取配置）")
    parser.add_argument("--rerank-candidates", type=int, default=12)
    parser.add_argument("--rerank-max-length", type=int, default=320)
    args = parser.parse_args()

    domains = list(DOMAINS) if args.domain == "all" else [args.domain]
    collection = args.collection or (
        f"orange_diary_{args.index_version.replace('knowledge-', 'knowledge_')}"
    )
    problem = check_qdrant(args.qdrant_url, collection)
    if problem:
        print(f"[无法评估] {problem}", file=sys.stderr)
        return 2

    questions_all = load_questions()
    chunks = load_all_chunks()
    warnings = validate_annotations(questions_all, chunks)
    for warning in warnings:
        print(f"[标注自检] {warning}", file=sys.stderr)

    if args.split == "all":
        splits = ["tune", "holdout"] + (["multiturn"] if args.rewrite else [])
    else:
        splits = [args.split]
    if "multiturn" in splits and not args.rewrite:
        print("[跳过] multiturn 需要 --rewrite：多轮指代题脱离改写没有评估意义", file=sys.stderr)
        splits = [split for split in splits if split != "multiturn"]

    # 改写每道多轮题只做一次，三种检索模式共用同一个改写结果。
    multiturn = [q for q in questions_all if q.get("split") == "multiturn" and q.get("knowledge_domain", "nutrition") in domains]
    rewritten: dict[str, str] = {}
    if "multiturn" in splits:
        import asyncio

        rewritten = asyncio.run(rewrite_questions(multiturn))

    results: dict[str, dict[str, dict]] = {}
    runtimes: list[DomainRuntime] = []
    try:
        for domain in domains:
            runtime = build_runtime(domain, args)
            runtimes.append(runtime)
            results[domain] = {}
            for split in splits:
                questions = select_questions(questions_all, domain, split)
                if not questions:
                    print(f"\n[跳过] domain={domain} 没有 split={split} 的题目", file=sys.stderr)
                    continue
                scores, modes = run_split(runtime, questions, args, rewritten)
                for rows in modes.values():
                    for row in rows:
                        row["split"] = split
                        row["domain"] = domain
                results[domain][split] = {"scores": scores, "details": modes}

                print(f"\n=== domain={domain} split={split} ===")
                print(
                    f"评估集：{len(questions)} 题（可答 {sum(1 for q in questions if q['answerable'])} / "
                    f"不可答 {sum(1 for q in questions if not q['answerable'])}），K={args.top_k}，"
                    f"索引 {runtime.config.index_version}（{runtime.config.collection}）"
                )
                print(
                    f"生效门槛：向量 {runtime.thresholds[0]:.2f} / BM25 强命中 {runtime.thresholds[1]:.2f}"
                    f" / rerank {runtime.thresholds[2]:.2f}\n"
                )
                print_table(scores)
                print_refusal_breakdown(scores)

                if not args.quiet:
                    print(f"\n--- domain={domain} split={split} 混合模式失败明细 ---")
                    failed = [
                        row
                        for row in modes["hybrid_rrf"]
                        if (row["answerable"] and not row["doc_hit"])
                        or (not row["answerable"] and row["accepted"])
                    ]
                    if not failed:
                        print("无")
                    for row in failed:
                        print(
                            f"{row['id']} {row['effective_query']} | top_docs={row['top_docs']} | "
                            f"accepted={row['accepted']}"
                        )
    finally:
        for runtime in runtimes:
            runtime.close()

    # 兼容旧读取方（bootstrap_ci 读 details[split]）：主域的结果同时提到顶层。
    primary = domains[0]
    compatible_scores = {split: body["scores"] for split, body in results.get(primary, {}).items()}
    compatible_details = {split: body["details"] for split, body in results.get(primary, {}).items()}
    # 各域实际生效的阈值：两个域的 BM25 分数分布不同，不能只记一份。
    used_thresholds = {
        runtime.config.domain: {
            "vector_min_score": runtime.thresholds[0],
            "bm25_strong_score": runtime.thresholds[1],
            "rerank_min_score": runtime.thresholds[2],
        }
        for runtime in runtimes
    }
    primary_thresholds = used_thresholds.get(primary, {})

    output = Path(args.output) if args.output else (
        ROOT / "knowledge" / "eval" / f"results-{date.today().isoformat()}-{args.index_version}.json"
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(
            {
                "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "index_version": args.index_version,
                "collection": args.collection or f"orange_diary_{args.index_version.replace('knowledge-', 'knowledge_')}",
                "top_k": args.top_k,
                "thresholds": {**primary_thresholds, "bm25_only_gate": BM25_ONLY_GATE},
                "thresholds_by_domain": used_thresholds,
                "rerank": {
                    "enabled": bool(args.rerank),
                    "model": Path(args.rerank_model_path).name if args.rerank else None,
                    "candidates": args.rerank_candidates,
                    "max_length": args.rerank_max_length,
                },
                "domains": domains,
                "splits": splits,
                "rewrite_enabled": bool(args.rewrite),
                "annotation_warnings": warnings,
                "scores": compatible_scores,
                "details": compatible_details,
                "results_by_domain": results,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"\n结果已写入 {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
