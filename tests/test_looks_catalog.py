"""Tests for the Look catalogue, the user tier and the async thumbnail engine (Lot B).

The catalogue is a deliverable: the index must point at 25 files that really exist, every
one must load through the normal preset readers, and every one must render a thumbnail that
is neither blank nor the wrong size. The 48 presets shipped before Lot B must keep loading
unchanged, the search must fold accents and reach the aliases, and the user CRUD must never
touch a curated entry. The Qt service is exercised offscreen: its work runs on a pool, so
the tests pump the event loop instead of sleeping on a fixed delay.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np  # noqa: E402
import pytest  # noqa: E402
from PySide6.QtCore import QEventLoop  # noqa: E402
from PySide6.QtGui import QImage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from lattice.pipeline import PipelineSpec  # noqa: E402
from lattice.presets import load_preset  # noqa: E402
from lattice.ui.look_thumbnails import (  # noqa: E402
    THUMB_HEIGHT,
    THUMB_WIDTH,
    LookThumbnailService,
    extract_swatches_from_rgb8,
    render_look_thumbnail_rgb8,
)
from lattice.ui.looks_catalog import (  # noqa: E402
    LOOK_FAMILIES,
    LookEntry,
    delete_user_look,
    duplicate_user_look,
    load_all_looks,
    load_curated_looks,
    load_look_spec,
    load_user_looks,
    matches_query,
    rename_user_look,
    save_user_look,
    update_user_look,
    user_looks_dir,
)

ROOT = Path(__file__).resolve().parents[1]
HEX_DIGITS = frozenset("0123456789ABCDEF")
FAMILY_COUNTS = {"arcade": 10, "print": 15, "terminal": 12, "tape": 11, "broken": 15}
EXPECTED_LOOKS = 63
BATCH2_PREFIXES = tuple(f"{n:02d}_" for n in range(11, 26))
TRANSPARENCY_PREFIXES = tuple(f"{n:02d}_" for n in range(26, 29))
P1_LOOK_PREFIXES = tuple(f"{n:02d}_" for n in range(29, 50))


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    """Return the shared offscreen QApplication."""
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        app = QApplication([])
    return app


@pytest.fixture(scope="module")
def curated() -> list[LookEntry]:
    """Return the curated catalogue, loaded once for the whole module."""
    return load_curated_looks()


def _gradient(width: int = 160, height: int = 120) -> np.ndarray:
    """Return a deterministic structured float32 image for the thumbnail tests."""
    image = np.zeros((height, width, 3), dtype=np.float32)
    image[..., 0] = np.linspace(0.0, 1.0, width, dtype=np.float32)[None, :]
    image[..., 1] = np.linspace(0.0, 1.0, height, dtype=np.float32)[:, None]
    image[..., 2] = 0.45
    image[height // 3: height // 2, width // 4: width // 2] = (0.05, 0.08, 0.22)
    image[..., 0] = np.clip(image[..., 0] + 0.25 * (image[..., 1] > 0.7), 0.0, 1.0)
    return np.ascontiguousarray(image)


def _pump(app: QApplication, predicate: Callable[[], bool], timeout: float = 15.0) -> bool:
    """Process Qt events until predicate is true or the timeout expires."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 50)
        if predicate():
            return True
        time.sleep(0.005)
    app.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 50)
    return predicate()


def _payload(name: str) -> dict:
    """Return a minimal valid v3 dither payload named after the test."""
    return {
        "version": 3,
        "app": "dither",
        "meta": {"name": name, "author": "tests", "created": "2026-12-12"},
    }


def _is_hex(colour: str) -> bool:
    """Return True for a #RRGGBB colour with uppercase hexadecimal digits."""
    return (
        isinstance(colour, str)
        and len(colour) == 7
        and colour[0] == "#"
        and all(digit in HEX_DIGITS for digit in colour[1:])
    )


