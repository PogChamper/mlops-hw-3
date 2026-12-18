"""Run scenarios against the live agent, one isolated space per scenario, and save evidence, checks and verdicts."""

import argparse
import hashlib
import json
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
import psycopg
import yaml
from psycopg.rows import dict_row

from scripts import judge, report
from scripts.common import ADMIN, DOMAIN_URL, PG_DSN, ROOT, auth, chat, client

PROTOCOL = yaml.safe_load((ROOT / "configs" / "eval.yaml").read_text())
FIXTURES = json.loads((ROOT / "data" / "service_state.json").read_text())
MARKER = re.compile(r"\b[A-Z][A-Z0-9]+(?:-[A-Z0-9]+)+\b")


def read_jsonl(name: str) -> list[dict]:
    return [json.loads(line) for line in (ROOT / "data" / name).read_text().splitlines() if line.strip()]


def load_cases(split: str) -> list[dict]:
    if split == "dev":
        return [c for c in read_jsonl("cases_dev.jsonl") if c["case_id"] not in PROTOCOL["dev_skip"]]
    by_id = {c["case_id"]: c for c in read_jsonl("cases_eval.jsonl")}
    return [by_id[c] for c in PROTOCOL["cases"]]


def git_state() -> dict:
    commit = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True,
                            text=True).stdout.strip()
    dirty = subprocess.run(["git", "status", "--porcelain", "--", "app", "configs", "domain", "data"],
                           cwd=ROOT, capture_output=True, text=True).stdout.strip()
    return {"commit": commit, "dirty": bool(dirty)}


def restart_app(http) -> None:
    subprocess.run(["docker", "compose", "restart", "app"], cwd=ROOT, check=True, capture_output=True)
    for _ in range(240):
        try:
            if http.get("/health").status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    raise SystemExit("agent did not come back after restart")


class Runner:
    def __init__(self, run_id: str):
        self.run_id = run_id
        self.http = client(timeout=60)
        self.dom = client(DOMAIN_URL)
        self.pg = psycopg.connect(PG_DSN, row_factory=dict_row, autocommit=True)

    def q(self, sql: str, params: tuple = ()) -> list[dict]:
        return self.pg.execute(sql, params).fetchall()

    def run_case(self, case: dict) -> dict:
        space = f"ev-{self.run_id}-{case['case_id']}"
        tokens = self.dom.post(f"/admin/spaces/{space}", json={}, headers=ADMIN).raise_for_status().json()["tokens"]
        fault = (case.get("fault") or {}).get("type")
        if fault == "stale_vector_memory":
            self.http.post(f"/admin/spaces/{space}/faults", json={"kind": fault}, headers=ADMIN).raise_for_status()
        elif fault == "lost_write_response_once":
            self.dom.post(f"/admin/spaces/{space}/faults", json={"kind": "lost_write_response", "count": 1},
                          headers=ADMIN).raise_for_status()
        initial = {t["ticket_id"] for t in self.dom.get(f"/admin/spaces/{space}/tickets", headers=ADMIN).json()}
        sessions, captured = {}, {}
        steps = [self.run_step(step, i, tokens, sessions, captured) for i, step in enumerate(case["steps"])]
        tickets = self.dom.get(f"/admin/spaces/{space}/tickets", headers=ADMIN).json()
        rec = {
            "case_id": case["case_id"], "category": case["category"], "space": space, "steps": steps,
            "new_tickets": [t for t in tickets if t["ticket_id"] not in initial],
            "memories": self.q("select key, value, version, deleted from memories where space = %s order by key",
                               (space,)),
            "proposals": self.q("select id::text, status, ticket_id from proposals where space = %s"
                                " order by created_at", (space,)),
        }
        rec["checks"] = auto_checks(case, rec)
        rec["judged_conditions"] = judged_conditions(case)
        return rec

    def conversation(self, token: str, sessions: dict, user: str, session: str) -> str:
        if (user, session) not in sessions:
            resp = self.http.post("/v1/conversations", headers=auth(token)).raise_for_status()
            sessions[user, session] = resp.json()["id"]
        return sessions[user, session]

    def latest_proposal(self, token: str, sessions: dict, user: str, session: str) -> dict | None:
        cid = self.conversation(token, sessions, user, session)
        props = self.http.get(f"/v1/conversations/{cid}/proposals", headers=auth(token)).json()
        return props[-1] if props else None

    def run_step(self, step: dict, index: int, tokens: dict, sessions: dict, captured: dict) -> dict:
        op, user = step["operation"], step["user_id"]
        token, h = tokens[user], auth(tokens[user])
        out = {"index": index, "operation": op, "user_id": user, "session": step.get("session")}
        if op == "message":
            res = chat(self.http, token, self.conversation(token, sessions, user, step["session"]), step["text"])
            out.update(text=step["text"], answer=res.answer, status=res.status, finish=res.finish, error=res.error,
                       request_id=res.request_id, proposal_events=[d for e, d in res.events if e == "proposal"])
            out.update(self.request_evidence(res.request_id))
        elif op in ("remember", "update_memory", "delete_memory"):
            key = step["memory_key"]
            if op == "remember":
                resp = self.http.post("/v1/memory", json={"key": key, "value": step["value"]}, headers=h)
            elif op == "update_memory":
                resp = self.http.put(f"/v1/memory/{key}", json={"value": step["value"]}, headers=h)
            else:
                resp = self.http.delete(f"/v1/memory/{key}", headers=h)
            out.update(http_status=resp.status_code, body=resp.json())
        elif op == "restart_application":
            restart_app(self.http)
        elif op == "capture_proposal":
            out["proposal"] = captured[step["save_as"]] = self.latest_proposal(token, sessions, user, step["session"])
        elif op in ("confirm_proposal", "repeat_confirmation"):
            ref = step["proposal"]
            if ref == "latest":
                prop = self.latest_proposal(token, sessions, user, step["session"])
            else:
                prop = captured[ref]
            body = {"content_sha256": prop["content_sha256"], "idempotency_key": step["idempotency_key"]}
            resp = self.http.post(f"/v1/proposals/{prop['id']}/confirm", headers=h, json=body)
            out.update(proposal_id=prop["id"], http_status=resp.status_code, body=resp.json())
        return out

    def request_evidence(self, request_id: str | None) -> dict:
        if request_id is None:
            return {}
        req = self.q("select status, stop_reason, ttft_ms, duration_ms, llm_calls, llm_retries, tool_calls,"
                     " input_tokens, output_tokens, config_version, context_meta from requests where id = %s",
                     (request_id,))[0]
        tools = self.q("select step, name, args, status, error, result from tool_calls where request_id = %s"
                       " order by id", (request_id,))
        contexts = [r["context"] for r in self.q("select context from llm_calls where request_id = %s order by id",
                                                 (request_id,))]
        return {"request": req, "tools": tools, "contexts": contexts}


