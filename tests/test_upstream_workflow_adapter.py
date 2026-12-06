"""B-2b / TICKET-004b drift tests for the adopted upstream workflows.

This module enforces the SoT split documented in docs/04
"Current bundle-composition SoT (as of B-2b)":

- Upstream `workflows/<slug>.yaml` is the canonical intent.
- `data/skill-mapping.yaml` is the Hermes distribution contract.
- These tests are the mechanical guard — no auto-rewrite.

Drift-check scope (v0.1.x):

- `upstream required_skills ⊆ mapping.skills` (mapping may be a superset)
- `upstream optional_skills ⊆ mapping.skills`
- `mapping.canonical_source == "claude-trading-skills-workflow"` for the
  adopted slugs (machine-readable SoT marker)
- Every upstream `workflows/*.yaml` file has an entry in
  `UPSTREAM_WORKFLOW_DECISIONS` (adopted / reference-only / deferred) with a
  reason. A new upstream file forces an explicit decision.

Not drift-checked in v0.1.x (Hermes mapping may refine upstream):

- `display_name` / `title`
- `cadence` (e.g. upstream `daily` → mapping `daily_when_risk_allows`)

Not projected at all in v0.1.x (B-2c candidates):

- `artifacts → required_outputs` (abstraction-level mismatch)
- `steps` / `decision_gate` / `manual_review` / `when_to_run`

The upstream-gated tests read `CLAUDE_TRADING_SKILLS_REPO`. The fixture
tests at the bottom run without it and prove that the detectors fire on a
new upstream workflow and on a dropped skill (HERMES-01).
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest
import yaml

from scripts.sync_claude_trading_skills import (
    UPSTREAM_IGNORED_WORKFLOW_SLUGS,
    UPSTREAM_OVERLAP_SLUGS,
    UPSTREAM_WORKFLOW_DECISIONS,
    UPSTREAM_WORKFLOW_STATUSES,
    load_upstream_workflow,
    stale_workflow_decisions,
    unclassified_upstream_workflows,
    upstream_skill_gaps,
    workflow_mapping,
)

REPO = Path(__file__).resolve().parents[1]
DOCS_04 = REPO / "docs" / "04-skill-integration-strategy.md"


@pytest.fixture(scope="module")
def upstream_source() -> Path:
    """Resolve the upstream claude-trading-skills repo path.

    B-2b drift tests need the actual upstream yaml on disk. Without
    `CLAUDE_TRADING_SKILLS_REPO`, skip the whole module. CI sets
    `HERMES_REQUIRE_UPSTREAM=1`, which turns these skips into a failed
    run (see tests/conftest.py).
    """
    src = os.environ.get("CLAUDE_TRADING_SKILLS_REPO")
    if not src:
        pytest.skip(
            "CLAUDE_TRADING_SKILLS_REPO not set; B-2b drift tests need the upstream repo"
        )
    return Path(src).expanduser().resolve()


@pytest.mark.upstream
@pytest.mark.parametrize("slug", sorted(UPSTREAM_OVERLAP_SLUGS))
def test_upstream_workflow_file_exists(slug: str, upstream_source: Path):
    """Every adopted slug must point at a real upstream
    `workflows/<slug>.yaml`. A missing file means we declared an overlap
    that no longer exists upstream — explicit failure forces a decision
    (rename, drop, or reclassify with a docs note)."""
    assert load_upstream_workflow(upstream_source, slug) is not None, (
        f"upstream workflows/{slug}.yaml missing"
    )


@pytest.mark.upstream
@pytest.mark.parametrize("slug", sorted(UPSTREAM_OVERLAP_SLUGS))
def test_upstream_required_skills_subset_of_mapping_skills(
    slug: str, upstream_source: Path
):
    """Hermes mapping may be a superset of upstream — Hermes-side
    composition routinely adds skills (e.g. `exposure-coach` in
    `swing-opportunity-daily`). It must NOT drop a skill that upstream
    declares required."""
    missing = upstream_skill_gaps(upstream_source, REPO, slug)["required"]
    assert not missing, (
        f"{slug}: mapping.skills missing upstream required_skills: {missing}"
    )


@pytest.mark.upstream
@pytest.mark.parametrize("slug", sorted(UPSTREAM_OVERLAP_SLUGS))
def test_upstream_optional_skills_present_in_mapping(
    slug: str, upstream_source: Path
):
    """Upstream optional skills must remain visible in mapping. If a
    skill is dropped here, the operator may not realise that an
    optional upstream capability was lost; explicit failure forces a
    docs note."""
    missing = upstream_skill_gaps(upstream_source, REPO, slug)["optional"]
    assert not missing, (
        f"{slug}: mapping.skills missing upstream optional_skills: {missing}"
    )


@pytest.mark.parametrize("slug", sorted(UPSTREAM_OVERLAP_SLUGS))
def test_upstream_canonical_source_marker_in_mapping(slug: str):
    """Adopted entries must mark upstream as canonical via
    `canonical_source: claude-trading-skills-workflow`. This is the
    machine-readable signal that the entry is reviewed against upstream
    workflow yaml."""
    cs = workflow_mapping(REPO)[slug].get("canonical_source")
    assert cs == "claude-trading-skills-workflow", (
        f"{slug}: canonical_source should be 'claude-trading-skills-workflow' "
        f"(canonical intent marker); got {cs!r}"
    )


@pytest.mark.upstream
def test_upstream_workflow_inventory_is_classified(upstream_source: Path):
    """Every upstream `workflows/*.yaml` slug must have a recorded
    decision. A new upstream file forces an explicit classification —
    adopt it as a Hermes bundle, or record it as reference-only or
    deferred with a reason (and document it in docs/04)."""
    unclassified = unclassified_upstream_workflows(upstream_source)
    assert not unclassified, (
        f"upstream workflow file(s) unclassified: {unclassified}. Add an entry "
        "to UPSTREAM_WORKFLOW_DECISIONS in scripts/sync_claude_trading_skills.py "
        "and document the reason in docs/04 'Upstream workflow inventory "
        "classification'."
    )


# --- decision table shape (no upstream needed) -----------------------------


def test_decision_sets_are_disjoint():
    assert not (UPSTREAM_OVERLAP_SLUGS & UPSTREAM_IGNORED_WORKFLOW_SLUGS)


@pytest.mark.parametrize("slug", sorted(UPSTREAM_WORKFLOW_DECISIONS))
def test_each_decision_has_known_status_and_reason(slug: str):
    status, reason = UPSTREAM_WORKFLOW_DECISIONS[slug]
    assert status in UPSTREAM_WORKFLOW_STATUSES, f"{slug}: unknown status {status!r}"
    assert reason.strip(), f"{slug}: decision needs a reason"


@pytest.mark.parametrize("slug", sorted(UPSTREAM_OVERLAP_SLUGS))
def test_adopted_slug_has_mapping_and_bundle(slug: str):
    assert slug in workflow_mapping(REPO), f"{slug}: adopted but missing from skill-mapping"
    assert (REPO / "skill-bundles" / f"{slug}.yaml").exists(), (
        f"{slug}: adopted but skill-bundles/{slug}.yaml missing"
    )


@pytest.mark.parametrize("slug", sorted(UPSTREAM_IGNORED_WORKFLOW_SLUGS))
def test_non_adopted_slug_documented_in_docs04(slug: str):
    """Each reference-only / deferred slug must appear in the docs/04
    classification table together with its status."""
    status, _ = UPSTREAM_WORKFLOW_DECISIONS[slug]
    rows = [
        line for line in DOCS_04.read_text(encoding="utf-8").splitlines()
        if line.startswith(f"| `{slug}` |")
    ]
    assert rows, f"docs/04 classification table has no row for `{slug}`"
    assert any(f"| {status} |" in row for row in rows), (
        f"docs/04 row for `{slug}` should state status {status!r}: {rows}"
    )


# --- detector fixtures (no upstream needed) --------------------------------


def _write_upstream_fixture(root: Path, workflows: dict[str, dict]) -> Path:
    wf_dir = root / "workflows"
    wf_dir.mkdir(parents=True)
    for slug, body in workflows.items():
        (wf_dir / f"{slug}.yaml").write_text(yaml.safe_dump(body), encoding="utf-8")
    return root


def test_fixture_new_upstream_workflow_is_reported(tmp_path: Path):
    """A workflow file that has no decision entry is reported by slug."""
    known = {slug: {"id": slug} for slug in UPSTREAM_WORKFLOW_DECISIONS}
    known["brand-new-upstream-workflow"] = {"id": "brand-new-upstream-workflow"}
    source = _write_upstream_fixture(tmp_path / "cts", known)
    assert unclassified_upstream_workflows(source) == ["brand-new-upstream-workflow"]


def test_fixture_fully_classified_inventory_reports_nothing(tmp_path: Path):
    source = _write_upstream_fixture(
        tmp_path / "cts", {slug: {"id": slug} for slug in UPSTREAM_WORKFLOW_DECISIONS}
    )
    assert unclassified_upstream_workflows(source) == []


def _profile_copy(tmp_path: Path) -> Path:
    profile = tmp_path / "profile"
    (profile / "data").mkdir(parents=True)
    shutil.copy(REPO / "data" / "skill-mapping.yaml", profile / "data" / "skill-mapping.yaml")
    return profile


def test_fixture_dropped_required_and_optional_skill_is_reported(tmp_path: Path):
    """Upstream adds a required and an optional skill that the mapping
    does not carry; both are reported, and Hermes-only extras are not."""
    profile = _profile_copy(tmp_path)
    mapping_skills = workflow_mapping(profile)["monthly-performance-review"]["skills"]
    source = _write_upstream_fixture(
        tmp_path / "cts",
        {
            "monthly-performance-review": {
                "id": "monthly-performance-review",
                "required_skills": [mapping_skills[0], "new-required-skill"],
                "optional_skills": ["new-optional-skill"],
            }
        },
    )
    gaps = upstream_skill_gaps(source, profile, "monthly-performance-review")
    assert gaps == {"required": ["new-required-skill"], "optional": ["new-optional-skill"]}


def test_fixture_mapping_superset_is_allowed(tmp_path: Path):
    profile = _profile_copy(tmp_path)
    mapping_skills = workflow_mapping(profile)["swing-opportunity-daily"]["skills"]
    source = _write_upstream_fixture(
        tmp_path / "cts",
        {
            "swing-opportunity-daily": {
                "id": "swing-opportunity-daily",
                "required_skills": mapping_skills[:2],
                "optional_skills": [],
            }
        },
    )
    assert upstream_skill_gaps(source, profile, "swing-opportunity-daily") == {
        "required": [],
        "optional": [],
    }


@pytest.mark.upstream
def test_no_stale_workflow_decisions(upstream_source: Path):
    """A decision for a workflow that upstream removed must be dropped or
    reconsidered, not kept as a silent leftover."""
    stale = stale_workflow_decisions(upstream_source)
    assert not stale, f"decisions for upstream workflows that no longer exist: {stale}"


def test_docs04_rows_all_have_decisions():
    """Every slug row in the docs/04 classification table has a decision,
    and every decision has a row."""
    text = DOCS_04.read_text(encoding="utf-8")
    section = text.split("#### Upstream workflow inventory classification", 1)[1]
    section = section.split("\n#### ", 1)[0]
    documented = {
        line.split("`")[1] for line in section.splitlines() if line.startswith("| `")
    }
    assert documented == set(UPSTREAM_WORKFLOW_DECISIONS)


def test_fixture_yml_extension_and_stale_decision_are_reported(tmp_path: Path):
    known = {slug: {"id": slug} for slug in UPSTREAM_WORKFLOW_DECISIONS}
    removed = sorted(known)[0]
    del known[removed]
    source = _write_upstream_fixture(tmp_path / "cts", known)
    (source / "workflows" / "yml-workflow.yml").write_text("id: yml-workflow\n", encoding="utf-8")
    assert unclassified_upstream_workflows(source) == ["yml-workflow"]
    assert stale_workflow_decisions(source) == [removed]
