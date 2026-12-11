"""Tests for third-party entry-point plugins and custom JSON dithering matrices."""

from __future__ import annotations

import importlib.metadata
import json
import logging
import os
import types
from dataclasses import dataclass

import numpy as np
import pytest
from PIL import Image as PILImage

import lattice.dither  # noqa: F401
from lattice import cell, color, plugins, registry
from lattice.dither import custom
from lattice.pipeline import PaletteSpec, PipelineSpec, render
from lattice.types import ParamSpec

METRICS = ("srgb", "linear", "oklab", "lab2000")
ATYPICAL_SHAPES = ((1, 5), (37, 23), (64, 64))


@dataclass
class _FakeEntryPoint:
    """Minimal importlib.metadata.EntryPoint double for tests."""

    name: str
    value: str
    group: str
    target: object = None
    load_error: Exception | None = None

    def load(self) -> object:
        if self.load_error is not None:
            raise self.load_error
        return self.target


class _DummyRenderer:
    """Minimal CellRenderer implementation for plugin discovery tests."""

    def __init__(self, name: str = "plugin_dummy_renderer") -> None:
        self.name = name

    def cell_aspect(self) -> float:
        return 1.0

    def subgrid(self) -> tuple[int, int]:
        return (1, 1)

    def consumes(self) -> frozenset[str]:
        return frozenset({"index"})

    def render(self, grid, palette, style):
        return PILImage.new("RGB", (grid.cols * grid.cell_w, grid.rows * grid.cell_h))


def _dummy_algo(img, palette, params):
    return np.zeros(img.shape[:2], dtype=np.int32)


def _dummy_algo_alt(img, palette, params):
    return np.ones(img.shape[:2], dtype=np.int32)


def _dummy_effect(img, params, rng):
    return img.copy()


def _dummy_effect_alt(img, params, rng):
    return np.zeros_like(img)


@pytest.fixture(autouse=True)
def isolated_user_matrices_dir(monkeypatch, tmp_path):
    """Isolate LATTICE_MATRICES_DIR to an empty directory and clear cache for every test."""
    empty_dir = tmp_path / "empty_matrices"
    empty_dir.mkdir()
    monkeypatch.setenv(custom.MATRICES_DIR_ENV_VAR, str(empty_dir))
    custom.clear_matrix_cache()
    yield empty_dir
    custom.clear_matrix_cache()


@pytest.fixture
def isolated_plugin_env(monkeypatch):
    """Isolate registries, renderers and loaded plugin state for each test."""
    monkeypatch.setattr(registry, "_ALGORITHMS", dict(registry._ALGORITHMS))
    monkeypatch.setattr(registry, "_EFFECTS", dict(registry._EFFECTS))
    monkeypatch.setattr(registry, "_DYNAMIC_PARAMS", dict(registry._DYNAMIC_PARAMS))
    monkeypatch.setattr(cell, "_RENDERERS", dict(cell._RENDERERS))
    monkeypatch.setattr(plugins, "_LOADED_KEYS", set())
    monkeypatch.delenv(plugins.DISABLE_ENV_VAR, raising=False)


def _mock_entry_points(monkeypatch, by_group: dict[str, list[_FakeEntryPoint]]) -> None:
    def fake_entry_points(*, group: str | None = None):
        if group is None:
            return [ep for eps in by_group.values() for ep in eps]
        return list(by_group.get(group, ()))

    monkeypatch.setattr(importlib.metadata, "entry_points", fake_entry_points)


# ---------------------------------------------------------------------------
# Entry-point plugin discovery tests
# ---------------------------------------------------------------------------


def test_discover_plugins_loads_all_three_groups(isolated_plugin_env, monkeypatch):
    calls: list[str] = []

    def register_algo() -> None:
        calls.append("algo")
        registry.register_algorithm("plug_algo", "Plugin Algo", "other")(_dummy_algo)

    def register_eff() -> None:
        calls.append("effect")
        registry.register_effect("plug_effect", "Plugin Effect")(_dummy_effect)

    def register_rend() -> None:
        calls.append("renderer")
        cell.register_renderer(_DummyRenderer())

    _mock_entry_points(
        monkeypatch,
        {
            plugins.GROUP_ALGORITHMS: [
                _FakeEntryPoint(
                    "plug_algo", "pkg.a:register", plugins.GROUP_ALGORITHMS, register_algo
                )
            ],
            plugins.GROUP_EFFECTS: [
                _FakeEntryPoint("plug_eff", "pkg.e:register", plugins.GROUP_EFFECTS, register_eff)
            ],
            plugins.GROUP_RENDERERS: [
                _FakeEntryPoint(
                    "plug_rend", "pkg.r:register", plugins.GROUP_RENDERERS, register_rend
                )
            ],
        },
    )

    report = registry.load_plugins()

    assert not report.disabled
    assert len(report.loaded) == 3
    assert report.failed == []
    assert report.skipped == []
    assert calls == ["algo", "effect", "renderer"]
    assert registry.get_algorithm("plug_algo").name == "Plugin Algo"
    assert registry.get_effect("plug_effect").name == "Plugin Effect"
    assert cell.get_renderer("plugin_dummy_renderer").name == "plugin_dummy_renderer"


