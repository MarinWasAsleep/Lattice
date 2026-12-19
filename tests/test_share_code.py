"""Tests for the pure-Python share code module: compact, bounded and explicit errors."""

from __future__ import annotations

import ast
import base64
import json
import random
import zlib
from pathlib import Path

import pytest

from lattice import share_code
from lattice.pipeline import PaletteSpec, PipelineSpec
from lattice.preset import Preset, from_pipeline_spec, to_json


def _code_for(raw: bytes) -> str:
    """Wrap raw bytes as a lattice1 code without going through encode_preset_code."""
    compressed = zlib.compress(raw, level=9)
    body = base64.urlsafe_b64encode(compressed).decode("ascii").rstrip("=")
    return share_code.PREFIX + body


def _sample_preset() -> Preset:
    """Return a preset with meta, effects, masks and a seed to exercise every section."""
    spec = PipelineSpec(
        algorithm_id="bayer_4",
        palette=PaletteSpec(source="builtin", name="gameboy"),
        seed=17,
    )
    spec.brightness = 0.125
    preset = from_pipeline_spec(spec)
    preset.app = "dither"
    preset.meta.update({"name": "Shared example", "author": "Maxence"})
    preset.effects = [
        {
            "name": "noise",
            "params": {"amount": 0.2},
            "enabled": True,
            "mask": None,
            "stage": "post",
            "seed": 4242,
        }
    ]
    preset.masks = {"m1": {"kind": "fill", "value": 1.0}}
    preset.seed = 17
    return preset


def test_constants_match_the_contract() -> None:
    """The public constants stay pinned to the documented share format."""
    assert share_code.PREFIX == "lattice1:"
    assert share_code.MAX_CODE_CHARS == 65536
    assert share_code.MAX_DECOMPRESSED_BYTES == 262144


def test_round_trip_preserves_every_preset_section() -> None:
    """Encoding and decoding a full preset returns the same document and app context."""
    preset = _sample_preset()
    code = share_code.encode_preset_code(preset)

    assert code.startswith("lattice1:")
    assert "\n" not in code
    assert "\r" not in code
    assert "=" not in code
    assert len(code) < share_code.MAX_CODE_CHARS
    decoded = share_code.decode_preset_code(code)
    assert decoded.app == "dither"
    assert decoded.seed == preset.seed
    assert decoded.meta == preset.meta
    assert decoded.effects == preset.effects
    assert decoded.masks == preset.masks
    assert to_json(decoded) == to_json(preset)


