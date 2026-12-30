"""The reasons the docs quote are the ones the code emits: constants, emitted on a real condition."""

from __future__ import annotations

import re
from pathlib import Path

from flyte_agent_factory import _seal_role
from flyte_agent_factory import _seal_selfcheck as sc
from tests.test_seal_selfcheck import make_plan, sealed_probes

DOCS = Path(__file__).resolve().parent.parent / "docs"
CLUSTER_DOC = DOCS / "k8s-native-seal-cluster.md"
UNION_REASON = f"{sc.PLATFORM_INJECTS}_UNION_EAGER_API_KEY"


def _docs_mentioning(text: str) -> list[Path]:
    return [p for p in sorted(DOCS.glob("*.md")) if text in p.read_text()]


def test_every_doc_quoting_the_union_reason_quotes_the_one_the_code_emits() -> None:
    quoting = _docs_mentioning("not-enforced: platform")
    assert {p.name for p in quoting} >= {"sealed-runs.md", "k8s-native-seal-cluster.md", "seal-pod-design.md"}
    for doc in quoting:
        text = " ".join(doc.read_text().split())  # quotes may wrap across lines
        assert f"`not-enforced: {UNION_REASON}`" in text, doc.name


def test_every_doc_quoting_the_codex_refusal_quotes_the_one_the_code_raises() -> None:
    quoting = _docs_mentioning("seal: codex cannot run sealed")
    assert {p.name for p in quoting} >= {"engines.md", "sealed-runs.md", "seal-pod-design.md"}
    for doc in quoting:
        text = " ".join(doc.read_text().split())
        assert _seal_role.CODEX_REFUSAL in text, doc.name
        assert len(re.findall(r"seal: codex cannot run sealed", text)) == text.count(
            _seal_role.CODEX_REFUSAL
        ), f"{doc.name} quotes a variant of the refusal"


def test_the_example_reason_for_a_reachable_blocked_target_is_what_the_self_check_returns() -> None:
    probes = sealed_probes(connect=lambda host, port, timeout: True)
    reason = sc.run(make_plan(), probes).reason
    assert reason == "blocked 1.1.1.1:443: reachable from a pod that must have no route"
    cluster = " ".join(CLUSTER_DOC.read_text().split())
    assert f"`{reason}`" in cluster
    assert "reachable from factory-egress=none pod" not in " ".join(p.read_text() for p in DOCS.glob("*.md"))


def test_the_audit_log_section_shows_the_policy_check_in_a_shell_block() -> None:
    text = CLUSTER_DOC.read_text()
    section = text.split("### Audit logs", 1)[1].split("\n## ", 1)[0]
    blocks = re.findall(r"```sh\n(.*?)```", section, re.S)
    assert any("auditConfigs" in block for block in blocks)