def test_discover_plugins_supports_module_and_descriptor_targets(isolated_plugin_env, monkeypatch):
    module_obj = types.ModuleType("fake_plugin_mod")

    algo_info = registry.AlgorithmInfo("desc_algo", "Desc Algo", "other", (), _dummy_algo)
    eff_info = registry.EffectInfo("desc_eff", "Desc Eff", (), _dummy_effect)
    renderer_inst = _DummyRenderer()

    _mock_entry_points(
        monkeypatch,
        {
            plugins.GROUP_ALGORITHMS: [
                _FakeEntryPoint(
                    "mod_algo", "fake_plugin_mod", plugins.GROUP_ALGORITHMS, module_obj
                ),
                _FakeEntryPoint(
                    "desc_algo", "pkg:make_algo", plugins.GROUP_ALGORITHMS, lambda: algo_info
                ),
            ],
            plugins.GROUP_EFFECTS: [
                _FakeEntryPoint(
                    "desc_eff", "pkg:make_eff", plugins.GROUP_EFFECTS, lambda: eff_info
                ),
            ],
            plugins.GROUP_RENDERERS: [
                _FakeEntryPoint(
                    "desc_rend", "pkg:renderer", plugins.GROUP_RENDERERS, renderer_inst
                ),
            ],
        },
    )

    report = plugins.discover_plugins()
    assert len(report.loaded) == 4
    assert report.failed == []
    assert registry.get_algorithm("desc_algo").fn is _dummy_algo
    assert registry.get_effect("desc_eff").fn is _dummy_effect
    assert cell.get_renderer("plugin_dummy_renderer") is renderer_inst

    # Reload with identical descriptors is idempotent (no duplicate failure)
    reloaded = plugins.discover_plugins(reload=True)
    assert len(reloaded.loaded) == 4
    assert reloaded.failed == []


def test_discover_plugins_atomic_rollback_on_partial_failure(
    isolated_plugin_env, monkeypatch, caplog
):
    def half_broken_plugin() -> None:
        registry.register_algorithm("partial_algo", "Partial Algo", "other")(_dummy_algo)
        registry.register_effect("partial_eff", "Partial Eff")(_dummy_effect)
        cell.register_renderer(_DummyRenderer("partial_renderer"))
        raise RuntimeError("failed halfway through")

    def clean_plugin() -> None:
        # Must succeed even using the same id that the broken plugin rolled back
        registry.register_algorithm("partial_algo", "Clean Algo", "other")(_dummy_algo_alt)

    _mock_entry_points(
        monkeypatch,
        {
            plugins.GROUP_ALGORITHMS: [
                _FakeEntryPoint(
                    "half_broken", "bad:reg", plugins.GROUP_ALGORITHMS, half_broken_plugin
                ),
                _FakeEntryPoint("clean", "good:reg", plugins.GROUP_ALGORITHMS, clean_plugin),
            ],
        },
    )

    with caplog.at_level(logging.WARNING, logger=plugins.LOGGER.name):
        report = plugins.discover_plugins()

    assert [f.name for f in report.failed] == ["half_broken"]
    assert [e.name for e in report.loaded] == ["clean"]
    assert registry.get_algorithm("partial_algo").fn is _dummy_algo_alt
    with pytest.raises(KeyError):
        registry.get_effect("partial_eff")
    with pytest.raises(KeyError):
        cell.get_renderer("partial_renderer")
    assert len(caplog.records) == 1


def test_discover_plugins_rejects_descriptor_collisions(isolated_plugin_env, monkeypatch, caplog):
    registry.register_algorithm("collide_algo", "Original Algo", "other")(_dummy_algo)
    registry.register_effect("collide_eff", "Original Eff")(_dummy_effect)
    orig_renderer = _DummyRenderer("collide_rend")
    cell.register_renderer(orig_renderer)

    bad_algo = registry.AlgorithmInfo("collide_algo", "Hijack", "other", (), _dummy_algo_alt)
    bad_eff = registry.EffectInfo("collide_eff", "Hijack", (), _dummy_effect_alt)
    bad_rend = _DummyRenderer("collide_rend")

    _mock_entry_points(
        monkeypatch,
        {
            plugins.GROUP_ALGORITHMS: [
                _FakeEntryPoint("c_algo", "p:a", plugins.GROUP_ALGORITHMS, lambda: bad_algo)
            ],
            plugins.GROUP_EFFECTS: [
                _FakeEntryPoint("c_eff", "p:e", plugins.GROUP_EFFECTS, lambda: bad_eff)
            ],
            plugins.GROUP_RENDERERS: [
                _FakeEntryPoint("c_rend", "p:r", plugins.GROUP_RENDERERS, bad_rend)
            ],
        },
    )

    with caplog.at_level(logging.WARNING, logger=plugins.LOGGER.name):
        report = plugins.discover_plugins()

    assert report.loaded == []
    assert [f.name for f in report.failed] == ["c_algo", "c_eff", "c_rend"]
    assert all("ValueError" in f.error for f in report.failed)
    assert registry.get_algorithm("collide_algo").fn is _dummy_algo
    assert registry.get_effect("collide_eff").fn is _dummy_effect
    assert cell.get_renderer("collide_rend") is orig_renderer


