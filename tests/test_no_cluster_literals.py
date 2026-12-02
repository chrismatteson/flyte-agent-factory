"""The engine names no cluster: every pool, device and quota it mentions is the profile's `[compute]`."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

#: Facts about one deployment's cluster. They belong in that owner's private profile, never in the engine.
CLUSTER_LITERALS = (
    "awst3axlargespot",
    "awsc54xlargespot",
    "awstrn248xlargespot",
    "oc-production",
    "nvidia-tesla-t4",
    "nvidia-t4",
    "PREEMPTIBLE_NVIDIA_L4_GPUS",
    "L40S",
    "g2-standard-4",
)


def _is_text(path: Path) -> bool:
    try:
        path.read_text()
    except UnicodeDecodeError:
        return False
    return True


def test_no_source_file_or_the_operating_guide_names_a_cluster():
    # Every text file under src/, not only the .py: the assets are what sessions read. Case-folded, because
    # a device or a pool is as much a fact about the cluster in lower case.
    files = [
        *(p for p in sorted((ROOT / "src").rglob("*")) if p.is_file() and _is_text(p)),
        ROOT / "docs" / "operating.md",
    ]
    found = [
        f"{path.relative_to(ROOT)}: {literal}"
        for path in files
        for literal in CLUSTER_LITERALS
        if literal.lower() in path.read_text().lower()
    ]
    assert not found


def test_the_guard_reads_the_non_python_assets():
    assets = [p for p in (ROOT / "src").rglob("*") if p.is_file() and p.suffix != ".py" and _is_text(p)]
    assert assets, "src/ has no text assets: the scan above would not be looking at them"