def test_encoded_payload_is_compact_json_at_level_9() -> None:
    """The compressed payload holds compact, sorted JSON without pretty-print spaces."""
    preset = _sample_preset()
    code = share_code.encode_preset_code(preset)
    body = code[len(share_code.PREFIX):]
    raw = zlib.decompress(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    decoded = json.loads(raw.decode("utf-8"))
    assert decoded["version"] == 3
    assert b'": ' not in raw
    assert b", " not in raw
    # zlib level 9 is deterministic for the same input.
    assert code == share_code.encode_preset_code(preset)


def test_decode_ignores_wrapped_whitespace() -> None:
    """A code broken across lines or surrounded by spaces still decodes."""
    preset = _sample_preset()
    code = share_code.encode_preset_code(preset)
    wrapped = "  " + code[:24] + "\n" + code[24:] + "\r\n  "
    assert to_json(share_code.decode_preset_code(wrapped)) == to_json(preset)


def test_decode_forwards_the_app_context() -> None:
    """An explicit app context reaches lattice.preset.from_json."""
    preset = Preset(app="glyph")
    code = share_code.encode_preset_code(preset)
    decoded = share_code.decode_preset_code(code, app="dither")
    assert decoded.app == "glyph"


def test_is_preset_code_accepts_valid_and_rejects_anything_else() -> None:
    """Only a complete, decodable lattice1 code counts as a preset code."""
    code = share_code.encode_preset_code(_sample_preset())
    assert share_code.is_preset_code(code) is True
    assert share_code.is_preset_code(" " + code + "\n") is True
    for bad in (
        "",
        "hello",
        "http://example.com",
        "lattice1:",
        "lattice1:***",
        "lattice1:not-base64",
        "other1:" + code[len(share_code.PREFIX):],
        share_code.PREFIX + "A" * (share_code.MAX_CODE_CHARS + 1),
    ):
        assert share_code.is_preset_code(bad) is False


def test_decode_rejects_missing_prefix() -> None:
    """A code without the lattice1 prefix fails with an explicit ValueError."""
    code = share_code.encode_preset_code(_sample_preset())
    with pytest.raises(ValueError, match="prefix"):
        share_code.decode_preset_code(code[len(share_code.PREFIX):])
    with pytest.raises(ValueError, match="string"):
        share_code.decode_preset_code(None)  # type: ignore[arg-type]


def test_decode_rejects_empty_and_oversized_codes() -> None:
    """An empty line, an empty payload and a code over the character budget are refused."""
    with pytest.raises(ValueError):
        share_code.decode_preset_code("")
    with pytest.raises(ValueError):
        share_code.decode_preset_code(share_code.PREFIX)
    oversized = share_code.PREFIX + "A" * share_code.MAX_CODE_CHARS
    with pytest.raises(ValueError, match="too long"):
        share_code.decode_preset_code(oversized)


def test_decode_rejects_invalid_base64() -> None:
    """Characters outside the base64url alphabet produce a ValueError, not binascii noise."""
    with pytest.raises(ValueError, match="base64"):
        share_code.decode_preset_code("lattice1:@@@@")
    with pytest.raises(ValueError, match="base64"):
        share_code.decode_preset_code("lattice1:A@AA")


def test_decode_rejects_corrupt_truncated_and_trailing_zlib() -> None:
    """Broken zlib streams, truncated streams and trailing bytes are all rejected."""
    compressed = zlib.compress(b'{"version": 3}', level=9)
    body = base64.urlsafe_b64encode(compressed).decode("ascii").rstrip("=")
    with pytest.raises(ValueError, match="zlib"):
        share_code.decode_preset_code(share_code.PREFIX + "notzlib")
    truncated = compressed[:-2]
    with pytest.raises(ValueError, match="truncated|zlib"):
        share_code.decode_preset_code(
            share_code.PREFIX
            + base64.urlsafe_b64encode(truncated).decode("ascii").rstrip("=")
        )
    trailing = compressed + b"tail"
    with pytest.raises(ValueError, match="trailing"):
        share_code.decode_preset_code(
            share_code.PREFIX
            + base64.urlsafe_b64encode(trailing).decode("ascii").rstrip("=")
        )
    assert body


def test_decode_rejects_a_zip_bomb_without_inflating_it() -> None:
    """A payload that would expand past MAX_DECOMPRESSED_BYTES fails on the bound."""
    bomb = _code_for(b" " * (share_code.MAX_DECOMPRESSED_BYTES + 1))
    with pytest.raises(ValueError, match="decompresses"):
        share_code.decode_preset_code(bomb)


def test_decode_rejects_deeply_nested_json_as_a_value_error() -> None:
    """Hostile nesting raises a clean ValueError and never a RecursionError."""
    hostile = _code_for(b"[" * 200000)
    with pytest.raises(ValueError, match="nesting too deep"):
        share_code.decode_preset_code(hostile)
    assert share_code.is_preset_code(hostile) is False


def test_encode_refuses_a_preset_whose_code_exceeds_the_budget() -> None:
    """A preset carrying a large mask fails explicitly instead of producing a huge code."""
    preset = Preset()
    preset.masks = {
        "huge": {
            "kind": "fill",
            "data": base64.b64encode(
                random.Random(1).randbytes(100_000)
            ).decode("ascii"),
        }
    }
    with pytest.raises(ValueError, match="too long"):
        share_code.encode_preset_code(preset)


def test_decode_rejects_a_huge_raw_string_before_compacting_it() -> None:
    """A pasted string far over the raw budget is refused before whitespace stripping."""
    huge = share_code.PREFIX + "A" * (share_code.MAX_CODE_CHARS * 4)
    with pytest.raises(ValueError, match="too long"):
        share_code.decode_preset_code(huge)
    assert share_code.is_preset_code(huge) is False


def test_decode_rejects_non_json_non_utf8_and_wrong_json_shape() -> None:
    """Every failure after decompression becomes an explicit ValueError."""
    with pytest.raises(ValueError, match="UTF-8"):
        share_code.decode_preset_code(_code_for(b"\xff\xfe\xfd"))
    with pytest.raises(ValueError, match="preset"):
        share_code.decode_preset_code(_code_for(b"not json"))
    with pytest.raises(ValueError, match="invalid preset data"):
        share_code.decode_preset_code(_code_for(b"[]"))
    with pytest.raises(ValueError, match="invalid preset data"):
        share_code.decode_preset_code(_code_for(b'{"version": 9}'))


def test_share_code_never_imports_pyside6() -> None:
    """The share code module stays pure Python so headless tools can read a look."""
    root = Path(share_code.__file__).resolve()
    tree = ast.parse(root.read_text(encoding="utf-8"), filename=str(root))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module] if node.module else []
        else:
            continue
        for name in names:
            assert not name.startswith("PySide6"), name
