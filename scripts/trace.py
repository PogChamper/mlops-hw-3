"""Export a trace from Postgres into results/traces/NAME.json.

python -m scripts.trace request REQUEST_ID NAME   stages of one user request in time order
python -m scripts.trace write PROPOSAL_ID NAME    a ticket write: proposal, confirmations, write attempts, stored ticket
"""

import json
import sys

import psycopg
from psycopg.rows import dict_row

from scripts.common import PG_DSN, ROOT


def request_trace(pg, request_id: str) -> dict:
    req = pg.execute("select * from requests where id = %s", (request_id,)).fetchone()
    messages = pg.execute("select role, content, sources, created_at from messages where request_id = %s order by id",
                          (request_id,)).fetchall()
    llm = pg.execute("select 'llm' as stage, step, created_at, model, prompt_version, params, status, error,"
                     " input_tokens, output_tokens, usage_source, ttft_ms, duration_ms, context, output, tool_calls"
                     " from llm_calls where request_id = %s", (request_id,)).fetchall()
    tools = pg.execute("select 'tool' as stage, step, created_at, name, args, status, error, result, duration_ms"
                       " from tool_calls where request_id = %s", (request_id,)).fetchall()
    return {"request": req, "messages": messages, "stages": sorted(llm + tools, key=lambda s: s["created_at"])}


def write_trace(pg, proposal_id: str) -> dict:
    proposal = pg.execute("select * from proposals where id = %s", (proposal_id,)).fetchone()
    confirmations = pg.execute("select key, status, ticket, attempts, created_at from action_keys"
                               " where proposal_id = %s order by created_at", (proposal_id,)).fetchall()
    with psycopg.connect(PG_DSN.rsplit("/", 1)[0] + "/domain", row_factory=dict_row) as dom:
        stored = dom.execute("select i.key, i.created_at, t.* from idempotency i left join tickets t"
                             " on t.space = i.space and t.ticket_id = i.ticket_id where i.space = %s and i.key = %s",
                             (proposal["space"], f"proposal-{proposal_id}")).fetchall()
    return {"proposal": proposal, "confirmations": confirmations, "nimbusdesk_records": stored}


def main() -> None:
    kind, ident, name = sys.argv[1:4]
    with psycopg.connect(PG_DSN, row_factory=dict_row) as pg:
        doc = request_trace(pg, ident) if kind == "request" else write_trace(pg, ident)
    out = ROOT / "results" / "traces" / f"{name}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(doc, ensure_ascii=False, indent=1, default=str))
    if kind == "request":
        r = doc["request"]
        print(f"{name}: {r['status']} stop={r['stop_reason']} config={r['config_version']} ttft={r['ttft_ms']} "
              f"duration={r['duration_ms']} memory={r['context_meta']}")
        for s in doc["stages"]:
            what = (f"tool {s['name']} {s['status']} {s['error'] or ''}" if s["stage"] == "tool" else
                    f"llm step {s['step']} {s['status']} tokens {s['input_tokens']}/{s['output_tokens']} "
                    f"ttft {s['ttft_ms']} calls {[c['name'] for c in s['tool_calls']]}")
            print(f"  {s['created_at']:%H:%M:%S.%f} {what}")
    else:
        for c in doc["confirmations"]:
            print(f"{name}: key {c['key']} -> {c['status']} {(c['ticket'] or {}).get('ticket_id')}")
            for a in c["attempts"]:
                print(f"  {a['at']} {a['result']}")
        records = [(r["ticket_id"], r["user_id"]) for r in doc["nimbusdesk_records"]]
        print(f"  NimbusDesk records for the key: {records}")
    print(f"saved {out}")


if __name__ == "__main__":
    main()
