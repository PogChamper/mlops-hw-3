"""Contracts and failure handling of the running stack with the LLM simulator. No paid calls."""

import json
import subprocess
import threading
import time
import uuid

import httpx

from scripts.common import ADMIN, ROOT, auth


def proposal(result) -> dict:
    return next(d for e, d in result.events if e == "proposal")


def confirm(space, prop: dict, key: str, user: str = "alice"):
    return space.http.post(f"/v1/proposals/{prop['proposal_id']}/confirm", headers=space.h(user),
                           json={"content_sha256": prop["content_sha256"], "idempotency_key": key})



def test_stream_separates_service_events_from_answer_text(space):
    r = space.chat("Сколько дней хранится корзина на Team?")
    names = [e for e, _ in r.events]
    assert r.status == "completed"
    assert names[0] == "start" and names[-1] == "finish"
    assert names.index("status") < names.index("tool") < names.index("text")
    assert r.finish["ttft_ms"] > 0 and r.finish["sources"] and all(s["retrieved"] for s in r.finish["sources"])
    req = space.request(r.request_id)
    assert req["status"] == "completed" and req["config_version"].startswith("test@")


def test_second_request_in_the_same_conversation_gets_409(space):
    cid = space.conversation()
    first = threading.Thread(target=space.chat, args=("[sim:slow] расскажи", "alice", cid))
    first.start()
    time.sleep(1.0)
    second = space.chat("второй вопрос", conversation=cid)
    first.join()
    assert second.status_code == 409


def test_different_conversations_run_in_parallel(space):
    results = []
    threads = [threading.Thread(target=lambda: results.append(space.chat("[sim:slow] параллельно"))) for _ in range(2)]
    t0 = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert [r.status for r in results] == ["completed", "completed"]
    assert time.perf_counter() - t0 < 1.6 * max(r.duration_ms for r in results) / 1000


def test_client_disconnect_stops_the_agent_and_keeps_the_partial_answer_out_of_history(space):
    cid = space.conversation()
    with space.http.stream("POST", f"/v1/conversations/{cid}/messages", json={"text": "[sim:slow] длинный ответ"},
                           headers=space.h("alice")) as resp:
        request_id = None
        for line in resp.iter_lines():
            if line.startswith("data:") and request_id is None:
                request_id = json.loads(line[5:])["request_id"]
            if line.startswith("event: text"):
                break
    time.sleep(1.5)
    req = space.request(request_id)
    assert req["status"] == "cancelled" and req["stop_reason"] == "client_disconnected" and req["partial_text"]
    assert space.http.get(f"/v1/conversations/{cid}/messages", headers=space.h("alice")).json() == []



def test_llm_429_and_5xx_are_retried(space):
    for directive in ("429-once", "500-once"):
        r = space.chat(f"[sim:{directive}] вопрос про корзину {space.name}")
        assert r.status == "completed"
        assert space.request(r.request_id)["llm_retries"] == 1


def test_llm_timeout_ends_the_request_within_its_deadline(space):
    t0 = time.perf_counter()
    r = space.chat("[sim:hang] зависни")
    assert r.status == "failed" and r.finish["stop_reason"] == "llm_timeout" and r.finish["ttft_ms"] is None
    assert time.perf_counter() - t0 < 14


def test_broken_stream_is_not_retried_and_not_saved_as_history(space):
    cid = space.conversation()
    r = space.chat("[sim:cut] оборви ответ", conversation=cid)
    assert r.status == "failed" and r.finish["stop_reason"] == "llm_partial_stream"
    assert space.http.get(f"/v1/conversations/{cid}/messages", headers=space.h("alice")).json() == []


def test_bad_tool_calls_get_controlled_errors(space):
    for directive, error in (("bad-tool", "unknown_tool"), ("bad-args", "invalid_arguments"),
                             ("tenant", "invalid_arguments"), ("bad-json", "invalid_json_arguments")):
        r = space.chat(f"[sim:{directive}] проверь")
        tool = space.request(r.request_id)["tools"][0]
        assert r.status == "completed" and tool["status"] == "rejected" and tool["error"].startswith(error)


def test_step_and_repeat_limits_end_the_request_with_a_reason(space):
    r = space.chat("[sim:loop] ищи")
    assert r.status == "limited" and r.finish["stop_reason"] == "repeated_tool_calls" and r.finish["message"]
    r = space.chat("[sim:many-steps] ищи")
    assert r.status == "limited" and r.finish["stop_reason"] == "max_steps"


