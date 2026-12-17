"""CLI client. Session names map to conversation ids in .sessions.json.

python -m scripts.client [--user alice] chat SESSION TEXT
python -m scripts.client [--user alice] remember|update KEY VALUE
python -m scripts.client [--user alice] forget KEY
python -m scripts.client [--user alice] memory
python -m scripts.client [--user alice] history SESSION
python -m scripts.client [--user alice] confirm SESSION PROPOSAL_ID|latest --key KEY
"""

import argparse
import json
import sys

from scripts.common import ROOT, auth, client, main_tokens

SESSIONS = ROOT / ".sessions.json"


def conversation(http, user: str, session: str) -> str:
    known = json.loads(SESSIONS.read_text()) if SESSIONS.exists() else {}
    cid = known.setdefault(user, {}).get(session)
    if cid is None:
        cid = http.post("/v1/conversations", headers=auth(main_tokens()[user])).raise_for_status().json()["id"]
        known[user][session] = cid
        SESSIONS.write_text(json.dumps(known, indent=1))
    return cid


def chat(http, user: str, session: str, text: str) -> None:
    cid = conversation(http, user, session)
    with http.stream("POST", f"/v1/conversations/{cid}/messages", json={"text": text},
                     headers=auth(main_tokens()[user])) as resp:
        if resp.status_code != 200:
            print(f"[HTTP {resp.status_code}] {resp.read().decode()}")
            return
        event = ""
        for line in resp.iter_lines():
            if line.startswith("event:"):
                event = line[6:].strip()
                continue
            if not line.startswith("data:"):
                continue
            data = json.loads(line[5:])
            if event == "text":
                print(data["text"], end="", flush=True)
            elif event == "tool" and data["status"] != "started":
                print(f"[{data['name']}: {data['status']}{' ' + data['error'] if data['error'] else ''}]")
            elif event == "proposal":
                print(f"[proposal {data['proposal_id']}: {json.dumps(data['content'], ensure_ascii=False)}]")
            elif event == "finish":
                sources = [f"{s['document_id']}@v{s['version']}" + ("" if s["retrieved"] else " (not found by search)")
                           for s in data["sources"]]
                print(f"\n[{data['status']}{' ' + data['message'] if data.get('message') else ''}; "
                      f"request {data['request_id']}; sources {sources}; ttft {data['ttft_ms']} ms]")


def confirm(http, user: str, session: str, proposal: str, key: str) -> None:
    cid = conversation(http, user, session)
    h = auth(main_tokens()[user])
    props = http.get(f"/v1/conversations/{cid}/proposals", headers=h).json()
    match = props[-1:] if proposal == "latest" else [p for p in props if p["id"] == proposal]
    if not match:
        print("proposal not found")
        return
    p = match[0]
    resp = http.post(f"/v1/proposals/{p['id']}/confirm", headers=h,
                     json={"content_sha256": p["content_sha256"], "idempotency_key": key})
    print(f"[HTTP {resp.status_code}] {json.dumps(resp.json(), ensure_ascii=False)}")


def main() -> None:
    ap = argparse.ArgumentParser(usage=__doc__)
    ap.add_argument("--user", default="alice")
    ap.add_argument("command")
    ap.add_argument("args", nargs="*")
    ap.add_argument("--key")
    a = ap.parse_args()
    h = auth(main_tokens()[a.user])
    with client(timeout=180) as http:
        match a.command, a.args:
            case "chat", [session, text]:
                chat(http, a.user, session, text)
            case "remember", [key, value]:
                print(json.dumps(http.post("/v1/memory", json={"key": key, "value": value}, headers=h).json(), ensure_ascii=False))
            case "update", [key, value]:
                print(json.dumps(http.put(f"/v1/memory/{key}", json={"value": value}, headers=h).json(), ensure_ascii=False))
            case "forget", [key]:
                print(json.dumps(http.delete(f"/v1/memory/{key}", headers=h).json(), ensure_ascii=False))
            case "memory", []:
                print(json.dumps(http.get("/v1/memory", headers=h).json(), ensure_ascii=False, indent=1))
            case "history", [session]:
                for m in http.get(f"/v1/conversations/{conversation(http, a.user, session)}/messages", headers=h).json():
                    print(f"{m['role']}: {m['content']}")
            case "confirm", [session, proposal] if a.key:
                confirm(http, a.user, session, proposal, a.key)
            case _:
                sys.exit(__doc__)


if __name__ == "__main__":
    main()
