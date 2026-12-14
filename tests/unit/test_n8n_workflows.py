import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_doc_ready_webhook_fails_closed_and_checks_timestamp() -> None:
    workflow = json.loads((ROOT / "n8n/workflows/w1_doc_ready.json").read_text())
    node = next(n for n in workflow["nodes"] if n["name"] == "Verify HMAC & Format")
    code = node["parameters"]["jsCode"]

    assert "if (!secret)" in code
    assert "N8N_HMAC_SECRET is required" in code
    assert "Date.now() / 1000 - Number(ts)" in code
    assert "crypto.timingSafeEqual(expected, provided)" in code
    assert "Invalid HMAC signature" in code


def test_n8n_workflow_exports_are_inactive_until_explicitly_activated() -> None:
    workflow_dir = ROOT / "n8n/workflows"
    exports = sorted(workflow_dir.glob("*.json"))
    assert len(exports) == 7
    for path in exports:
        workflow = json.loads(path.read_text())
        assert workflow["active"] is False, path.name