def test_discover_plugins_isolates_failures_and_logs_warning(
    isolated_plugin_env, monkeypatch, caplog
):
    def broken_register() -> None:
        raise RuntimeError("boom during register")

    def good_register() -> None:
        registry.register_algorithm("surviving_algo", "Surviving", "other")(_dummy_algo)

    _mock_entry_points(
        monkeypatch,
        {
            plugins.GROUP_ALGORITHMS: [
                _FakeEntryPoint(
                    "broken_import",
                    "bad.pkg:missing",
                    plugins.GROUP_ALGORITHMS,
                    load_error=ImportError("no such module"),
                ),
                _FakeEntryPoint(
                    "broken_call",
                    "bad.pkg:register",
                    plugins.GROUP_ALGORITHMS,
                    broken_register,
                ),
                _FakeEntryPoint(
                    "good",
                    "good.pkg:register",
                    plugins.GROUP_ALGORITHMS,
                    good_register,
                ),
            ],
        },
    )

    with caplog.at_level(logging.WARNING, logger=plugins.LOGGER.name):
        report = plugins.discover_plugins()

    assert [entry.name for entry in report.loaded] == ["good"]
    assert [fail.name for fail in report.failed] == ["broken_import", "broken_call"]
    assert "ImportError" in report.failed[0].error
    assert "RuntimeError" in report.failed[1].error
    assert registry.get_algorithm("surviving_algo").name == "Surviving"
    assert len(caplog.records) == 2


def test_discover_plugins_idempotent_reload_and_reset_state(isolated_plugin_env, monkeypatch):
    count = 0

    def register_once() -> None:
        nonlocal count
        count += 1

    _mock_entry_points(
        monkeypatch,
        {
            plugins.GROUP_EFFECTS: [
                _FakeEntryPoint("counter", "pkg:count", plugins.GROUP_EFFECTS, register_once)
            ],
        },
    )

    first = plugins.discover_plugins()
    second = plugins.discover_plugins()
    third = plugins.discover_plugins(reload=True)
    plugins.reset_plugin_state()
    fourth = plugins.discover_plugins()

    assert count == 3
    assert len(first.loaded) == 1 and first.skipped == []
    assert second.loaded == [] and len(second.skipped) == 1
    assert len(third.loaded) == 1 and third.skipped == []
    assert len(fourth.loaded) == 1 and fourth.skipped == []


@pytest.mark.parametrize(
    ("env_value", "expected_disabled"),
    [("1", True), ("true", True), ("TRUE", True), ("yes", True), ("on", True), ("0", False)],
)
def test_discover_plugins_disable_env_var_values(
    isolated_plugin_env, monkeypatch, env_value: str, expected_disabled: bool
):
    called = False

    def fake_eps(*, group=None):
        nonlocal called
        called = True
        return []

    monkeypatch.setattr(importlib.metadata, "entry_points", fake_eps)
    monkeypatch.setenv(plugins.DISABLE_ENV_VAR, env_value)

    report = plugins.discover_plugins()
    assert report.disabled is expected_disabled
    assert called is (not expected_disabled)


def test_discover_plugins_group_filter_and_validation(isolated_plugin_env, monkeypatch):
    seen: list[str] = []
    _mock_entry_points(
        monkeypatch,
        {
            plugins.GROUP_ALGORITHMS: [
                _FakeEntryPoint(
                    "a", "p:a", plugins.GROUP_ALGORITHMS, lambda: seen.append("algo")
                )
            ],
            plugins.GROUP_EFFECTS: [
                _FakeEntryPoint("e", "p:e", plugins.GROUP_EFFECTS, lambda: seen.append("eff"))
            ],
        },
    )

    report = plugins.discover_plugins(groups=(plugins.GROUP_EFFECTS,))
    assert seen == ["eff"]
    assert [entry.group for entry in report.loaded] == [plugins.GROUP_EFFECTS]

    with pytest.raises(ValueError, match="unknown plugin group"):
        plugins.discover_plugins(groups=("lattice.unknown",))