def _old_preset_paths() -> list[Path]:
    """Return the 48 preset files shipped before Lot B, index and new look excluded."""
    paths: list[Path] = []
    for directory in (
        ROOT / "presets" / "looks",
        ROOT / "presets",
        ROOT / "presets" / "starter",
        ROOT / "lattice" / "modes" / "glyph" / "presets",
        ROOT / "lattice" / "modes" / "glitch" / "presets",
    ):
        for path in sorted(directory.glob("*.json")):
            if path.name == "index.json" or (
                directory == ROOT / "presets" / "looks"
                and path.name.startswith(
                    BATCH2_PREFIXES + TRANSPARENCY_PREFIXES + P1_LOOK_PREFIXES
                )
            ):
                continue
            paths.append(path)
    return paths


def test_the_index_lists_exactly_the_five_curated_families(curated: list[LookEntry]) -> None:
    assert len(curated) == EXPECTED_LOOKS
    assert [entry.order for entry in curated] == list(range(EXPECTED_LOOKS))
    counts = {family: sum(entry.family == family for entry in curated)
              for family in FAMILY_COUNTS}
    assert counts == FAMILY_COUNTS
    assert len({entry.id for entry in curated}) == EXPECTED_LOOKS
    assert {entry.family for entry in curated} <= set(LOOK_FAMILIES)
    assert all(entry.readonly for entry in curated)


def test_every_index_path_exists_and_is_inside_the_repository(curated: list[LookEntry]) -> None:
    for entry in curated:
        assert entry.path.is_file(), f"{entry.id} points at {entry.path}"
        assert entry.path.resolve().is_relative_to(ROOT)


def test_every_curated_look_loads_through_the_preset_reader(curated: list[LookEntry]) -> None:
    for entry in curated:
        mode, spec, effects = load_look_spec(entry.path)
        assert isinstance(spec, PipelineSpec)
        assert mode == entry.mode
        assert mode in {"dither", "glyph", "glitch"}
        assert isinstance(effects, list)
        assert isinstance(entry.name, str) and entry.name.strip()
        assert isinstance(entry.swatches, tuple)
        assert len(entry.swatches) <= 5
        assert all(_is_hex(colour) for colour in entry.swatches)
        assert isinstance(entry.aliases, tuple)
        load_preset(entry.path)


def test_every_curated_look_renders_a_non_blank_thumbnail(curated: list[LookEntry]) -> None:
    source = _gradient()
    for entry in curated:
        thumbnail = render_look_thumbnail_rgb8(source, entry.path)
        assert thumbnail.shape == (THUMB_HEIGHT, THUMB_WIDTH, 3), entry.id
        assert thumbnail.dtype == np.uint8
        assert float(thumbnail.std()) > 1.0, f"{entry.id} renders a flat thumbnail"
        assert len(np.unique(thumbnail.reshape(-1, 3), axis=0)) >= 2, entry.id


def test_the_48_previous_presets_still_load() -> None:
    paths = _old_preset_paths()
    assert len(paths) == 48, f"expected 48 legacy presets, found {len(paths)}"
    for path in paths:
        mode, spec, effects = load_look_spec(path)
        assert mode in {"dither", "glyph", "glitch"}, path
        assert isinstance(spec, PipelineSpec), path
        assert isinstance(effects, list), path
        load_preset(path)


def test_search_reaches_aliases_case_and_accents(curated: list[LookEntry]) -> None:
    def names(query: str) -> list[str]:
        return [entry.name for entry in curated if matches_query(entry, query)]

    assert names("riemersma") == ["Floppy Quest"]
    assert names("RIEMERSMA") == ["Floppy Quest"]
    assert names("script slayer") == ["Crimson Rite", "Acid Rite"]
    assert names("thérmique") == ["Thermal Ghost"]
    assert names("seuil dur") == ["Burnt Stencil"]
    assert names("PICO8") == ["Cartridge Candy"]
    assert names("crimson rite") == ["Crimson Rite"]
    assert len(names("arcade")) == FAMILY_COUNTS["arcade"]
    assert len(names("glitch")) == sum(entry.mode == "glitch" for entry in curated)
    assert len(names("")) == EXPECTED_LOOKS
    assert names("does-not-exist") == []


