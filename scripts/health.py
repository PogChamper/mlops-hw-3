import json
import sys

from scripts.common import client


def main() -> int:
    with client() as app:
        try:
            body = app.get("/health/ready").json()
        except Exception as exc:
            print(f"app: DOWN ({type(exc).__name__})")
            return 1
    for name, check in body["checks"].items():
        mark = "ok " if check["ok"] else "ERR"
        print(f"{mark} {name:9s} {json.dumps({k: v for k, v in check.items() if k != 'ok'}, ensure_ascii=False)}")
    print(f"config {body['config']}  prompt {body['prompt']}  index {body['index']}  tools {body['tools']}")
    print(f"app ready: {body['ready']}; LLM available: {body['llm_available']}")
    return 0 if body["ready"] else 1


if __name__ == "__main__":
    sys.exit(main())