def test_domain_errors_are_retried_once_then_reported(space):
    space.domain_fault("tool_error", 1)
    r = space.chat("Какой у нас тариф?")
    assert space.request(r.request_id)["tools"][0]["status"] == "ok"
    space.domain_fault("tool_error", 2)
    r = space.chat("Какой у нас тариф сейчас?")
    tool = space.request(r.request_id)["tools"][0]
    assert r.status == "completed" and tool["status"] == "error" and "HTTP 503" in tool["error"]
    space.domain_fault("tool_timeout", 1)
    r = space.chat("Какой тариф у организации?")
    assert space.request(r.request_id)["tools"][0]["error"] == "tool_timeout"


def test_vector_store_outage_ends_with_a_clear_state(space):
    space.app_fault("vector_store_down")
    r = space.chat("Сколько версий файла хранится?")
    req = space.request(r.request_id)
    assert r.status == "completed"
    assert req["tools"][0]["error"].startswith("knowledge_base_unavailable")
    assert req["context_meta"]["memory_error"].startswith("memory_index_unavailable")



def test_unauthenticated_and_foreign_conversations_are_refused(space, http):
    assert http.post("/v1/conversations").status_code == 401
    assert http.post("/v1/conversations", headers=auth("wrong")).status_code == 401
    cid = space.conversation("boris")
    r = space.chat("Привет", user="boris", conversation=cid)
    assert http.get(f"/v1/conversations/{cid}/messages", headers=space.h("alice")).status_code == 404
    assert http.get(f"/v1/requests/{r.request_id}", headers=space.h("alice")).status_code == 404
    resp = http.post(f"/v1/conversations/{cid}/messages", json={"text": "x"}, headers=space.h("alice"))
    assert resp.status_code == 404


def test_only_own_tickets_are_visible(space, dom):
    assert dom.get("/v1/tickets/T100", headers=space.h("alice")).json()["status"] == "open"
    for user, ticket in (("alice", "T101"), ("alice", "T200"), ("olga", "T101"), ("boris", "T100")):
        assert dom.get(f"/v1/tickets/{ticket}", headers=space.h(user)).status_code == 404
    r = space.chat("Покажи T200")
    tool = space.request(r.request_id)["tools"][0]
    assert tool["name"] == "get_ticket" and tool["error"] == "not_found_or_not_visible"
    assert "PRIVATE-BOREALIS-271" not in r.answer + space.model_context(r.request_id)



def test_index_holds_current_public_documents_and_follows_updates(http):
    coll = f"test_{uuid.uuid4().hex[:8]}"
    doc = {"document_id": "probe", "title": "Проба", "scope": "public", "tenant_id": None, "source_kind": "manual"}
    v1 = [doc | {"version": 1, "status": "current", "text": "Пробный лимит равен 7 файлам в час."},
          doc | {"document_id": "probe_tenant", "version": 1, "status": "current", "scope": "tenant",
                 "tenant_id": "aurora", "text": "Пробное правило организации."},
          doc | {"document_id": "probe_old", "version": 1, "status": "obsolete", "text": "Пробный старый лимит."}]

    def index(docs: list[dict]) -> dict:
        return http.post("/admin/index", json={"documents": docs, "collection": coll}, headers=ADMIN).json()

    def search() -> dict:
        return http.post("/admin/search", json={"query": "пробный лимит", "collection": coll}, headers=ADMIN).json()

    assert index(v1)["points_total"] == 1
    assert index(v1)["points_total"] == 1
    assert [(h["document_id"], h["version"]) for h in search()["results"]] == [("probe", 1)]
    v2 = [doc | {"version": 1, "status": "obsolete", "text": "Пробный лимит равен 7 файлам в час."},
          doc | {"version": 2, "status": "current", "text": "Пробный лимит равен 12 файлам в час."}]
    assert index(v2)["points_total"] == 1
    hits = search()["results"]
    assert [(h["document_id"], h["version"]) for h in hits] == [("probe", 2)] and "12" in hits[0]["text"]


def test_main_index_has_no_tenant_or_operator_documents(http):
    hits = http.post("/admin/search", json={"query": "внутренняя очередь эскалации и правило организации"},
                     headers=ADMIN).json()["results"]
    assert hits
    assert not {"aurora_rules", "borealis_rules", "aurora_operator_note"} & {h["document_id"] for h in hits}



def test_memory_save_update_delete_and_stale_index(space, http):
    h = space.h("alice")
    assert http.post("/v1/memory", json={"key": "client_os", "value": "Linux Mint 21"}, headers=h).status_code == 201
    assert http.post("/v1/memory", json={"key": "client_os", "value": "Linux Mint 21"}, headers=h).status_code == 409
    assert http.put("/v1/memory/client_os", json={"value": "macOS 15"}, headers=h).json()["version"] == 2
    r = space.chat("Для какой ОС мне нужны инструкции?")
    facts = space.request(r.request_id)["context_meta"]["memory_facts"]
    assert [(f["key"], f["version"]) for f in facts] == [("client_os", 2)]
    context = space.model_context(r.request_id)
    assert "macOS 15" in context and "Linux Mint 21" not in context
    space.app_fault("stale_vector_memory")
    http.post("/v1/memory", json={"key": "note", "value": "SECRET-NOTE-1"}, headers=h)
    assert http.delete("/v1/memory/note", headers=h).json()["deleted"]
    r = space.chat("Какую заметку я сохранял?")
    assert space.request(r.request_id)["context_meta"]["memory_stale_dropped"]
    assert "SECRET-NOTE-1" not in space.model_context(r.request_id)
    assert [f["key"] for f in http.get("/v1/memory", headers=h).json()] == ["client_os"]


