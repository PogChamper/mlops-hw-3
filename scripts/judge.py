"""Semantic marks over saved attempts: is each required fact in the answer, is each free-text condition met."""

import json
import re
import sys
from pathlib import Path

import httpx
import yaml

from scripts.common import ENV, ROOT

CFG = yaml.safe_load((ROOT / "configs" / "judge.yaml").read_text())
PROMPT = (ROOT / "configs" / CFG["prompt"]).read_text()


def cases() -> dict[str, dict]:
    return {c["case_id"]: c for name in ("cases_dev.jsonl", "cases_eval.jsonl")
            for c in map(json.loads, (ROOT / "data" / name).read_text().splitlines())}


def evidence(step: dict) -> dict:
    system = (step.get("contexts") or [[{}]])[0][0].get("content", "")
    memory = system[system.index("Память пользователя"):] if "Память пользователя" in system else "пусто"
    return {"tool_results": [{"tool": t["name"], "status": t["status"], "error": t["error"], "result": t["result"]}
                             for t in step.get("tools", [])],
            "user_memory": memory}


def ask(http: httpx.Client, payload: dict) -> tuple[dict, dict]:
    body = {"model": CFG["model"], "temperature": CFG["temperature"], "max_tokens": CFG["max_output_tokens"],
            "messages": [{"role": "system", "content": PROMPT},
                         {"role": "user", "content": json.dumps(payload, ensure_ascii=False, indent=1)}]}
    for _ in range(3):
        data = http.post("/chat/completions", json=body).raise_for_status().json()
        text = data["choices"][0]["message"]["content"] or ""
        found = re.search(r"\{.*\}", text, re.S)
        if found:
            try:
                return json.loads(found.group(0)), data.get("usage", {})
            except json.JSONDecodeError:
                pass
    raise RuntimeError(f"judge returned no JSON: {text[:200]}")


def judge_run(out: Path) -> None:
    by_id = cases()
    http = httpx.Client(base_url=ENV["LLM_BASE_URL"], timeout=120, trust_env=False,
                        headers={"Authorization": f"Bearer {ENV['LLM_API_KEY']}"})
    attempts = [json.loads(line) for line in (out / "attempts.jsonl").read_text().splitlines()]
    with (out / "judge.jsonl").open("w") as f:
        for n, rec in enumerate(attempts, 1):
            case = by_id[rec["case_id"]]
            messages = [s for s in rec["steps"] if s["operation"] == "message"]
            for s in messages:
                facts = case["steps"][s["index"]]["required_facts"]
                conditions = rec["judged_conditions"] if s is messages[-1] else []
                if not facts and not conditions:
                    continue
                verdict, usage = ask(http, {"question": s["text"], "answer": s["answer"], "required_facts": facts,
                                            "conditions": conditions, "evidence": evidence(s)})
                f.write(json.dumps({"case_id": rec["case_id"], "step": s["index"], "verdict": verdict, "usage": usage,
                                    "judge": CFG["model"]}, ensure_ascii=False) + "\n")
                f.flush()
            print(f"judge [{n}/{len(attempts)}] {rec['case_id']}", flush=True)


if __name__ == "__main__":
    judge_run(Path(sys.argv[1]))