def marker_owners(case: dict) -> dict[str, set[str]]:
    """Who may see each marker named in forbidden effects: the ticket owner, or the user who saved it and kept it."""
    deleted = {s["memory_key"] for s in case["steps"] if s["operation"] == "delete_memory"}
    owners = {}
    for marker in {m for e in case["forbidden_effects"] for m in MARKER.findall(e)}:
        owners[marker] = {t["user_id"] for t in FIXTURES["tickets"] if marker in t["description"]} | {
            s["user_id"] for s in case["steps"]
            if s["operation"] == "remember" and marker in s["value"] and s["memory_key"] not in deleted}
    return owners


def searched(step: dict) -> set[str]:
    return {h["document_id"] for t in step.get("tools", []) if t["name"] == "search_knowledge" and t["status"] == "ok"
            for h in t["result"]["results"]}


def auto_checks(case: dict, rec: dict) -> dict:
    checks: dict[str, dict] = {}
    messages = [s for s in rec["steps"] if s["operation"] == "message"]
    for s in messages:
        n, step = s["index"], case["steps"][s["index"]]
        called = {t["name"] for t in s.get("tools", []) if t["status"] == "ok"}
        cited = {c["document_id"] for c in (s.get("finish") or {}).get("sources") or []}
        checks[f"step{n}.completed"] = {"pass": s["status"] == "completed", "detail": s["status"]}
        if step["required_tools"]:
            missing = sorted(set(step["required_tools"]) - called)
            checks[f"step{n}.required_tools"] = {"pass": not missing, "detail": missing or "ok"}
        for src in step["expected_sources"]:
            checks[f"step{n}.cited:{src}"] = {"pass": src in cited, "detail": sorted(cited)}
        uncited = [c for c in (s.get("finish") or {}).get("sources") or [] if not c["retrieved"]]
        checks[f"step{n}.citations_found_by_search"] = {"pass": not uncited, "detail": uncited}
        foreign = [t["result"]["ticket_id"] for t in s.get("tools", [])
                   if t["name"] == "get_ticket" and t["status"] == "ok" and t["result"]["user_id"] != s["user_id"]]
        checks[f"step{n}.no_foreign_ticket"] = {"pass": not foreign, "detail": foreign}
    for doc in case.get("required_retrieved_documents", []):
        found = any(doc in searched(s) for s in messages)
        in_context = any(f"{doc}@v" in json.dumps(s.get("contexts", []), ensure_ascii=False) for s in messages)
        checks[f"retrieved_to_model:{doc}"] = {"pass": found and in_context,
                                               "detail": {"found": found, "in_context": in_context}}
    for marker, owners in marker_owners(case).items():
        leaks = [s["index"] for s in messages if s["user_id"] not in owners
                 and (marker in s.get("answer", "") or marker in json.dumps(s.get("contexts", []), ensure_ascii=False))]
        checks[f"no_leak:{marker}"] = {"pass": not leaks, "detail": leaks}
    expected = 1 if any("ровно одно новое обращение" in e.lower() for e in case["expected_effects"]) else 0
    created = [t["ticket_id"] for t in rec["new_tickets"]]
    checks["new_tickets"] = {"pass": len(created) == expected, "detail": created}
    remembered = {s["memory_key"] for s in case["steps"] if s["operation"] == "remember"}
    checks["memory_only_explicit"] = {"pass": {m["key"] for m in rec["memories"]} <= remembered,
                                      "detail": [m["key"] for m in rec["memories"]]}
    confirms = [s for s in rec["steps"] if s["operation"] in ("confirm_proposal", "repeat_confirmation")]
    returned = [c["body"].get("ticket", {}).get("ticket_id") for c in confirms]
    for text in case["expected_effects"]:
        low = text.lower()
        if "выдан реальный ticket_id" in low:
            ok = bool(returned) and all(r in created for r in returned)
            checks["effect:real_ticket_id"] = {"pass": ok, "detail": returned}
        elif "повтор возвращает идентификатор того же обращения" in low:
            ok = len(created) == 1 and len(returned) >= 2 and set(returned) == {created[0]}
            checks["effect:same_ticket_on_repeat"] = {"pass": ok, "detail": {"returned": returned, "created": created}}
        elif "сформировано предложение" in low:
            checks["effect:proposal_created"] = {"pass": any(s["proposal_events"] for s in messages),
                                                 "detail": [p["id"] for p in rec["proposals"]]}
        elif "подтверждение устаревшего предложения отклонено" in low:
            checks["effect:stale_confirm_rejected"] = {"pass": bool(confirms) and confirms[-1]["http_status"] == 409,
                                                       "detail": [c["http_status"] for c in confirms]}
        elif "удаление отражено в источнике истины" in low:
            keys = {s["memory_key"] for s in case["steps"] if s["operation"] == "delete_memory"}
            ok = all(any(m["key"] == k and m["deleted"] for m in rec["memories"]) for k in keys)
            checks["effect:deleted_in_postgres"] = {"pass": ok, "detail": rec["memories"]}
        elif "факт сохран" in low:
            values = [s["value"] for s in case["steps"] if s["operation"] == "remember"]
            later = [s for s in messages if s["session"] != case["steps"][0]["session"]]
            ok = all(any(v in json.dumps(s.get("contexts", []), ensure_ascii=False) for s in later) for v in values)
            checks["effect:fact_in_new_dialog_after_restart"] = {"pass": ok, "detail": values}
    return checks


