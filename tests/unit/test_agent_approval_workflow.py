import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_agent_approval_workflow_authenticates_both_api_calls_and_callback() -> None:
    workflow = json.loads((ROOT / "n8n/workflows/w4_agent_approvals.json").read_text())
    nodes = {node["id"]: node for node in workflow["nodes"]}

    for node_id in ("w4-fetch-approvals", "w4-post-decision"):
        node = nodes[node_id]
        assert node["parameters"]["sendHeaders"] is True
        headers = node["parameters"]["headerParameters"]["parameters"]
        assert any(
            header["name"] == "x-retenera-internal-token"
            and header["value"] == "={{ $env.INTERNAL_API_TOKEN }}"
            for header in headers
        )

    verify = nodes["w4-verify-token"]["parameters"]["jsCode"]
    assert "INTERNAL_API_TOKEN" in verify
    assert "crypto.timingSafeEqual" in verify
    assert "Missing internal approval callback token" in verify