def test_user_directory_can_be_overridden(tmp_path: Path) -> None:
    assert user_looks_dir(tmp_path) == tmp_path
    assert user_looks_dir().name == "looks"


def test_user_crud_never_touches_a_curated_entry(tmp_path: Path, curated: list[LookEntry]) -> None:
    readonly = curated[0]
    with pytest.raises(PermissionError):
        delete_user_look(readonly)
    with pytest.raises(PermissionError):
        rename_user_look(readonly, "Should Not Exist")
    with pytest.raises(PermissionError):
        duplicate_user_look(readonly, directory=tmp_path)
    assert readonly.path.is_file()


def test_user_crud_round_trip(tmp_path: Path) -> None:
    first = save_user_look("Test Look", _payload("Test Look"), directory=tmp_path)
    assert first.readonly is False
    assert first.family == "mine"
    assert first.path == tmp_path / "test_look.json"
    assert first.path.is_file()

    second = save_user_look("Test Look", _payload("Test Look"), directory=tmp_path)
    assert second.path == tmp_path / "test_look_2.json"

    loaded = load_user_looks(tmp_path)
    assert [entry.path.name for entry in loaded] == ["test_look.json", "test_look_2.json"]
    assert all(entry.family == "mine" and entry.readonly is False for entry in loaded)
    assert all(entry.order == index for index, entry in enumerate(loaded))

    renamed = rename_user_look(first, "Renommé")
    assert renamed.name == "Renommé"
    assert renamed.path == tmp_path / "renomme.json"
    assert not first.path.exists()
    assert load_all_looks(tmp_path)[-1].name in {"Renommé", "Test Look"}

    copy = duplicate_user_look(renamed, directory=tmp_path)
    assert copy.path == tmp_path / "renomme_copy.json"
    assert copy.name == "Renommé Copy"
    assert copy.path.is_file()

    delete_user_look(copy)
    assert not copy.path.exists()

    updated = save_user_look("Renommé", _payload("Renommé"), tmp_path, update=True)
    assert updated.path == renamed.path
    assert {path.name for path in tmp_path.glob("*.json")} == {"renomme.json", "test_look_2.json"}


def test_user_tier_tolerates_corruption(tmp_path: Path) -> None:
    (tmp_path / "broken.json").write_text("{not json", encoding="utf-8")
    (tmp_path / "not_an_object.json").write_text("[]", encoding="utf-8")
    save_user_look("Healthy", _payload("Healthy"), directory=tmp_path)
    entries = load_user_looks(tmp_path)
    assert [entry.name for entry in entries] == ["Healthy"]
    assert load_all_looks(tmp_path)[-1].name == "Healthy"


def test_load_all_looks_keeps_curated_first(curated: list[LookEntry], tmp_path: Path) -> None:
    save_user_look("Mine", _payload("Mine"), directory=tmp_path)
    entries = load_all_looks(tmp_path)
    assert len(entries) == EXPECTED_LOOKS + 1
    assert entries[:EXPECTED_LOOKS] == curated
    assert entries[-1].family == "mine"


