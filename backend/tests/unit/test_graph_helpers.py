from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from support.agents.graph import _cited_sources, context_window, text_of
from support.agents.state import RESET, merge_events


def test_merge_events_appends_and_resets() -> None:
    assert merge_events([{"type": "a"}], [{"type": "b"}]) == [{"type": "a"}, {"type": "b"}]
    assert merge_events([{"type": "a"}], [{"type": RESET}, {"type": "c"}]) == [{"type": "c"}]
    assert merge_events(None, None) == []


def test_context_window_never_starts_mid_tool_exchange() -> None:
    msgs = [
        HumanMessage("q1"),
        AIMessage("", tool_calls=[{"name": "t", "args": {}, "id": "1"}]),
        ToolMessage("r", tool_call_id="1"),
        AIMessage("a1"),
        HumanMessage("q2"),
        AIMessage("a2"),
    ]
    window = context_window(msgs, 4)  # naive slice would start at the ToolMessage
    assert isinstance(window[0], HumanMessage) and window[0].content == "q2"
    assert context_window(msgs, 100) == msgs


def test_text_of_keeps_only_customer_visible_text() -> None:
    blocks = [
        {"type": "reasoning", "summary": [{"text": "internal"}]},
        {"type": "output_text", "text": "Refunded ", "annotations": []},
        {"type": "text", "text": "$29."},
    ]
    assert text_of(AIMessage(blocks)) == "Refunded $29."
    assert (
        text_of(AIMessage([{"type": "refusal", "refusal": "I can't help with that."}]))
        == "I can't help with that."
    )


def test_text_of_handles_content_blocks() -> None:
    assert (
        text_of(AIMessage([{"type": "text", "text": "Hi "}, {"type": "text", "text": "there"}])) == "Hi there"
    )


def test_cited_sources_prefers_cited_articles() -> None:
    art = [{"source": "a", "title": "A", "url": "u1"}, {"source": "b", "title": "B", "url": "u2"}]
    msgs = [HumanMessage("q"), ToolMessage("..", tool_call_id="1", name="search_help_center", artifact=art)]
    assert [s["source"] for s in _cited_sources(msgs, "See [b].")] == ["b"]
    assert [s["source"] for s in _cited_sources(msgs, "No citation.")] == ["a", "b"]
    assert _cited_sources([HumanMessage("q")], "x") == []


def test_openai_models_use_responses_api_and_omit_temperature() -> None:
    from support.agents.llm import chat_model_kwargs
    from support.settings import Settings

    s = Settings(_env_file=None)  # type: ignore[call-arg]
    assert s.llm_model.startswith("openai:") and s.triage_model.startswith("openai:")
    kw = chat_model_kwargs(s.llm_model, s)
    assert kw["use_responses_api"] is True and "temperature" not in kw
    assert "use_responses_api" not in chat_model_kwargs("anthropic:claude-x", s)
    assert chat_model_kwargs("openai:x", Settings(llm_temperature=0.2, _env_file=None))["temperature"] == 0.2  # type: ignore[call-arg]


def test_gemini_chat_kwargs_and_embedder_builder() -> None:
    import pytest
    from pydantic import SecretStr

    from support.agents.llm import chat_model_kwargs
    from support.rag.embeddings import GeminiEmbedder, build_embedder
    from support.settings import Settings

    s = Settings(
        llm_model="google_genai:gemini-2.5-flash",
        embedding_provider="gemini",
        embedding_model="gemini-embedding-001",
        gemini_api_key=SecretStr("test-gemini-key"),
        _env_file=None,  # type: ignore[call-arg]
    )
    kw = chat_model_kwargs(s.llm_model, s)
    assert kw["api_key"] == "test-gemini-key"
    assert "use_responses_api" not in kw

    emb = build_embedder(s)
    assert isinstance(emb, GeminiEmbedder)
    assert emb.model_name == "gemini-embedding-001"
    assert emb.dim == 1536

    with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
        build_embedder(
            Settings(embedding_provider="gemini", gemini_api_key=None, _env_file=None)  # type: ignore[call-arg]
        )


async def test_gemini_embedder_batches_and_parses_vectors(monkeypatch: object) -> None:
    import httpx

    from support.rag.embeddings import GeminiEmbedder

    captured: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.content.decode())
        captured.append(body)
        n = len(body["requests"])
        return httpx.Response(200, json={"embeddings": [{"values": [0.5, 0.25]} for _ in range(n)]})

    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    def fake_client(*, timeout: float = 30.0) -> httpx.AsyncClient:
        return real_async_client(transport=transport, timeout=timeout)

    monkeypatch.setattr(httpx, "AsyncClient", fake_client)  # type: ignore[attr-defined]
    emb = GeminiEmbedder("k", model="models/gemini-embedding-001", dim=2, batch_size=2)
    docs = await emb.embed_documents(["a", "b", "c"])
    q = await emb.embed_query("hello")
    assert docs == [[0.5, 0.25], [0.5, 0.25], [0.5, 0.25]]
    assert q == [0.5, 0.25]
    assert len(captured) == 3  # 2 doc batches + 1 query batch
