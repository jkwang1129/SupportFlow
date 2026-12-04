"""Unit tests for WP-10 embedding vector-space isolation and local-hash guards."""

from __future__ import annotations

from ai.rag import llama_engine, pipeline, store


def _unexpected(*_args, **_kwargs):
    raise AssertionError("Unexpected DB or remote model call")


def test_store_search_blocks_local_hash_without_db(monkeypatch):
    monkeypatch.setattr(store, "connect", _unexpected)
    assert store.search("TENANT_A", [0.1, 0.2], embedding_model="local-hash") == []


def test_store_search_filters_by_embedding_model(monkeypatch):
    executed: list[tuple[str, list]] = []

    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            executed.append((sql, list(params or [])))

        def fetchall(self):
            return [
                {
                    "id": 1,
                    "doc_id": 10,
                    "chunk_no": 0,
                    "content": "SLA rules",
                    "embedding_model": "qwen:text-embedding-v3",
                    "doc_title": "SLA",
                    "doc_status": 3,
                    "source_authority": "official",
                    "score": 0.91,
                    "create_time": None,
                }
            ]

    class FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, *_args, **_kwargs):
            return None

        def cursor(self):
            return FakeCursor()

    monkeypatch.setattr(store, "connect", lambda: FakeConn())
    rows = store.search(
        "TENANT_A",
        [0.25, 0.75],
        top_k=3,
        published_only=True,
        embedding_model="qwen:text-embedding-v3",
    )
    assert len(rows) == 1
    sql_text, params = executed[1]
    assert "AND c.embedding_model = %s" in sql_text
    assert "qwen:text-embedding-v3" in params
    assert "d.status = 3 AND d.index_status = 3" in sql_text


def test_store_hybrid_search_skips_vector_leg_for_local_hash(monkeypatch):
    monkeypatch.setattr(store, "search", _unexpected)
    kw_calls: list[tuple] = []

    def fake_keyword(tenant_code, query, top_k=5, doc_ids=None, *, published_only=False):
        kw_calls.append((tenant_code, query, top_k, doc_ids, published_only))
        return [{"id": 5, "doc_id": 10, "chunk_no": 1, "content": "退款政策", "score": 0.7}]

    monkeypatch.setattr(store, "keyword_search", fake_keyword)
    rows = store.hybrid_search(
        "TENANT_A",
        "退款政策",
        [0.1, 0.9],
        top_k=5,
        embedding_model="local-hash",
    )
    assert len(kw_calls) == 1
    assert [row["id"] for row in rows] == [5]
    assert rows[0]["vector_score"] is None
    assert rows[0]["keyword_score"] == 0.7


def test_pipeline_hybrid_marks_vector_degraded_and_skips_vector_on_local_hash(monkeypatch):
    monkeypatch.setattr(
        pipeline.embedding_module,
        "embed_texts",
        lambda texts, **_kwargs: ([[0.5, 0.5]] * len(texts), "local-hash"),
    )
    captured: list[tuple] = []

    def fake_hybrid(tenant_code, query, query_vector, **kwargs):
        captured.append((tenant_code, query, query_vector, kwargs))
        return [{"id": 9, "doc_id": 22, "chunk_no": 0, "content": "SLA", "score": 0.5}]

    monkeypatch.setattr(store, "hybrid_search", fake_hybrid)
    result = pipeline.search("TENANT_A", "SLA", top_k=5, search_mode="hybrid")
    assert result["vector_source"] == "local-hash"
    assert result["vector_degraded"] is True
    assert captured[0][2] is None
    assert captured[0][3]["embedding_model"] == "local-hash"


def test_builtin_and_llama_pass_embedding_model_to_store_search(monkeypatch):
    seen: list[str | None] = []
    monkeypatch.setattr(
        pipeline.embedding_module,
        "embed_texts",
        lambda texts, **_kwargs: ([[0.3, 0.7]] * len(texts), "qwen:text-embedding-v3"),
    )

    def fake_search(tenant_code, vector, top_k=5, doc_ids=None, *, published_only=False, embedding_model=None):
        seen.append(embedding_model)
        return [{"id": 1, "doc_id": 10, "chunk_no": 0, "content": "ok", "score": 0.88}]

    monkeypatch.setattr(store, "search", fake_search)
    res_builtin = pipeline._builtin_search("TENANT_A", "SLA", top_k=5)
    res_llama = llama_engine.search("TENANT_A", "SLA", top_k=5)
    assert res_builtin["mode"] == "vector" and res_llama["mode"] == "vector"
    assert seen == ["qwen:text-embedding-v3", "qwen:text-embedding-v3"]
