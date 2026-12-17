"""Load the kit: NimbusDesk state of the main space with tokens from .env, then the knowledge index. Safe to repeat."""

import json

from scripts.common import ADMIN, DOMAIN_URL, ROOT, client, main_tokens


def main() -> None:
    with client(DOMAIN_URL) as dom:
        resp = dom.post("/admin/spaces/main", json={"tokens": main_tokens()}, headers=ADMIN)
        resp.raise_for_status()
        print(f"domain: space main seeded, users {sorted(resp.json()['tokens'])}")
    docs = [json.loads(line) for line in (ROOT / "data" / "knowledge.jsonl").read_text().splitlines() if line.strip()]
    with client(timeout=600) as app:
        resp = app.post("/admin/index", json={"documents": docs}, headers=ADMIN)
        resp.raise_for_status()
        print(f"knowledge: {resp.json()}")


if __name__ == "__main__":
    main()
