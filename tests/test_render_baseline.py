"""Tests for the render digest baseline (decision D6).

The baseline is not a screenshot: it is one sha256 per (renderer, placement, palette), captured by
``tools/capture_render_baseline.py``. A drift means a rendered mechanism changed; the failure
message names which one, because "some pixels moved" is not a report.

Coverage is part of the contract: every registered renderer must appear in the file, so a renderer
cannot join the core without a digest. A renderer that genuinely cannot be captured is exempted by
name with its reason, never skipped silently.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

import lattice.dither  # noqa: F401  (registers every algorithm)
import lattice.effects  # noqa: F401  (registers every effect)
import lattice.renderers  # noqa: F401  (registers every renderer)
from lattice.cell import list_renderers

ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / "tests" / "data" / "render_baseline.json"
EMPTY = "-"
FIELDS = 3
SHA256 = re.compile(r"^[0-9a-f]{64}$")

# Renderers that cannot carry a digest, with the reason. Keep this empty unless a case is
# genuinely impossible: an exemption is a hole in the gate, not a convenience.
EXEMPT: dict[str, str] = {
    "stroke": "shaded output is not palette-exact: a byte digest was never bit-stable across "
              "runners, and tests/test_stroke.py asserts its ramp, band count and ridge instead",
}


def _baseline() -> dict[str, str]:
    """Return the committed digests, failing with the capture command when the file is absent."""
    if not BASELINE.is_file():
        pytest.fail("tests/data/render_baseline.json is missing: "
                    "run tools/capture_render_baseline.py --write")
    return json.loads(BASELINE.read_text(encoding="utf-8"))


def test_every_key_has_three_fields_and_a_sha256() -> None:
    for key, value in _baseline().items():
        fields = key.split("|")
        assert len(fields) == FIELDS, f"{key!r} is not <renderer>|<placement>|<palette>"
        assert all(field for field in fields), f"{key!r} has an empty field, use {EMPTY!r}"
        assert SHA256.match(value), f"{key!r} does not hold a sha256"


def test_every_registered_renderer_has_a_digest() -> None:
    covered = {key.split("|")[0] for key in _baseline()}
    missing = [name for name in list_renderers() if name not in covered and name not in EXEMPT]
    assert not missing, (
        "renderers without a digest: " + ", ".join(missing)
        + " — add a case to tools/capture_render_baseline.py and re-run it with --write"
    )


def test_exemptions_name_a_real_renderer_with_a_reason() -> None:
    registered = set(list_renderers())
    for name, reason in EXEMPT.items():
        assert name in registered, f"{name!r} is exempt but is not a registered renderer"
        assert reason.strip(), f"{name!r} is exempt without a reason"


def test_the_baseline_matches_a_fresh_capture() -> None:
    from tools.capture_render_baseline import capture

    current = capture()
    committed = _baseline()
    for key in sorted(set(current) & set(committed)):
        if current[key] != committed[key]:
            print(f"DRIFT {key}: committed={committed[key]} computed={current[key]}")
    added = sorted(set(current) - set(committed))
    removed = sorted(set(committed) - set(current))
    changed = sorted(key for key in set(current) & set(committed) if current[key] != committed[key])
    assert not added, f"captured but not committed: {added}"
    assert not removed, f"committed but no longer captured: {removed}"
    assert not changed, (
        "these mechanisms changed: " + ", ".join(changed)
        + " — re-run tools/capture_render_baseline.py --write and name the change in the commit"
        " (a digest is a visual fingerprint at a 4/255 quantum, so a one-level rounding flip of"
        " the platform's libm does not count as a change)"
    )