def test_dynamic_params_provider_failure_falls_back_to_static_params(
    isolated_plugin_env, monkeypatch, caplog
):
    def broken_provider():
        raise RuntimeError("disk exploded")

    monkeypatch.setitem(registry._DYNAMIC_PARAMS, "custom_diffusion", broken_provider)
    with caplog.at_level(logging.WARNING, logger=registry.LOGGER.name):
        info = registry.get_algorithm("custom_diffusion")

    assert info.id == "custom_diffusion"
    assert info.params[0].choices == ("pigeon", "simple_2d", "minimized")
    assert any("custom_diffusion" in rec.message for rec in caplog.records)


# ---------------------------------------------------------------------------
# Custom JSON matrix parsing & validation tests
# ---------------------------------------------------------------------------


def test_load_matrix_json_diffusion_valid_explicit_and_implicit_divisor():
    explicit = custom.load_matrix_json(
        json.dumps(
            {
                "name": "pigeon_copy",
                "type": "diffusion",
                "divisor": 14,
                "origin": [0, 2],
                "weights": [
                    [0, 0, 0, 2, 1],
                    [0, 2, 2, 2, 0],
                    [1, 0, 1, 0, 1],
                ],
            }
        )
    )
    assert explicit["name"] == "pigeon_copy"
    assert explicit["type"] == "diffusion"
    assert explicit["divisor"] == 14.0
    assert explicit["origin"] == [0, 2]
    offsets, weights = custom.compile_diffusion_matrix(explicit)
    assert offsets.shape == (8, 2)
    assert np.isclose(weights.sum(), 12.0 / 14.0)

    implicit = custom.load_matrix_json(
        json.dumps(
            {
                "name": "fs_auto",
                "type": "diffusion",
                "origin": [0, 1],
                "weights": [[0, 0, 7], [3, 5, 1]],
            }
        )
    )
    assert implicit["divisor"] == 16.0


def test_load_matrix_json_ordered_normalization_modes():
    ranked = custom.load_matrix_json(
        json.dumps(
            {
                "name": "diag_4",
                "type": "ordered",
                "matrix": [
                    [0, 4, 8, 12],
                    [13, 1, 5, 9],
                    [10, 14, 2, 6],
                    [7, 11, 15, 3],
                ],
            }
        )
    )
    t_ranked = custom.normalize_ordered_matrix(ranked)
    assert t_ranked.dtype == np.float32
    assert t_ranked.shape == (4, 4)
    assert float(t_ranked.min()) >= 0.0
    assert float(t_ranked.max()) < 1.0
    assert np.isclose(t_ranked[0, 0], 0.5 / 16.0)

    scaled = custom.load_matrix_json(
        json.dumps(
            {
                "name": "scaled_2",
                "type": "ordered",
                "scale": 4,
                "matrix": [[0, 2], [3, 1]],
            }
        )
    )
    t_scaled = custom.normalize_ordered_matrix(scaled)
    assert np.allclose(t_scaled, np.array([[0.0, 0.5], [0.75, 0.25]], dtype=np.float32))

    already_norm = custom.load_matrix_json(
        json.dumps(
            {
                "name": "float_2",
                "type": "ordered",
                "matrix": [[0.1, 0.6], [0.85, 0.35]],
            }
        )
    )
    t_float = custom.normalize_ordered_matrix(already_norm)
    assert np.allclose(t_float, np.array([[0.1, 0.6], [0.85, 0.35]], dtype=np.float32))

    constant = custom.load_matrix_json(
        json.dumps({"name": "const", "type": "ordered", "matrix": [[5, 5], [5, 5]]})
    )
    assert np.allclose(custom.normalize_ordered_matrix(constant), 0.5)


