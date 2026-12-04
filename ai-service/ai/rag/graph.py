"""知识问答的编排：检索 → 判断 → （不够就改写重检）→ 生成带引用的回答 → 校验引用。

**为什么用 LangGraph**：这条链路不是"一步接一步"那么简单，中间有分支——
召回结果够不够？不够要不要换个问法再查一次？回答里的引用编号有没有越界？
用 LangGraph 的 StateGraph 把这几步和分支画出来，比写一长串 if/else 清楚得多，
每一步的输入输出也都能记录下来（前端能展示"这次是怎么查的"）。

流程图：

    retrieve ──▶ grade ──┬─(够)──▶ answer ──▶ verify ──▶ END
                ▲        ├─(不够且有预算)─▶ rewrite ──┐
                └─────────────────────────────────┘
                         └─(不够且预算耗尽)─▶ abstain ──▶ END

没装 langgraph 时退化成同样步骤的线性实现（`_linear_flow`），
差别只是"没有显式的图"，流程和结果一致——服务不会因为少一个包就不可用。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, TypedDict

import psycopg

from ..config import get_settings
from ..core.trace import get_trace_id
from . import grounded_reply, retriever, store
from .grounded_reply import POLICY_REVIEW_REASONS
from .store import query_terms

logger = logging.getLogger(__name__)

# 召回质量阈值：两种检索口径的分数不在一个量纲上，要分开设（可用环境变量覆盖）
#   vector  → 余弦相似度，默认 0.35：中文短问句和正确切片的相似度常在 0.4~0.7，
#             定高了会把"确实查得到"判成"资料不足"；
#   keyword → 命中片段占比，默认 0.12：分母是查询片段数，基数小。
VECTOR_MIN_SCORE = 0.35
KEYWORD_MIN_SCORE = 0.12
RERANK_MIN_SCORE = 0.15


def thresholds() -> tuple[float, float]:
    """当前生效的阈值（配置里能改，排障时不用改代码重启）。"""
    settings = get_settings()
    vector = float(getattr(settings, "rag_vector_min_score", VECTOR_MIN_SCORE) or VECTOR_MIN_SCORE)
    keyword = float(getattr(settings, "rag_keyword_min_score", KEYWORD_MIN_SCORE) or KEYWORD_MIN_SCORE)
    return vector, keyword


def rerank_threshold() -> float:
    settings = get_settings()
    return float(getattr(settings, "rag_rerank_min_score", RERANK_MIN_SCORE) or RERANK_MIN_SCORE)


# 最多改写重检几次（防死循环）
MAX_REWRITE_ROUNDS = 1


class RagState(TypedDict, total=False):
    """图里流转的状态。每个节点返回要更新的字段即可。"""

    question: str
    tenant_code: str
    top_k: int
    doc_ids: list[int] | None
    published_only: bool
    search_mode: str | None
    query: str            # 当前这一轮实际用的检索问法
    hits: list[dict]      # 召回的切片
    mode: str             # 检索口径
    enough: bool          # 召回够不够
    rounds: int           # 已经改写了几次
    max_rewrite_rounds: int
    answer: str
    answer_generated: bool
    extractive_only: bool
    require_grounded_reply: bool
    policy_review: bool
    citations: list[dict]
    history: list[dict] | None
    slots: dict[str, Any] | None
    abstention_reason: str | None
    steps: list[dict]     # 每一步的执行记录，前端展示"编排过程"用


def _step(state: RagState, node: str, detail: str, **extra: Any) -> list[dict]:
    """记一条执行轨迹（累加，不覆盖）。"""
    steps = list(state.get("steps") or [])
    steps.append({"node": node, "detail": detail, "sequence": len(steps) + 1,
                  "traceId": get_trace_id() or None, "schemaVersion": 1, **extra})
    return steps


# --------------------------------------------------------------------------- 节点


def node_retrieve(state: RagState) -> dict:
    """检索：拿当前问法去知识库捞最相关的切片。"""
    query = state.get("query") or state["question"]
    extra = {"search_mode": state["search_mode"]} if state.get("search_mode") is not None else {}
    result = {"mode": "empty-scope", "results": []} if state.get('doc_ids') == [] else retriever.retrieve_with_meta(
        query=query,
        tenant_code=state["tenant_code"],
        top_k=state.get("top_k", 5),
        doc_ids=state.get("doc_ids"),
        published_only=state.get('published_only', False),
        **extra,
    )
    hits = result.get("results") or []
    mode = result.get("mode") or "vector"
    return {
        "query": query,
        "hits": hits,
        "mode": mode,
        "steps": _step(state, "retrieve",
                       f"用「{query}」检索，命中 {len(hits)} 条（{mode}）",
                       hitCount=len(hits), mode=mode),
    }


def node_grade(state: RagState) -> dict:
    """判断召回够不够：有没有结果 + 最高分有没有过阈值。"""
    hits = state.get("hits") or []
    mode = state.get("mode") or ""
    vector_min, keyword_min = thresholds()
    if mode == "hybrid_rerank":
        threshold = rerank_threshold()
        top = max((float(hit.get("rerank_score", hit.get("score")) or 0) for hit in hits), default=0.0)
        leg_ok = any(
            (hit.get("vector_score") is not None and float(hit["vector_score"]) >= vector_min)
            or (hit.get("keyword_score") is not None and float(hit["keyword_score"]) >= keyword_min)
            for hit in hits
        )
        has_leg_scores = any(
            hit.get("vector_score") is not None or hit.get("keyword_score") is not None
            for hit in hits
        )
        enough = bool(hits) and top >= threshold and (leg_ok or not has_leg_scores)
    elif mode == "hybrid":
        has_leg_scores = any(
            hit.get("vector_score") is not None or hit.get("keyword_score") is not None
            for hit in hits
        )
        top = max((float(hit.get("score") or 0) for hit in hits), default=0.0)
        if has_leg_scores:
            threshold = keyword_min
            enough = any(
                (hit.get("vector_score") is not None and float(hit["vector_score"]) >= vector_min)
                or (hit.get("keyword_score") is not None and float(hit["keyword_score"]) >= keyword_min)
                for hit in hits
            )
        else:
            threshold = 0.012
            enough = bool(hits) and top >= threshold
    else:
        keyword_mode = "keyword" in mode
        threshold = keyword_min if keyword_mode else vector_min
        top = max((float(hit.get("score") or 0) for hit in hits), default=0.0)
        enough = bool(hits) and top >= threshold
    # 这一行是"为什么答不上来"的第一现场：命中几条、走的是向量还是关键词、
    # 最高分多少、阈值多少、判定够不够——一眼能看出是"没检索到"还是"检索到了但被判不够"
    logger.info("召回判分 queryChars=%d 命中=%d 模式=%s 最高分=%.4f 阈值=%.4f 判定=%s",
                len(state.get("query") or ""), len(hits), state.get("mode"),
                top, threshold, "够用" if enough else "不够")
    return {
        "enough": enough,
        "steps": _step(state, "grade",
                       f"最高分 {top:.3f}（阈值 {threshold}）→ "
                       + ("资料够用，直接回答" if enough else "资料不够，换个问法再查"),
                       topScore=round(top, 4), threshold=threshold, enough=enough),
    }


def node_rewrite(state: RagState) -> dict:
    """改写问法：把长问题拆成关键词再查一次。

    这里**故意不用大模型改写**：一次改写就多一次模型调用、多一份 token 成本，
    而"把'退货多久能到账'拆成'退货 到账'"这件事规则完全够用（复用的是关键词检索
    那套切片段逻辑）。需要更聪明的改写时，把这个节点换成调模型即可。
    """
    terms = query_terms(state["question"], max_terms=6)
    rewritten = " ".join(terms) if terms else state["question"]
    return {
        "query": rewritten,
        "rounds": int(state.get("rounds") or 0) + 1,
        "steps": _step(state, "rewrite", f"改写问法为「{rewritten}」", rewritten=rewritten),
    }


async def node_answer(state: RagState) -> dict:
    """生成回答：把召回切片编号后交给模型，要求它按 [1][2] 标注出处。"""
    from ..services.rag import compose_answer_details

    raw_hits = state.get("hits") or []
    require_grounded = state.get("require_grounded_reply", False)
    governed_hits = grounded_reply.govern_authority_hits(
        state["question"], raw_hits, grounded_only=require_grounded
    )
    answer = await compose_answer_details(
        question=state["question"],
        hits=raw_hits,
        tenant_code=state.get("tenant_code") or "",
        extractive_only=state.get("extractive_only", False),
        require_grounded_reply=require_grounded,
        policy_review=state.get("policy_review", False),
        history=state.get("history") or [],
        slots=state.get("slots") or {},
    )
    return {
        "hits": governed_hits,
        "answer": answer.text,
        "answer_generated": answer.generated,
        "citations": answer.citations,
        "enough": answer.abstention_reason is None,
        "abstention_reason": answer.abstention_reason,
        "steps": _step(state, "answer",
                       f"使用 {len(answer.citations)} 条资料生成回答或展示原文",
                       citationCount=len(answer.citations)),
    }


def node_verify(state: RagState) -> dict:
    """Withhold generated claims when any reference falls outside the evidence."""
    from ..services.rag import OVERSIZED_CITATION_INDEX, has_extractive_support, verify_citations

    answer = state.get("answer") or ""
    citations = state.get("citations") or []
    if reason := state.get('abstention_reason'):
        return {"steps": _step(state, "verify", "停止返回生成正文", kept=0, reason=reason)}
    if state.get("answer_generated") is False:
        return {"steps": _step(state, "verify", "保留检索原文和来源", kept=len(citations), dropped=[])}

    strict = bool(state.get("require_grounded_reply") or getattr(get_settings(), "rag_strict_citations", False))
    kept, dropped = verify_citations(answer, citations, strict=strict)
    oversized = bool(OVERSIZED_CITATION_INDEX.search(answer))
    if dropped or oversized:
        return {
            "answer": "回答引用未通过校验。请补充问题细节，或联系人工客服处理。",
            "citations": [],
            "enough": False,
            "abstention_reason": "invalid_citation",
            "steps": _step(state, "verify", "回答引用未通过校验", kept=0, dropped=dropped, oversized=oversized),
        }
    if strict and not kept:
        return {
            "answer": "回答缺少有效资料引用。请补充问题细节，或联系人工客服处理。",
            "citations": [],
            "enough": False,
            "abstention_reason": "missing_citations",
            "steps": _step(state, "verify", "回答缺少有效引用", kept=0, dropped=[]),
        }
    if state.get("extractive_only") and not has_extractive_support(answer, kept):
        return {
            "answer": "资料未能支持回答中的原句。请补充问题细节，或联系人工客服处理。",
            "citations": [],
            "enough": False,
            "abstention_reason": "unsupported_claim",
            "steps": _step(state, "verify", "回答未通过逐句原文核查", kept=0, dropped=[]),
        }

    return {
        "citations": kept,
        "steps": _step(state, "verify",
                       f"校验引用：保留 {len(kept)} 条", kept=len(kept), dropped=[]),
    }


def node_abstain(state: RagState) -> dict:
    """Deterministic policy: exhausted evidence budget cannot enter generation."""
    reason = ("empty_document_scope" if state.get('doc_ids') == [] else
              "retrieval_unavailable" if state.get("mode") == "error" else "insufficient_evidence")
    return {
        "answer": "当前知识库资料不足，无法可靠回答这个问题。请补充问题细节，或联系人工客服处理。",
        "citations": [],
        "enough": False,
        "abstention_reason": reason,
        "steps": _step(state, "abstain", "资料不足，停止生成并提示澄清或联系人工", reason=reason),
    }


def _route_after_grade(state: RagState) -> str:
    if state.get('doc_ids') == []:
        return 'abstain'
    if state.get("enough"):
        return "answer"
    if int(state.get("rounds") or 0) < state.get("max_rewrite_rounds", MAX_REWRITE_ROUNDS):
        return "rewrite"
    return "abstain"


# --------------------------------------------------------------------------- 图


def langgraph_available() -> bool:
    import importlib.util

    try:
        return importlib.util.find_spec("langgraph.graph") is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


def engine_name() -> str:
    return "langgraph" if langgraph_available() else "linear"


def _build_graph():
    from langgraph.graph import END, StateGraph

    builder = StateGraph(RagState)
    builder.add_node("retrieve", node_retrieve)
    builder.add_node("grade", node_grade)
    builder.add_node("rewrite", node_rewrite)
    builder.add_node("answer", node_answer)
    builder.add_node("verify", node_verify)
    builder.add_node("abstain", node_abstain)

    builder.set_entry_point("retrieve")
    builder.add_edge("retrieve", "grade")
    builder.add_conditional_edges("grade", _route_after_grade,
                                  {"answer": "answer", "rewrite": "rewrite", "abstain": "abstain"})
    builder.add_edge("rewrite", "retrieve")
    builder.add_edge("answer", "verify")
    builder.add_edge("verify", END)
    builder.add_edge("abstain", END)
    return builder.compile()


_graph = None


async def ask(question: str, tenant_code: str, top_k: int = 5,
              doc_ids: list[int] | None = None, *, published_only: bool = False,
              max_rewrite_rounds: int = MAX_REWRITE_ROUNDS,
              search_mode: str | None = None,
              history: list[dict] | None = None,
              slots: dict[str, Any] | None = None) -> dict:
    """知识问答主入口：编排一条完整的"查资料 → 回答 → 标出处"链路。"""
    global _graph
    from .document_scope import document_scope, published_policy
    from .pipeline import resolve_search_mode
    doc_ids = document_scope(doc_ids)
    published_only = published_policy(published_only)
    if search_mode is not None:
        search_mode = resolve_search_mode(search_mode)
    if type(max_rewrite_rounds) is not int or not 0 <= max_rewrite_rounds <= MAX_REWRITE_ROUNDS:
        raise ValueError(f'max_rewrite_rounds must be an integer from 0 to {MAX_REWRITE_ROUNDS}')
    settings = get_settings()
    state: RagState = {
        "question": question,
        "tenant_code": tenant_code,
        "top_k": top_k,
        "doc_ids": doc_ids,
        "published_only": published_only,
        "search_mode": search_mode,
        "extractive_only": getattr(settings, "rag_require_extractive_support", False),
        "require_grounded_reply": published_only and getattr(settings, "rag_require_grounded_reply", False),
        "policy_review": getattr(settings, "rag_require_policy_review", False),
        "history": list(history) if history else [],
        "slots": dict(slots) if slots else {},
        "query": question,
        "rounds": 0,
        "max_rewrite_rounds": max_rewrite_rounds,
        "steps": [],
    }
    if langgraph_available():
        if _graph is None:
            _graph = _build_graph()
            logger.info("知识问答编排已就绪：LangGraph StateGraph")
        final: RagState = await _graph.ainvoke(state)
    else:
        logger.info("知识问答编排：线性实现（未装 langgraph，建议 pip install langgraph）")
        final = await _linear_flow(state)

    if published_only and final.get('hits'):
        try:
            current = await asyncio.to_thread(store.published_evidence_is_current, tenant_code, final['hits'], doc_ids)
        except (psycopg.Error, ValueError, TypeError, KeyError) as failure:
            logger.warning('知识来源复核失败 errorType=%s', type(failure).__name__)
            current = False
        if not current:
            final.update(answer='当前资料已变化或暂时无法核验。请稍后重试，或联系人工客服处理。', citations=[], hits=[],
                         enough=False, abstention_reason='stale_evidence',
                         steps=_step(final, 'verify_source', '拒绝返回已失效或无法核验的来源'))

    reason = final.get('abstention_reason') or None
    return {
        "question": question,
        "answer": final.get("answer") or "",
        "citations": final.get("citations") or [],
        "retrieved": final.get("hits") or [],
        "mode": final.get("mode"),
        "engine": engine_name(),
        "enough": bool(final.get("enough")),
        "decision": "answer" if final.get("enough") else "abstain",
        "abstention_reason": reason,
        "handoff_recommended": reason in POLICY_REVIEW_REASONS,
        "trace_id": get_trace_id() or None,
        "steps": final.get("steps") or [],
    }


async def _linear_flow(state: RagState) -> RagState:
    """没装 langgraph 时的等价实现：步骤、分支判断完全一致，只是写成顺序代码。"""
    state.update(await asyncio.to_thread(node_retrieve, state))
    state.update(node_grade(state))
    while _route_after_grade(state) == 'rewrite':
        state.update(node_rewrite(state))
        state.update(await asyncio.to_thread(node_retrieve, state))
        state.update(node_grade(state))
    if _route_after_grade(state) == 'answer':
        state.update(await node_answer(state))
        state.update(node_verify(state))
    else:
        state.update(node_abstain(state))
    return state
