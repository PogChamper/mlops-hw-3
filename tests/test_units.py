import asyncio
import uuid

import pytest

from app import agent, llm, rag, tools
from app.auth import Identity
from app.config import agent_config

ALICE = Identity(space="s", user_id="alice", tenant_id="aurora", token="tok-alice")


def ctx() -> tools.ToolContext:
    return tools.ToolContext(ALICE, uuid.uuid4(), uuid.uuid4(), 4, 800, 2.0)


@pytest.mark.parametrize("name,args,error", [
    ("drop_database", "{}", "unknown_tool"),
    ("get_ticket", "{not json", "invalid_json_arguments"),
    ("get_ticket", '{"ticket_id": "../admin"}', "invalid_arguments"),
    ("get_ticket", '{"ticket_id": "T200", "tenant_id": "borealis"}', "invalid_arguments"),
    ("get_account", '{"user_id": "boris"}', "invalid_arguments"),
    ("get_service_status", '{"service_id": "billing"}', "invalid_arguments"),
    ("create_ticket", '{"service_id": "upload", "subject": "x", "description": "y", "priority": "P0"}',
     "invalid_arguments"),
])
def test_tool_arguments_are_rejected_before_execution(name, args, error):
    outcome = asyncio.run(tools.execute(ctx(), name, args))
    assert outcome.status == "rejected"
    assert outcome.error.startswith(error)


def test_tool_schemas_have_no_identity_url_or_sql_arguments():
    for spec in tools.TOOL_SPECS:
        props = spec["function"]["parameters"].get("properties", {})
        assert not {"user_id", "tenant_id", "token", "url", "sql", "command"} & set(props)


def test_chunks_cover_the_text_and_ids_are_stable():
    text = "Первое предложение. " * 30 + "Последнее."
    chunks = rag.split_chunks(text, 120, 1)
    assert chunks[0].start == 0 and chunks[-1].end == len(text)
    assert all(len(c.text) <= 120 for c in chunks)
    assert rag.point_id("doc", 2, 0) == rag.point_id("doc", 2, 0) != rag.point_id("doc", 3, 0)


def test_context_overflow_drops_history_first_then_fails_explicitly():
    cfg = agent_config("test").model_copy(deep=True)
    cfg.context.max_input_tokens = 2400
    history = [{"role": "user", "content": "старый вопрос " * 40}, {"role": "assistant", "content": "ответ " * 40}] * 3
    facts = [{"key": f"k{i}", "value": "значение " * 20} for i in range(3)]
    turn = [{"role": "user", "content": "вопрос"}, {"role": "tool", "tool_call_id": "1", "content": "x" * 3000}]
    payload, trimmed = agent.fit_context(cfg, ALICE, history, facts, turn)
    assert trimmed["history_dropped"] == 6
    assert llm.estimate_tokens(payload) <= cfg.context.max_input_tokens
    cfg.context.max_input_tokens = 50
    with pytest.raises(agent.LimitReached, match="input_tokens"):
        agent.fit_context(cfg, ALICE, [], [], [{"role": "user", "content": "вопрос"}])


def test_sources_not_found_by_search_are_flagged():
    state = agent.RequestState(agent_config("test"), ALICE, uuid.uuid4(), uuid.uuid4(), "q", None)
    state.answer = "Лимит 1024 МиБ [upload_limits@v2], старое [upload_limits@v1] [upload_limits@v2]"
    state.retrieved = {("upload_limits", 2)}
    assert agent.cite(state) == [
        {"document_id": "upload_limits", "version": 2, "retrieved": True},
        {"document_id": "upload_limits", "version": 1, "retrieved": False},
    ]


def test_redact_removes_tokens_and_keys():
    text = agent.redact({"h": "Bearer abc.def", "k": "sk-" + "a" * 20, "t": "tok-alice"}, "tok-alice")
    assert "abc.def" not in text and "sk-aaaa" not in text and "tok-alice" not in text


def test_baseline_and_candidate_differ_only_by_prompt():
    base, cand = agent_config("baseline"), agent_config("candidate")
    assert base.version != cand.version and base.prompt != cand.prompt
    fields = ("model", "retrieval", "memory", "context", "limits")
    assert all(getattr(base, f) == getattr(cand, f) for f in fields)