@pytest.mark.parametrize(
    "payload",
    [
        "not json at all",
        "[]",
        # Deeply nested JSON (RecursionError -> ValueError)
        "[" * 2000 + "]" * 2000,
        # 400-digit integer (OverflowError on float() -> ValueError)
        '{"name": "huge", "type": "ordered", "matrix": [[' + ("9" * 400) + "]]}",
        '{"name": "huge_div", "type": "diffusion", "origin": [0, 0], '
        '"divisor": ' + ("9" * 400) + ', "weights": [[0, 1]]}',
        json.dumps({"name": "bad_type", "type": "halftone", "matrix": [[0]]}),
        json.dumps({"name": "   ", "type": "ordered", "matrix": [[0]]}),
        # Empty / jagged matrices
        json.dumps({"name": "empty_d", "type": "diffusion", "origin": [0, 0], "weights": []}),
        json.dumps({"name": "empty_row", "type": "diffusion", "origin": [0, 0], "weights": [[]]}),
        json.dumps(
            {"name": "jagged", "type": "diffusion", "origin": [0, 0], "weights": [[0, 1], [1]]}
        ),
        json.dumps({"name": "empty_o", "type": "ordered", "matrix": []}),
        json.dumps({"name": "jagged_o", "type": "ordered", "matrix": [[0, 1], [2]]}),
        # Dimensions exceeding MAX_MATRIX_SIDE (64)
        json.dumps(
            {"name": "tall_o", "type": "ordered", "matrix": [[0] for _ in range(65)]}
        ),
        json.dumps(
            {"name": "wide_o", "type": "ordered", "matrix": [list(range(65))]}
        ),
        json.dumps(
            {
                "name": "wide_d",
                "type": "diffusion",
                "origin": [0, 0],
                "divisor": 1,
                "weights": [[0] + [0] * 63 + [1]],
            }
        ),
        # NaN / Inf / bool
        (
            '{"name": "nan_d", "type": "diffusion", "origin": [0, 0], '
            '"divisor": 1, "weights": [[0, NaN]]}'
        ),
        '{"name": "inf_o", "type": "ordered", "matrix": [[0, Infinity]]}',
        json.dumps({"name": "bool_o", "type": "ordered", "matrix": [[True, 0]]}),
        # Negative diffusion weights, zero sum with explicit divisor, sum/divisor > 1
        json.dumps(
            {
                "name": "neg_w",
                "type": "diffusion",
                "origin": [0, 0],
                "divisor": 2,
                "weights": [[0, 3], [-1, 0]],
            }
        ),
        json.dumps(
            {
                "name": "zero_sum_explicit_div",
                "type": "diffusion",
                "origin": [0, 0],
                "divisor": 14,
                "weights": [[0, 0], [0, 0]],
            }
        ),
        json.dumps(
            {
                "name": "unstable_ratio",
                "type": "diffusion",
                "origin": [0, 0],
                "divisor": 2,
                "weights": [[0, 2], [1, 0]],
            }
        ),
        # Divisor / scale invalid
        json.dumps(
            {
                "name": "div0",
                "type": "diffusion",
                "origin": [0, 0],
                "divisor": 0,
                "weights": [[0, 1]],
            }
        ),
        json.dumps(
            {
                "name": "div_neg",
                "type": "diffusion",
                "origin": [0, 0],
                "divisor": -4,
                "weights": [[0, 1]],
            }
        ),
        json.dumps(
            {"name": "sum0", "type": "diffusion", "origin": [0, 0], "weights": [[0, 0], [0, 0]]}
        ),
        json.dumps({"name": "scale0", "type": "ordered", "scale": 0, "matrix": [[0, 1]]}),
        # Origin invalid / out of bounds
        json.dumps({"name": "no_origin", "type": "diffusion", "divisor": 1, "weights": [[0, 1]]}),
        json.dumps(
            {
                "name": "oob_origin",
                "type": "diffusion",
                "origin": [0, 2],
                "divisor": 1,
                "weights": [[0, 1]],
            }
        ),
        json.dumps(
            {
                "name": "neg_origin",
                "type": "diffusion",
                "origin": [-1, 0],
                "divisor": 1,
                "weights": [[0, 1]],
            }
        ),
        json.dumps(
            {
                "name": "bool_origin",
                "type": "diffusion",
                "origin": [False, 0],
                "divisor": 1,
                "weights": [[0, 1]],
            }
        ),
        # Non-zero causal weights (at origin, left of origin, above origin)
        json.dumps(
            {
                "name": "on_origin",
                "type": "diffusion",
                "origin": [0, 1],
                "divisor": 4,
                "weights": [[0, 1, 2], [0, 1, 0]],
            }
        ),
        json.dumps(
            {
                "name": "before_origin_same_row",
                "type": "diffusion",
                "origin": [0, 1],
                "divisor": 4,
                "weights": [[1, 0, 2], [0, 1, 0]],
            }
        ),
        json.dumps(
            {
                "name": "above_origin",
                "type": "diffusion",
                "origin": [1, 1],
                "divisor": 4,
                "weights": [[0, 1, 0], [0, 0, 2]],
            }
        ),
    ],
)
def test_load_matrix_json_rejects_invalid_specs(payload):
    with pytest.raises(ValueError):
        custom.load_matrix_json(payload)


def test_load_matrix_file_rejects_oversized_file(tmp_path):
    big = tmp_path / "huge.json"
    big.write_bytes(b" " * (custom.MAX_MATRIX_FILE_BYTES + 1))
    with pytest.raises(ValueError, match="exceeds"):
        custom.load_matrix_file(big)


# ---------------------------------------------------------------------------
# User directory discovery, caching, builtin protection and direct file paths
# ---------------------------------------------------------------------------


