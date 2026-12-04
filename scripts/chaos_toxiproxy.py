#!/usr/bin/env python3
"""Toxiproxy chaos helper: inject latency or connection cuts against Redis/Postgres/ML."""

from __future__ import annotations

import argparse
import sys

import httpx


def main() -> int:
    parser = argparse.ArgumentParser(description="Configure Toxiproxy fault injection")
    parser.add_argument("--api", default="http://localhost:8474", help="Toxiproxy admin URL")
    parser.add_argument("--name", default="ml_proxy", help="Proxy name")
    parser.add_argument("--listen", default="0.0.0.0:18001", help="Listen addr inside container")
    parser.add_argument("--upstream", default="ml:8001", help="Upstream host:port")
    parser.add_argument("--latency-ms", type=int, default=1500, help="Injected latency (ms)")
    parser.add_argument("--reset", action="store_true", help="Delete the proxy and exit")
    args = parser.parse_args()

    with httpx.Client(base_url=args.api.rstrip("/"), timeout=10.0) as client:
        if args.reset:
            client.delete(f"/proxies/{args.name}")
            print(f"Deleted proxy {args.name}")
            return 0

        client.delete(f"/proxies/{args.name}")
        resp = client.post(
            "/proxies",
            json={"name": args.name, "listen": args.listen, "upstream": args.upstream},
        )
        resp.raise_for_status()
        toxic = client.post(
            f"/proxies/{args.name}/toxics",
            json={
                "name": "latency_downstream",
                "type": "latency",
                "stream": "downstream",
                "attributes": {"latency": args.latency_ms, "jitter": 250},
            },
        )
        toxic.raise_for_status()
        print(f"Injected {args.latency_ms}ms latency on {args.name} -> {args.upstream}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
