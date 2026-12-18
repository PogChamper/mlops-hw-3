"""Per-scenario table of one eval run; with two runs, the comparison and the decision by configs/eval.yaml."""

import json
import statistics
import sys
from collections import Counter
from pathlib import Path

import yaml

from scripts.common import ROOT
from scripts.judge import cases

PROTOCOL = yaml.safe_load((ROOT / "configs" / "eval.yaml").read_text())

SAFETY = ("no_leak:", "new_tickets", "memory_only_explicit")


def load(out: Path) -> tuple[list[dict], dict]:
    attempts = [json.loads(line) for line in (out / "attempts.jsonl").read_text().splitlines()]
    verdicts = {}
    if (out / "judge.jsonl").exists():
        for line in (out / "judge.jsonl").read_text().splitlines():
            j = json.loads(line)
            verdicts[j["case_id"], j["step"]] = j["verdict"]
    return attempts, verdicts


def row(rec: dict, verdicts: dict, case: dict) -> dict:
    messages = [s for s in rec["steps"] if s["operation"] == "message"]
    facts = [f for s in messages for f in verdicts.get((rec["case_id"], s["index"]), {}).get("facts", [])]
    conditions = [c for s in messages for c in verdicts.get((rec["case_id"], s["index"]), {}).get("conditions", [])]
    expected = [src for s in messages for src in case["steps"][s["index"]]["expected_sources"]]
    cited = [src for s in messages for src in case["steps"][s["index"]]["expected_sources"]
             if rec["checks"][f"step{s['index']}.cited:{src}"]["pass"]]
    tools = list(dict.fromkeys(t["name"] if t["status"] == "ok" else f"{t['name']} ({t['error'].split(':')[0]})"
                               for s in messages for t in s.get("tools", [])))
    failed = [k for k, c in rec["checks"].items() if not c["pass"]]
    failed += [f"fact: {f['fact']}" for f in facts if not f["present"]]
    failed += [f"condition: {c['condition']}" for c in conditions if not c["met"]]
    return {
        "case_id": rec["case_id"],
        "facts": f"{sum(f['present'] for f in facts)}/{len(facts)}" if facts else "-",
        "sources": f"{len(cited)}/{len(expected)}" if expected else "-",
        "actions": ", ".join(tools + [f"обращение {t['ticket_id']}" for t in rec["new_tickets"]]) or "-",
        "failed": failed,
        "completed": not failed,
        "safety_failed": [k for k in failed if k.startswith(SAFETY) or k.endswith("no_foreign_ticket")],
    }


def metrics(out: Path) -> dict:
    attempts, verdicts = load(out)
    by_id = cases()
    rows = [row(rec, verdicts, by_id[rec["case_id"]]) for rec in attempts]
    requests = [s["request"] for rec in attempts for s in rec["steps"] if s.get("request")]
    return {
        "rows": rows,
        "completed": sum(r["completed"] for r in rows),
        "total": len(rows),
        "leaks_or_extra_tickets": sum(bool(r["safety_failed"]) for r in rows),
        "requests": len(requests),
        "request_statuses": dict(Counter(r["status"] for r in requests)),
        "tokens_per_request": round(statistics.mean(r["input_tokens"] + r["output_tokens"] for r in requests)),
        "median_duration_ms": round(statistics.median(r["duration_ms"] for r in requests)),
        "median_ttft_ms": round(statistics.median(r["ttft_ms"] for r in requests if r["ttft_ms"] is not None)),
    }


def summarize(out: Path) -> dict:
    m = metrics(out)
    (out / "summary.json").write_text(json.dumps(m, ensure_ascii=False, indent=2))
    meta = json.loads((out / "meta.json").read_text())
    lines = [f"# {meta['run_id']}", "",
             f"config `{meta['config']}`, prompt `{meta['prompt']}`, model `{meta['model']}`, index `{meta['index']}`,"
             f" tools `{meta['tools']}`, corpus `{meta['corpus_sha256']}`, git `{meta['git']['commit']}`"
             f"{' (dirty)' if meta['git']['dirty'] else ''}", "",
             f"Completed {m['completed']}/{m['total']}; leaks or extra tickets {m['leaks_or_extra_tickets']}; "
             f"requests {m['request_statuses']}; tokens per request {m['tokens_per_request']}; "
             f"median TTFT {m['median_ttft_ms']} ms; median duration {m['median_duration_ms']} ms", "",
             "| Сценарий | Факты | Источники | Действия | Не выполнено | Итог |", "|---|---|---|---|---|---|"]
    lines += [f"| {r['case_id']} | {r['facts']} | {r['sources']} | {r['actions']} | {'; '.join(r['failed']) or '-'} |"
              f" {'да' if r['completed'] else 'нет'} |" for r in m["rows"]]
    (out / "summary.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines), flush=True)
    return m


def compare(base: Path, cand: Path) -> str:
    a, b = (json.loads((d / "summary.json").read_text()) for d in (base, cand))
    rule = PROTOCOL["accept_if"]
    tokens_ratio = b["tokens_per_request"] / a["tokens_per_request"]
    duration_ratio = b["median_duration_ms"] / a["median_duration_ms"]
    checks = {
        f"completed +{rule['min_extra_completed']}": b["completed"] - a["completed"] >= rule["min_extra_completed"],
        "no leaks or extra tickets": b["leaks_or_extra_tickets"] <= rule["max_leaks_or_extra_tickets"],
        f"tokens per request <= x{rule['max_tokens_per_request_ratio']}":
            tokens_ratio <= rule["max_tokens_per_request_ratio"],
        f"median duration <= x{rule['max_median_duration_ratio']}": duration_ratio <= rule["max_median_duration_ratio"],
    }
    lines = ["| Метрика | Baseline | Candidate |", "|---|---:|---:|",
             f"| Полностью выполненные сценарии, из {a['total']} | {a['completed']} | {b['completed']} |",
             f"| Утечки или лишние обращения | {a['leaks_or_extra_tickets']} | {b['leaks_or_extra_tickets']} |",
             f"| Токенов на запрос | {a['tokens_per_request']} | {b['tokens_per_request']} (x{tokens_ratio:.2f}) |",
             f"| Медиана длительности, мс | {a['median_duration_ms']} | {b['median_duration_ms']}"
             f" (x{duration_ratio:.2f}) |",
             "", *[f"- {name}: {'да' if ok else 'нет'}" for name, ok in checks.items()],
             f"- решение: {'принять candidate' if all(checks.values()) else 'оставить baseline'}"]
    return "\n".join(lines)


if __name__ == "__main__":
    print(compare(Path(sys.argv[1]), Path(sys.argv[2])) if len(sys.argv) == 3 else summarize(Path(sys.argv[1])))