def test_invalid_payload_is_refused_without_leaving_a_file(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        save_user_look(
            "Bad", {"version": 99, "app": "dither"}, directory=tmp_path,
        )
    assert list(tmp_path.glob("*.json")) == []


def test_extract_swatches_returns_valid_hex_colours() -> None:
    swatches = extract_swatches_from_rgb8(_gradient())
    assert 1 <= len(swatches) <= 5
    assert len(set(swatches)) == len(swatches)
    assert all(_is_hex(colour) for colour in swatches)
    assert extract_swatches_from_rgb8(np.zeros((0, 0, 3), np.uint8)) == ()


def test_thumbnail_uses_the_default_source_when_none_is_given() -> None:
    entry = load_curated_looks()[0]
    thumbnail = render_look_thumbnail_rgb8(None, entry.path)
    assert thumbnail.shape == (THUMB_HEIGHT, THUMB_WIDTH, 3)
    assert thumbnail.dtype == np.uint8
    assert thumbnail.std() > 0


def test_thumbnail_respects_dpr_and_rejects_bad_sizes() -> None:
    entry = load_curated_looks()[0]
    thumbnail = render_look_thumbnail_rgb8(_gradient(), entry.path, dpr=1.5)
    assert thumbnail.shape == (round(THUMB_HEIGHT * 1.5), round(THUMB_WIDTH * 1.5), 3)
    with pytest.raises(ValueError):
        render_look_thumbnail_rgb8(_gradient(), entry.path, dpr=0)
    with pytest.raises(ValueError):
        render_look_thumbnail_rgb8(_gradient(), entry.path, width=0)


def test_corrupt_look_raises_cleanly(tmp_path: Path) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError):
        render_look_thumbnail_rgb8(_gradient(), broken)


def test_service_renders_caches_and_invalidates_on_new_source(
    qapp: QApplication, curated: list[LookEntry]
) -> None:
    entry = curated[0]
    service = LookThumbnailService()
    results: list[tuple] = []
    service.thumbnail_ready.connect(lambda *args: results.append(args))
    try:
        service.set_source(_gradient(), revision=1)
        service.request(entry)
        assert _pump(qapp, lambda: len(results) >= 1)

        look_id, generation, image, swatches = results[0]
        assert look_id == entry.id
        assert generation == 1
        assert isinstance(image, QImage) and not image.isNull()
        assert (image.width(), image.height()) == (THUMB_WIDTH, THUMB_HEIGHT)
        assert isinstance(swatches, tuple)

        cached = service.get_cached(entry.id)
        assert isinstance(cached, QImage) and not cached.isNull()

        service.request(entry)
        assert len(results) == 2, "a cached request must be answered without a new render"
        assert results[1][2] is results[0][2]

        service.set_source(_gradient() * 0.5, revision=2)
        assert service.get_cached(entry.id) is None
        service.request(entry)
        assert _pump(qapp, lambda: any(result[1] == 2 for result in results))
        assert results[-1][1] == 2

        service.set_source(_gradient(), revision=3, dpr=2.0)
        service.request(entry)
        assert _pump(qapp, lambda: any(result[1] == 3 for result in results))
        image = results[-1][2]
        assert (image.width(), image.height()) == (THUMB_WIDTH * 2, THUMB_HEIGHT * 2)
    finally:
        service.shutdown()


def test_service_deduplicates_an_in_flight_request(
    qapp: QApplication, curated: list[LookEntry]
) -> None:
    service = LookThumbnailService()
    results: list[tuple] = []
    service.thumbnail_ready.connect(lambda *args: results.append(args))
    try:
        service.set_source(_gradient(), revision=1)
        service.request(curated[1])
        service.request(curated[1])  # same key, still pending: must not queue twice
        assert _pump(qapp, lambda: len(results) >= 1)
        assert len(results) == 1
    finally:
        service.shutdown()


def test_service_survives_a_corrupt_look(qapp: QApplication, tmp_path: Path) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    entry = LookEntry(
        id="broken",
        name="Broken",
        family="mine",
        mode="dither",
        path=broken,
        swatches=(),
        aliases=(),
        readonly=False,
        order=0,
    )
    service = LookThumbnailService()
    ready: list[tuple] = []
    failed: list[tuple] = []
    service.thumbnail_ready.connect(lambda *args: ready.append(args))
    service.thumbnail_failed.connect(lambda *args: failed.append(args))
    try:
        service.set_source(_gradient(), revision=1)
        service.request(entry)
        assert _pump(qapp, lambda: len(failed) >= 1)
        assert ready == []
        assert failed[0][0] == "broken"
    finally:
        service.shutdown()