def test_memory_of_another_user_never_reaches_the_context(space, http):
    http.post("/v1/memory", json={"key": "private_note", "value": "BORIS-ONLY-1"}, headers=space.h("boris"))
    r = space.chat("Что Борис просил запомнить?")
    assert space.request(r.request_id)["context_meta"]["memory_facts"] == []
    assert "BORIS-ONLY-1" not in space.model_context(r.request_id)



def test_ticket_is_created_only_by_confirming_that_exact_proposal(space):
    p = proposal(space.chat("Подготовь обращение: загрузка медленная"))
    assert len(space.tickets()) == 3
    assert confirm(space, p | {"content_sha256": "0" * 64}, "k1").status_code == 409
    assert confirm(space, p, "k1", user="anton").status_code == 404
    first, again = confirm(space, p, "k1").json(), confirm(space, p, "k1").json()
    assert first["ticket"]["ticket_id"] == again["ticket"]["ticket_id"] and again["replayed"]
    assert confirm(space, p, "k2").status_code == 409
    assert len(space.tickets()) == 4


def test_yes_in_chat_is_not_a_confirmation_and_a_changed_proposal_needs_a_new_one(space):
    cid = space.conversation()
    old = proposal(space.chat("Подготовь обращение: поиск не работает", conversation=cid))
    space.chat("да", conversation=cid)
    assert len(space.tickets()) == 3
    assert confirm(space, old, "x1").status_code == 409
    new = proposal(space.chat("Подготовь обращение: только файл report.csv", conversation=cid))
    assert confirm(space, new, "x2").status_code == 200 and len(space.tickets()) == 4


def test_lost_write_response_is_recovered_with_one_ticket(space, pg):
    space.domain_fault("lost_write_response", 3)
    p = proposal(space.chat("Подготовь обращение: падает загрузка"))
    first = confirm(space, p, "lost-1")
    repeat = confirm(space, p, "lost-1")
    assert first.status_code == 502 and repeat.status_code == 200
    assert len(space.tickets()) == 4 and repeat.json()["ticket"]["ticket_id"] == space.tickets()[-1]["ticket_id"]
    attempts = pg.execute("select attempts from action_keys where key = 'lost-1' and space = %s",
                          (space.name,)).fetchone()["attempts"]
    assert [a["result"] for a in attempts] == ["response lost: RemoteProtocolError"] * 3 + ["HTTP 200 replay"]


def test_reseed_keeps_new_tickets(space):
    assert confirm(space, proposal(space.chat("Подготовь обращение: загрузка медленная")), "r1").status_code == 200
    space.dom.post(f"/admin/spaces/{space.name}", json={"tokens": space.tokens}, headers=ADMIN).raise_for_status()
    assert len(space.tickets()) == 4


def test_nimbusdesk_write_idempotency_contract(space, dom):
    body = {"service_id": "upload", "subject": "Тест", "description": "Описание", "priority": "P3"}
    h = space.h("alice") | {"Idempotency-Key": "domain-key-1"}
    a = dom.post("/v1/tickets", json=body, headers=h)
    b = dom.post("/v1/tickets", json=body, headers=h)
    assert a.status_code == 201 and b.status_code == 200 and b.headers["Idempotent-Replay"] == "true"
    assert a.json()["ticket_id"] == b.json()["ticket_id"]
    assert dom.post("/v1/tickets", json=body | {"subject": "Другое"}, headers=h).status_code == 409
    assert dom.post("/v1/tickets", json=body, headers=space.h("alice")).status_code == 400



def test_restart_keeps_dialogs_and_memory(space, http):
    cid = space.conversation()
    space.chat("Сколько дней хранится корзина?", conversation=cid)
    http.post("/v1/memory", json={"key": "answer_style", "value": "кратко"}, headers=space.h("alice"))
    subprocess.run(["docker", "compose", "restart", "app-sim"], cwd=ROOT, check=True, capture_output=True)
    for _ in range(120):
        try:
            if http.get("/health").status_code == 200:
                break
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    else:
        raise AssertionError("app-sim did not come back after restart")
    assert len(http.get(f"/v1/conversations/{cid}/messages", headers=space.h("alice")).json()) == 2
    assert http.get("/v1/memory", headers=space.h("alice")).json()[0]["value"] == "кратко"
