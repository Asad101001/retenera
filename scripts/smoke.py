import os
import sys
import time
from pathlib import Path

import httpx

BASE = os.environ.get("BASE_URL", "http://localhost:8080")
FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures"


def upload(client: httpx.Client, data: bytes, name: str) -> httpx.Response:
    return client.post("/documents", files={"file": (name, data, "application/pdf")})


def wait_for(
    client: httpx.Client, doc_id: str, status: str, timeout: float = 60
) -> dict[str, object]:
    deadline = time.monotonic() + timeout
    body: dict[str, object] = {}
    while time.monotonic() < deadline:
        body = client.get(f"/documents/{doc_id}").json()
        if body["status"] == status:
            return body
        time.sleep(0.5)
    raise SystemExit(f"timeout waiting for {status}, last seen: {body}")


def main() -> None:
    suffix = f"\n% smoke-{time.time_ns()}\n".encode()
    lecture = (FIXTURES / "lecture_sample.pdf").read_bytes() + suffix
    no_text = (FIXTURES / "no_text.pdf").read_bytes() + suffix
    with httpx.Client(base_url=BASE, timeout=10) as client:
        health = client.get("/health")
        if health.status_code != 200:
            raise SystemExit(f"api not healthy: {health.status_code}")

        first = upload(client, lecture, "lecture.pdf")
        if first.status_code != 202:
            raise SystemExit(f"expected 202, got {first.status_code}: {first.text}")
        doc_id = first.json()["id"]
        done = wait_for(client, doc_id, "EMBEDDED", timeout=120)
        if done["page_count"] != 3:
            raise SystemExit(f"expected 3 pages, got {done['page_count']}")

        again = upload(client, lecture, "lecture-again.pdf")
        duplicate_ok = again.status_code == 200 and again.json()["id"] == doc_id
        if not duplicate_ok or not again.json()["duplicate"]:
            raise SystemExit(f"duplicate upload not detected: {again.status_code} {again.text}")

        scan = upload(client, no_text, "scan.pdf")
        wait_for(client, scan.json()["id"], "FAILED")

        if client.get("/documents/not-a-uuid").status_code != 422:
            raise SystemExit("expected 422 for malformed id")

    print("smoke ok")
    sys.exit(0)


if __name__ == "__main__":
    main()