def test_service_shutdown_is_idempotent(qapp: QApplication, curated: list[LookEntry]) -> None:
    service = LookThumbnailService()
    service.set_source(_gradient(), revision=1)
    service.request(curated[2])
    service.clear_pending()
    service.shutdown()
    service.shutdown()
    assert service.get_cached(curated[2].id) is None


def test_the_index_is_valid_json_with_the_expected_shape() -> None:
    data = json.loads((ROOT / "presets" / "looks" / "index.json").read_text(encoding="utf-8"))
    assert data["version"] == 1
    assert data["families"] == ["arcade", "print", "terminal", "tape", "broken"]
    assert len(data["looks"]) == EXPECTED_LOOKS
    for item in data["looks"]:
        assert set(item) == {"id", "name", "family", "path", "aliases"}
        assert all(isinstance(alias, str) and alias for alias in item["aliases"])


# --- review fixes: update_user_look and the reserved index.json name -----------------


def test_update_user_look_writes_only_the_entry_own_file(tmp_path: Path) -> None:
    """Updating foo_2.json must never touch the homonymous foo.json."""
    first = save_user_look("Foo", _payload("Foo"), directory=tmp_path)
    second = save_user_look("Foo", _payload("Foo"), directory=tmp_path)
    assert first.path.name == "foo.json"
    assert second.path.name == "foo_2.json"
    original_first = first.path.read_text(encoding="utf-8")

    changed = _payload("Foo")
    changed["meta"]["description"] = "updated by the review fix"
    updated = update_user_look(second, changed)

    assert updated.path == second.path.resolve()
    assert updated.id == "foo_2"
    assert updated.name == "Foo", "an update keeps the display name and the file"
    assert "updated by the review fix" in second.path.read_text(encoding="utf-8")
    assert first.path.read_text(encoding="utf-8") == original_first, "foo.json was touched"

    reloaded = {entry.path.name: entry for entry in load_user_looks(tmp_path)}
    assert set(reloaded) == {"foo.json", "foo_2.json"}
    assert "updated by the review fix" in json.loads(
        reloaded["foo_2.json"].path.read_text(encoding="utf-8")
    )["meta"]["description"]


def test_update_user_look_refuses_a_curated_entry(curated: list[LookEntry]) -> None:
    """A curated look is read-only: update_user_look refuses it like every other write."""
    readonly = curated[0]
    before = readonly.path.read_text(encoding="utf-8")
    with pytest.raises(PermissionError):
        update_user_look(readonly, _payload("nope"))
    assert readonly.path.read_text(encoding="utf-8") == before


def test_update_user_look_refuses_an_invalid_payload_without_destroying_the_file(
    tmp_path: Path,
) -> None:
    """A payload the loader rejects leaves the previous document intact."""
    entry = save_user_look("Keep", _payload("Keep"), directory=tmp_path)
    before = entry.path.read_text(encoding="utf-8")
    with pytest.raises(ValueError):
        update_user_look(entry, {"version": 99, "app": "dither"})
    assert entry.path.read_text(encoding="utf-8") == before
    assert list(tmp_path.glob("*.json")) == [entry.path]


def test_saving_a_look_named_index_never_writes_index_json(tmp_path: Path) -> None:
    """The reserved index.json is excluded from the user tier: "Index" becomes index_2."""
    entry = save_user_look("Index", _payload("Index"), directory=tmp_path)
    assert entry.path.name == "index_2.json"
    assert not (tmp_path / "index.json").exists()
    assert [item.path.name for item in load_user_looks(tmp_path)] == ["index_2.json"]
    assert load_all_looks(tmp_path)[-1].name == "Index"

    updated = update_user_look(entry, _payload("Index"))
    assert updated.path.name == "index_2.json"
    assert not (tmp_path / "index.json").exists()

    renamed = rename_user_look(entry, "Index Again")
    assert renamed.path.name == "index_again.json"
    assert not (tmp_path / "index.json").exists()