def test_user_matrices_dir_env_precedence(monkeypatch, tmp_path):
    custom_dir = tmp_path / "override_matrices"
    monkeypatch.setenv(custom.MATRICES_DIR_ENV_VAR, str(custom_dir))
    assert custom.user_matrices_dir() == custom_dir

    monkeypatch.delenv(custom.MATRICES_DIR_ENV_VAR, raising=False)
    xdg = tmp_path / "xdg_cfg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    assert custom.user_matrices_dir() == xdg / "Lattice" / "matrices"


def test_list_available_matrices_protects_builtins_dedups_and_caches(
    monkeypatch, tmp_path, caplog
):
    user_dir = tmp_path / "user_matrices"
    user_dir.mkdir()
    monkeypatch.setenv(custom.MATRICES_DIR_ENV_VAR, str(user_dir))

    # Valid user matrices
    (user_dir / "a_my_diff.json").write_text(
        json.dumps(
            {
                "name": "my_diff",
                "type": "diffusion",
                "divisor": 4,
                "origin": [0, 1],
                "weights": [[0, 0, 2], [1, 1, 0]],
            }
        ),
        encoding="utf-8",
    )
    # Duplicate user name (second file must be ignored with warning)
    (user_dir / "b_my_diff_dup.json").write_text(
        json.dumps(
            {
                "name": "my_diff",
                "type": "diffusion",
                "divisor": 2,
                "origin": [0, 0],
                "weights": [[0, 1], [1, 0]],
            }
        ),
        encoding="utf-8",
    )
    # Attempt to overwrite built-in "pigeon" (must be ignored, built-in preserved)
    (user_dir / "c_hijack_pigeon.json").write_text(
        json.dumps(
            {
                "name": "pigeon",
                "type": "diffusion",
                "divisor": 2,
                "origin": [0, 0],
                "weights": [[0, 1], [1, 0]],
            }
        ),
        encoding="utf-8",
    )
    # Valid ordered user matrix
    (user_dir / "d_my_ord.json").write_text(
        json.dumps({"name": "my_ord", "type": "ordered", "matrix": [[0, 2], [3, 1]]}),
        encoding="utf-8",
    )
    # Corrupt JSON + oversized file (> 1 MiB)
    corrupt_path = user_dir / "e_corrupt.json"
    corrupt_path.write_text("{broken json", encoding="utf-8")
    (user_dir / "f_huge.json").write_bytes(b"{" + b" " * custom.MAX_MATRIX_FILE_BYTES)

    with caplog.at_level(logging.WARNING, logger=custom.LOGGER.name):
        diff_map = custom.list_available_matrices("diffusion")
        ord_map = custom.list_available_matrices("ordered")
        first_warning_count = len(caplog.records)
        # Second scan with unchanged mtime/size must NOT re-log the same warnings
        diff_map_2 = custom.list_available_matrices("diffusion")
        second_warning_count = len(caplog.records)

    assert {"pigeon", "simple_2d", "minimized", "my_diff"} == set(diff_map)
    assert diff_map == diff_map_2
    assert diff_map["pigeon"]["divisor"] == 14.0  # Built-in untouched
    assert diff_map["my_diff"]["divisor"] == 4.0  # First file won over duplicate
    assert {"spiral_4", "cross_4", "diamond_4", "my_ord"} == set(ord_map)
    assert first_warning_count >= 4
    assert second_warning_count == first_warning_count

    # Updating the corrupt file's content/mtime invalidates its cache entry
    corrupt_path.write_text(
        json.dumps(
            {
                "name": "repaired",
                "type": "diffusion",
                "divisor": 2,
                "origin": [0, 0],
                "weights": [[0, 1], [1, 0]],
            }
        ),
        encoding="utf-8",
    )
    st = corrupt_path.stat()
    os.utime(corrupt_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    assert "repaired" in custom.list_available_matrices("diffusion")

    # Dynamic ParamSpec choices expose user matrices immediately
    diff_info = registry.get_algorithm("custom_diffusion")
    ord_info = registry.get_algorithm("custom_ordered")
    assert "my_diff" in diff_info.params[0].choices
    assert "my_ord" in ord_info.params[0].choices


def test_direct_json_path_and_missing_or_non_json_errors(tmp_path):
    diff_file = tmp_path / "direct_diff.json"
    diff_file.write_text(
        json.dumps(
            {
                "name": "direct_diff",
                "type": "diffusion",
                "divisor": 8,
                "origin": [0, 0],
                "weights": [[0, 3], [3, 2]],
            }
        ),
        encoding="utf-8",
    )
    ord_file = tmp_path / "direct_ord.json"
    ord_file.write_text(
        json.dumps(
            {
                "name": "direct_ord",
                "type": "ordered",
                "matrix": [[0, 3, 1], [2, 4, 5]],
            }
        ),
        encoding="utf-8",
    )
    non_json_file = tmp_path / "not_json.txt"
    non_json_file.write_text(diff_file.read_text(encoding="utf-8"), encoding="utf-8")
    missing_json = tmp_path / "does_not_exist.json"

    rng = np.random.default_rng(42)
    img = rng.random((16, 16, 3), dtype=np.float32)
    palette = np.array([[0.0, 0.0, 0.0], [1.0, 1.0, 1.0]], dtype=np.float32)

    for alg_id, path in (("custom_diffusion", diff_file), ("custom_ordered", ord_file)):
        info = registry.get_algorithm(alg_id)
        resolved = registry.resolve_params(info.params, {"matrix": str(path)})
        assert resolved["matrix"] == str(path)
        out = info.fn(img, palette, resolved)
        assert out.dtype == np.int32
        assert out.shape == (16, 16)
        assert set(np.unique(out)).issubset({0, 1})

        # Also works end-to-end through PipelineSpec without schema changes (D3)
        rgb8 = render(
            img,
            PipelineSpec(
                algorithm_id=alg_id,
                algorithm_params={"matrix": str(path)},
                palette=PaletteSpec(source="builtin", name="bw"),
            ),
        )
        assert rgb8.shape == (16, 16, 3)
        assert rgb8.dtype == np.uint8

    diff_info = registry.get_algorithm("custom_diffusion")
    # Unknown name
    with pytest.raises(ValueError, match="invalid choice"):
        registry.resolve_params(diff_info.params, {"matrix": "does_not_exist"})
    # Non-existent .json path -> explicit "matrix file not found" in both paths
    with pytest.raises(ValueError, match="matrix file not found"):
        registry.resolve_params(diff_info.params, {"matrix": str(missing_json)})
    with pytest.raises(ValueError, match="matrix file not found"):
        diff_info.fn(
            img, palette, {"matrix": str(missing_json), "serpentine": True, "strength": 1.0}
        )
    # Existing file without .json suffix -> rejected consistently
    with pytest.raises(ValueError):
        registry.resolve_params(diff_info.params, {"matrix": str(non_json_file)})
    with pytest.raises(ValueError, match="unknown diffusion matrix"):
        diff_info.fn(
            img, palette, {"matrix": str(non_json_file), "serpentine": True, "strength": 1.0}
        )
    # Wrong matrix type in .json file
    with pytest.raises(ValueError, match="expected 'diffusion'"):
        diff_info.fn(img, palette, {"matrix": str(ord_file), "serpentine": True, "strength": 1.0})


# ---------------------------------------------------------------------------
# Bit-for-bit compatibility proofs against built-in algorithms
# ---------------------------------------------------------------------------


def _run_alg(alg_id: str, img: np.ndarray, palette: np.ndarray, metric: str, **params):
    info = registry.get_algorithm(alg_id)
    resolved = registry.resolve_params(info.params, params)
    code = color.metric_code(metric)
    resolved["_color_metric"] = code
    return info.fn(
        color.to_working_space(img, code),
        color.to_working_space(palette, code),
        resolved,
    )


@pytest.mark.parametrize("serpentine", (True, False))
def test_custom_diffusion_floyd_steinberg_bit_exact(tmp_path, serpentine: bool):
    fs_json = tmp_path / "fs.json"
    fs_json.write_text(
        json.dumps(
            {
                "name": "fs_custom",
                "type": "diffusion",
                "divisor": 16,
                "origin": [0, 1],
                "weights": [[0, 0, 7], [3, 5, 1]],
            }
        ),
        encoding="utf-8",
    )
    rng = np.random.default_rng(123)
    img = np.ascontiguousarray(rng.random((37, 29, 3), dtype=np.float32))
    palette = np.array(
        [[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [1.0, 1.0, 1.0]],
        dtype=np.float32,
    )

    builtin_out = _run_alg("floyd_steinberg", img, palette, "srgb", serpentine=serpentine)
    custom_out = _run_alg(
        "custom_diffusion", img, palette, "srgb", matrix=str(fs_json), serpentine=serpentine
    )
    assert np.array_equal(custom_out, builtin_out)


@pytest.mark.parametrize("spread", (0.5, 1.0, 1.5))
def test_custom_ordered_bayer_4_bit_exact(tmp_path, spread: float):
    bayer4_json = tmp_path / "bayer4.json"
    bayer4_json.write_text(
        json.dumps(
            {
                "name": "bayer4_custom",
                "type": "ordered",
                "matrix": [
                    [0, 8, 2, 10],
                    [12, 4, 14, 6],
                    [3, 11, 1, 9],
                    [15, 7, 13, 5],
                ],
            }
        ),
        encoding="utf-8",
    )
    rng = np.random.default_rng(456)
    img = np.ascontiguousarray(rng.random((37, 29, 3), dtype=np.float32))
    palette = np.array(
        [[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [1.0, 1.0, 1.0]],
        dtype=np.float32,
    )

    builtin_out = _run_alg("bayer_4", img, palette, "srgb", spread=spread, matrix_scale=1)
    custom_out = _run_alg(
        "custom_ordered", img, palette, "srgb", matrix=str(bayer4_json), spread=spread
    )
    assert np.array_equal(custom_out, builtin_out)


# ---------------------------------------------------------------------------
# Rendering invariants: metrics, strength, determinism, atypical shapes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("alg_id", ("custom_diffusion", "custom_ordered"))
@pytest.mark.parametrize("metric", METRICS)
def test_custom_algorithms_strength_zero_half_one_all_metrics(alg_id: str, metric: str):
    rng = np.random.default_rng(19)
    img = np.ascontiguousarray(rng.random((24, 18, 3), dtype=np.float32))
    palette = np.array(
        [[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [1.0, 1.0, 1.0]],
        dtype=np.float32,
    )

    expected_nearest = color.nearest_index(img, palette, metric)
    zero = _run_alg(alg_id, img, palette, metric, strength=0.0)
    half = _run_alg(alg_id, img, palette, metric, strength=0.5)
    full = _run_alg(alg_id, img, palette, metric, strength=1.0)
    full_again = _run_alg(alg_id, img, palette, metric, strength=1.0)

    assert np.array_equal(zero, expected_nearest)
    assert np.array_equal(full, full_again)
    if metric != "lab2000" or alg_id == "custom_diffusion":
        assert not np.array_equal(half, zero)
        assert not np.array_equal(half, full)
    else:
        # CIELAB L* spans [0, 100]; test a smooth mid-tone ramp so spread shifts cross
        # palette decision boundaries cleanly at both 0.5 and 1.0 strength.
        ramp = np.linspace(0.45, 0.55, 64, dtype=np.float32)
        grad = np.broadcast_to(ramp[None, :, None], (16, 64, 3)).copy()
        bw = np.array([[0.0, 0.0, 0.0], [1.0, 1.0, 1.0]], dtype=np.float32)
        z_g = _run_alg(alg_id, grad, bw, metric, strength=0.0, spread=1.0)
        h_g = _run_alg(alg_id, grad, bw, metric, strength=0.5, spread=1.0)
        f_g = _run_alg(alg_id, grad, bw, metric, strength=1.0, spread=1.0)
        assert np.array_equal(z_g, color.nearest_index(grad, bw, metric))
        assert not np.array_equal(h_g, z_g)
        assert not np.array_equal(h_g, f_g)


@pytest.mark.parametrize("alg_id", ("custom_diffusion", "custom_ordered"))
@pytest.mark.parametrize("shape", ATYPICAL_SHAPES)
def test_custom_algorithms_atypical_shapes_and_builtins(alg_id: str, shape: tuple[int, int]):
    rng = np.random.default_rng(99)
    img = np.ascontiguousarray(rng.random((*shape, 3), dtype=np.float32))
    palette = np.array(
        [[0.0, 0.0, 0.0], [0.5, 0.5, 0.5], [1.0, 1.0, 1.0]],
        dtype=np.float32,
    )
    info = registry.get_algorithm(alg_id)
    matrix_choices = info.params[0].choices
    assert len(matrix_choices) >= 3

    for matrix_name in matrix_choices:
        out = _run_alg(alg_id, img, palette, "srgb", matrix=matrix_name)
        assert out.dtype == np.int32
        assert out.shape == shape
        assert int(out.min()) >= 0
        assert int(out.max()) < palette.shape[0]


def test_custom_diffusion_serpentine_changes_output():
    rng = np.random.default_rng(7)
    img = np.ascontiguousarray(rng.random((24, 18, 3), dtype=np.float32))
    palette = np.array([[0.0, 0.0, 0.0], [1.0, 1.0, 1.0]], dtype=np.float32)

    serp_on = _run_alg("custom_diffusion", img, palette, "srgb", serpentine=True)
    serp_off = _run_alg("custom_diffusion", img, palette, "srgb", serpentine=False)
    assert not np.array_equal(serp_on, serp_off)


def test_custom_algorithms_param_specs_match_contract():
    diff = registry.get_algorithm("custom_diffusion")
    assert diff.family == "error_diffusion"
    assert [p.id for p in diff.params] == ["matrix", "serpentine", "strength"]
    assert isinstance(diff.params[0], ParamSpec)

    ordered_info = registry.get_algorithm("custom_ordered")
    assert ordered_info.family == "ordered"
    assert [p.id for p in ordered_info.params] == ["matrix", "spread", "strength"]
    assert ordered_info.params[1].default == 1.0
    assert (ordered_info.params[1].min, ordered_info.params[1].max) == (0.0, 2.0)
