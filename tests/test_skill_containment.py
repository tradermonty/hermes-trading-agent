"""HERMES-01: mapping → bundle → cron preset skill containment.

`data/skill-mapping.yaml` declares the skills each workflow needs. The
bundle with the same slug, and the cron preset with the same slug when one
exists, must carry every one of them. Hermes-specific extras (for example
`trading-research-orchestrator`) are allowed. The check compares skill
sets, not copied text, and needs no upstream checkout.
"""
from __future__ import annotations

import shutil
from pathlib import Path

import yaml

from scripts.sync_claude_trading_skills import skill_containment_gaps

REPO = Path(__file__).resolve().parents[1]


def test_repo_mapping_bundle_cron_containment():
    gaps = skill_containment_gaps(REPO)
    assert not gaps, "skill containment gaps:\n" + "\n".join(gaps)


def test_monthly_review_carries_performance_coach():
    """The monthly coach declared in the mapping is in the bundle and the
    cron preset that actually run."""
    bundle = yaml.safe_load(
        (REPO / "skill-bundles" / "monthly-performance-review.yaml").read_text(encoding="utf-8")
    )
    presets = yaml.safe_load((REPO / "data" / "schedule-presets.yaml").read_text(encoding="utf-8"))
    assert "trade-performance-coach" in bundle["skills"]
    assert "trade-performance-coach" in presets["presets"]["monthly-performance-review"]["skills"]
    prompt = (REPO / "prompts" / "monthly-performance-review.md").read_text(encoding="utf-8")
    assert "trade-performance-coach" in prompt


def _copy_profile(tmp_path: Path) -> Path:
    profile = tmp_path / "profile"
    shutil.copytree(REPO / "data", profile / "data")
    shutil.copytree(REPO / "skill-bundles", profile / "skill-bundles")
    return profile


def _edit_yaml(path: Path, edit) -> None:  # type: ignore[no-untyped-def]
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    edit(data)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def test_fixture_bundle_dropping_a_mapping_skill_is_reported(tmp_path: Path):
    profile = _copy_profile(tmp_path)
    _edit_yaml(
        profile / "skill-bundles" / "monthly-performance-review.yaml",
        lambda d: d["skills"].remove("trade-performance-coach"),
    )
    gaps = skill_containment_gaps(profile)
    assert gaps == [
        "monthly-performance-review: bundle missing mapping skills ['trade-performance-coach']"
    ]


def test_fixture_preset_dropping_a_mapping_skill_is_reported(tmp_path: Path):
    profile = _copy_profile(tmp_path)
    _edit_yaml(
        profile / "data" / "schedule-presets.yaml",
        lambda d: d["presets"]["monthly-performance-review"]["skills"].remove(
            "trade-performance-coach"
        ),
    )
    gaps = skill_containment_gaps(profile)
    assert gaps == [
        "monthly-performance-review: cron preset missing mapping skills ['trade-performance-coach']"
    ]


def test_fixture_hermes_extras_and_order_do_not_count_as_gaps(tmp_path: Path):
    profile = _copy_profile(tmp_path)
    _edit_yaml(
        profile / "skill-bundles" / "monthly-performance-review.yaml",
        lambda d: d.__setitem__("skills", list(reversed(d["skills"])) + ["hermes-only-skill"]),
    )
    assert skill_containment_gaps(profile) == []


def test_fixture_missing_bundle_is_reported(tmp_path: Path):
    profile = _copy_profile(tmp_path)
    (profile / "skill-bundles" / "trade-journal.yaml").unlink()
    assert skill_containment_gaps(profile) == [
        "trade-journal: bundle skill-bundles/trade-journal.yaml missing"
    ]