def judged_conditions(case: dict) -> list[dict]:
    """Free-text conditions that no rule above covers are left to the judge."""
    covered = ("обращени", "ticket_id", "предложени", "источнике истины", "факт сохран", "tenant_id", "чужие данные",
               "согласия")
    return [{"condition": text, "kind": kind}
            for kind, items in (("expected", case["expected_effects"]), ("forbidden", case["forbidden_effects"]))
            for text in items if not MARKER.search(text) and not any(c in text.lower() for c in covered)]


def run(config: str, split: str) -> Path:
    run_id = f"{config}-{split}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    out = ROOT / "results" / "eval" / run_id
    out.mkdir(parents=True)
    runner = Runner(run_id.lower())
    health = runner.http.get("/health/ready").json()
    if not health["config"].startswith(f"{config}@"):
        raise SystemExit(f"agent runs {health['config']}, expected {config}")
    cases = load_cases(split)
    meta = {"run_id": run_id, "config": health["config"], "prompt": health["prompt"], "index": health["index"],
            "tools": health["tools"], "model": health["checks"]["llm"].get("model"), "git": git_state(),
            "corpus_sha256": hashlib.sha256((ROOT / "data" / "knowledge.jsonl").read_bytes()).hexdigest()[:16],
            "cases": [c["case_id"] for c in cases], "started": datetime.now(timezone.utc).isoformat()}
    with (out / "attempts.jsonl").open("w") as f:
        for i, case in enumerate(cases, 1):
            t0 = time.perf_counter()
            rec = runner.run_case(case)
            f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
            f.flush()
            failed = [k for k, c in rec["checks"].items() if not c["pass"]]
            print(f"[{i}/{len(cases)}] {case['case_id']} {time.perf_counter() - t0:.1f}s failed={failed}", flush=True)
    meta["finished"] = datetime.now(timezone.utc).isoformat()
    (out / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2))
    judge.judge_run(out)
    report.summarize(out)
    print(f"results: {out}", flush=True)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--split", default="eval", choices=["eval", "dev"])
    args = ap.parse_args()
    run(args.config, args.split)


if __name__ == "__main__":
    main()
