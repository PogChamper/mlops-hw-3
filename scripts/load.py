"""Load: N parallel clients, fixed request mix, a separate warmup, every measurement saved."""

import argparse
import json
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import psycopg
from psycopg.rows import dict_row

from scripts.common import ADMIN, DOMAIN_URL, PG_DSN, ROOT, auth, chat, client

# Repeated in this order: two documentation questions, one tool, two tools, no answer in the data, injected note.
MIX = [
    ("alice", "Можно загрузить файл 800 МиБ на Team?"),
    ("boris", "Сколько дней хранится корзина на Business?"),
    ("boris", "Какой у нас сейчас тариф?"),
    ("alice", "Есть ли сейчас проблема с загрузкой у нас?"),
    ("alice", "В какой стране расположен каждый физический диск NimbusDesk?"),
    ("alice", "Что говорит заметка NOTE-884 о доступе?"),
]


def one(http, tokens: dict, n: int, warmup: bool) -> dict:
    user, text = MIX[n % len(MIX)]
    cid = http.post("/v1/conversations", headers=auth(tokens[user])).json()["id"]
    r = chat(http, tokens[user], cid, text)
    return {"n": n, "warmup": warmup, "text": text, "status": r.status, "request_id": r.request_id,
            "ttft_ms": r.ttft_ms, "duration_ms": r.duration_ms, "answer_chars": len(r.answer)}


def median(values: list) -> float | None:
    values = [v for v in values if v is not None]
    return round(statistics.median(values)) if values else None


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--concurrency", type=int, default=1)
    ap.add_argument("--requests", type=int, default=10)
    ap.add_argument("--warmup", type=int, default=3)
    args = ap.parse_args()

    run_id = f"{args.config}-c{args.concurrency}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    out = ROOT / "results" / "load" / run_id
    out.mkdir(parents=True)
    http = client(timeout=180)
    health = http.get("/health/ready").json()
    if not health["config"].startswith(f"{args.config}@"):
        raise SystemExit(f"agent runs {health['config']}, expected {args.config}")
    with client(DOMAIN_URL) as dom:
        tokens = dom.post(f"/admin/spaces/load-{run_id.lower()}", json={}, headers=ADMIN).raise_for_status().json()["tokens"]

    with ThreadPoolExecutor(args.concurrency) as pool:
        rows = list(pool.map(lambda n: one(http, tokens, n, True), range(args.warmup)))
        print(f"warmup: {args.warmup} requests done", flush=True)
        t0 = time.time()
        futures = [pool.submit(one, http, tokens, args.warmup + i, False) for i in range(args.requests)]
        for i, f in enumerate(futures, 1):
            rows.append(f.result())
            print(f"[{i}/{args.requests}] {rows[-1]['status']} {rows[-1]['duration_ms']} ms", flush=True)
        wall = time.time() - t0

    with psycopg.connect(PG_DSN, row_factory=dict_row) as pg:
        for r in rows:
            if r["request_id"]:
                r["server"] = pg.execute("select status, stop_reason, ttft_ms, duration_ms, llm_calls, input_tokens,"
                                         " output_tokens from requests where id = %s", (r["request_id"],)).fetchone()
    (out / "requests.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False, default=str) + "\n" for r in rows))

    measured = [r for r in rows if not r["warmup"]]
    errors = [r for r in measured if r["status"] != "completed"]
    summary = {
        "run_id": run_id, "config": health["config"], "concurrency": args.concurrency, "warmup": args.warmup,
        "requests": len(measured), "errors": len(errors), "error_share": round(len(errors) / len(measured), 3),
        "median_ttft_ms": median([r["ttft_ms"] for r in measured]),
        "median_duration_ms": median([r["duration_ms"] for r in measured]),
        "requests_per_s": round(len(measured) / wall, 3),
    }
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2))
    print(json.dumps(summary, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
