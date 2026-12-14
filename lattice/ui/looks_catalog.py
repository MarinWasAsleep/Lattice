"""Look catalogue: curated signature Looks plus the user's own v3 presets.

A Look is a named preset shown in the left drawer. The curated tier is the list frozen in
``presets/looks/index.json``: exactly the looks a visitor sees first, grouped in five
families, each one pointing at a file that already exists in the repository. The user tier
lives under ``~/.config/lattice/looks`` (XDG aware) and is fully editable.

This module is deliberately Qt-free: ``lattice.ui.look_thumbnails`` owns the QImage
rendering, while the catalogue can be imported by a CLI, a test or a headless job. It reads
presets through the existing readers (``lattice.presets.load_preset``) rather than
re-implementing version handling, and it never mutates a curated entry.
"""

from __future__ import annotations

import json
import logging
import os
import re
import unicodedata
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Any

import lattice.dither  # noqa: F401  (registers every algorithm)
import lattice.effects  # noqa: F401  (registers every effect)
import lattice.renderers  # noqa: F401  (registers every cell renderer)
from lattice.palettes.builtin import builtin_names, get_builtin
from lattice.pipeline import PipelineSpec
from lattice.presets import load_preset as _load_any_preset

LOGGER = logging.getLogger(__name__)

LOOK_FAMILIES = ("all", "arcade", "print", "terminal", "tape", "broken", "mine")
CURATED_FAMILIES = ("arcade", "print", "terminal", "tape", "broken")
LOOK_MODES = ("dither", "glyph", "glitch")
MAX_SWATCHES = 5

INDEX_NAME = "index.json"
PROJECT_ROOT = Path(__file__).resolve().parents[2]
CURATED_DIR = PROJECT_ROOT / "presets" / "looks"
USER_DIR_NAME = "looks"

# Renderers that belong to the Glyph application. The set is explicit so a legacy v1/v2
# preset that carries no ``app`` field can still be classified without importing a mode.
GLYPH_RENDERERS = frozenset({"glyph_ramp", "glyph_shape", "text", "braille", "quadrant"})

_SLUG_RE = re.compile(r"[^a-z0-9]+")
_HEX_RE = re.compile(r"#[0-9a-fA-F]{6}")


@dataclass(frozen=True)
class LookEntry:
    """One Look in the catalogue: curated or user-made, ready to be shown and rendered."""

    id: str
    name: str
    family: str
    mode: str
    path: Path
    swatches: tuple[str, ...]
    aliases: tuple[str, ...]
    readonly: bool
    order: int

    def __post_init__(self) -> None:
        """Reject an entry whose family, mode or swatch count is outside the contract."""
        if self.family not in LOOK_FAMILIES:
            raise ValueError(f"unknown look family: {self.family!r}")
        if self.mode not in LOOK_MODES:
            raise ValueError(f"unknown look mode: {self.mode!r}")
        if len(self.swatches) > MAX_SWATCHES:
            raise ValueError(f"a look carries at most {MAX_SWATCHES} swatches")


def load_curated_looks(repo_root: Path | None = None) -> list[LookEntry]:
    """Read ``presets/looks/index.json`` and return its entries, in index order.

    Every path is resolved strictly under repo_root; a missing or unreadable file raises
    ``ValueError`` because the curated tier is shipped data, not user content. The
    ``swatches`` field is extracted from the preset palette (at most five colours).
    """
    root = Path(repo_root) if repo_root is not None else PROJECT_ROOT
    resolved_root = root.resolve()
    index_path = root / "presets" / "looks" / INDEX_NAME
    data = _read_json_object(index_path)
    raw_looks = data.get("looks")
    if not isinstance(raw_looks, list):
        raise ValueError(f"{index_path}: the 'looks' key must be a list")
    entries: list[LookEntry] = []
    for order, item in enumerate(raw_looks):
        if not isinstance(item, dict):
            raise ValueError(f"{index_path}: look #{order} is not an object")
        relative = item.get("path")
        if not isinstance(relative, str) or not relative:
            raise ValueError(f"{index_path}: look #{order} has no path")
        path = (resolved_root / relative).resolve()
        if not path.is_relative_to(resolved_root):
            raise ValueError(f"{index_path}: look #{order} escapes the repository: {relative}")
        if not path.is_file():
            raise ValueError(f"{index_path}: look #{order} points at a missing file: {relative}")
        name = str(item.get("name") or path.stem)
        family = str(item.get("family") or "")
        look_id = str(item.get("id") or _slugify(name))
        aliases = _string_tuple(item.get("aliases"))
        mode, spec, _ = load_look_spec(path)
        entries.append(LookEntry(
            id=look_id,
            name=name,
            family=family,
            mode=mode,
            path=path,
            swatches=_swatches_from_spec(spec),
            aliases=aliases,
            readonly=True,
            order=order,
        ))
    return entries


def user_looks_dir(directory: Path | None = None) -> Path:
    """Return the user look directory, XDG aware, without creating it.

    Passing ``directory`` returns that path unchanged: tests and callers that manage their
    own temporary tier do not have to fake the environment.
    """
    if directory is not None:
        return Path(directory).expanduser()
    config = os.environ.get("XDG_CONFIG_HOME")
    root = Path(config) if config else Path.home() / ".config"
    return root / "lattice" / USER_DIR_NAME


def load_user_looks(directory: Path | None = None) -> list[LookEntry]:
    """Read every ``*.json`` of the user tier; a corrupt file is skipped, never fatal."""
    base = user_looks_dir(directory)
    entries: list[LookEntry] = []
    for order, path in enumerate(sorted(_scan_json(base))):
        try:
            mode, spec, _ = load_look_spec(path)
            data = _read_json_object(path)
            meta = data.get("meta")
            name = str(meta.get("name") or path.stem) if isinstance(meta, dict) else path.stem
            entries.append(LookEntry(
                id=path.stem,
                name=name,
                family="mine",
                mode=mode,
                path=path.resolve(),
                swatches=_swatches_from_spec(spec),
                aliases=_string_tuple(meta.get("aliases") if isinstance(meta, dict) else None),
                readonly=False,
                order=order,
            ))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            LOGGER.warning("skipping unreadable user look %s: %s", path, exc)
    return entries


def load_all_looks(user_dir: Path | None = None) -> list[LookEntry]:
    """Return the curated tier followed by the user tier, ids made unique."""
    entries = load_curated_looks()
    seen = {entry.id for entry in entries}
    for entry in load_user_looks(user_dir):
        unique = entry.id
        suffix = 2
        while unique in seen:
            unique = f"{entry.id}_{suffix}"
            suffix += 1
        if unique != entry.id:
            entry = replace(entry, id=unique)
        entry = replace(entry, order=len(entries))
        seen.add(unique)
        entries.append(entry)
    return entries


def load_look_spec(path: Path) -> tuple[str, PipelineSpec, list[dict[str, Any]]]:
    """Load a v1, v2 or v3 preset and return (mode, spec, raw effect entries).

    The version dispatch is the existing one in ``lattice.presets.load_preset``; this
    function only adds the app classification and the raw effect section used by editors.
    """
    target = Path(path)
    data = _read_json_object(target)
    spec = _load_any_preset(target)
    mode = _mode_from_data(data, spec)
    return mode, spec, _raw_effects(data, spec)


def matches_query(entry: LookEntry, query: str) -> bool:
    """Return True when every token of query appears in name, family, mode or aliases.

    Matching folds case and accents (NFKD), so ``pico`` finds ``Pico8`` and ``seuil dur``
    finds the accent-free alias of Burnt Stencil.
    """
    tokens = [token for token in _fold(query).split() if token]
    if not tokens:
        return True
    fields = (entry.name, entry.family, entry.mode, *entry.aliases)
    haystack = " ".join(_fold(field) for field in fields)
    return all(token in haystack for token in tokens)


def save_user_look(
    name: str,
    preset_payload: dict,
    directory: Path | None = None,
    update: bool = False,
) -> LookEntry:
    """Write a user look and return its entry; a collision gets a numbered slug.

    With ``update=True`` the file whose slug matches ``name`` is overwritten. The payload is
    written to a temporary file and read back through the normal loader first, so an invalid
    document raises without destroying the previous one.
    """
    title = _title(name)
    payload = _copy_payload(preset_payload)
    meta = _meta_section(payload)
    meta["name"] = title
    meta.setdefault("created", date.today().isoformat())
    payload.setdefault("version", 3 if "app" in payload else 2)
    base = user_looks_dir(directory)
    base.mkdir(parents=True, exist_ok=True)
    slug = _safe_slug(_slugify(title))
    target = base / f"{slug}.json"
    if target.exists() and not update:
        target = _free_path(base, slug)
    return _write_user_look(target, payload)


def update_user_look(entry: LookEntry, preset_payload: dict) -> LookEntry:
    """Overwrite the writable look at ``entry.path`` in place and return it reloaded.

    The payload lands in ``entry.path`` itself, never in a homonymous file picked by
    name: updating ``foo_2.json`` can never touch ``foo.json``. The write goes through
    the same validate-then-install path as ``save_user_look``, so an invalid payload
    raises without destroying the previous document. The display name is kept, so the
    file name and the catalogue id stay stable across an update.
    """
    _require_mutable(entry)
    target = entry.path
    if target.name == INDEX_NAME:
        raise ValueError(f"{INDEX_NAME} is the curated index and is never a user look")
    payload = _copy_payload(preset_payload)
    meta = _meta_section(payload)
    meta["name"] = entry.name
    return _write_user_look(target, payload)


def rename_user_look(entry: LookEntry, new_name: str) -> LookEntry:
    """Rename a writable user look, moving its file to the new slug."""
    _require_mutable(entry)
    title = _title(new_name)
    payload = _read_json_object(entry.path)
    _meta_section(payload)["name"] = title
    base = entry.path.parent
    slug = _safe_slug(_slugify(title))
    target = base / f"{slug}.json"
    if target != entry.path and target.exists():
        target = _free_path(base, slug)
    renamed = _write_user_look(target, payload)
    if target != entry.path:
        entry.path.unlink(missing_ok=True)
    return renamed


def duplicate_user_look(entry: LookEntry, directory: Path | None = None) -> LookEntry:
    """Copy a writable user look into the user tier under a fresh name."""
    _require_mutable(entry)
    payload = _read_json_object(entry.path)
    _meta_section(payload)["name"] = f"{entry.name} Copy"
    base = user_looks_dir(directory if directory is not None else entry.path.parent)
    base.mkdir(parents=True, exist_ok=True)
    target = _free_path(base, _slugify(f"{entry.name} Copy"))
    return _write_user_look(target, payload)


def delete_user_look(entry: LookEntry) -> None:
    """Delete a writable user look; a curated entry is refused."""
    _require_mutable(entry)
    entry.path.unlink(missing_ok=True)


def _mode_from_data(data: dict[str, Any], spec: PipelineSpec) -> str:
    """Classify a preset as dither, glyph or glitch from its app or its shape."""
    app = data.get("app")
    if app in LOOK_MODES:
        return str(app)
    raw_renderer = data.get("renderer")
    if isinstance(raw_renderer, dict):
        raw_renderer = raw_renderer.get("name")
    renderer = raw_renderer if isinstance(raw_renderer, str) else spec.renderer
    if renderer in GLYPH_RENDERERS:
        return "glyph"
    if spec.algorithm_id is None and spec.palette is None:
        return "glitch"
    return "dither"


def _raw_effects(data: dict[str, Any], spec: PipelineSpec) -> list[dict[str, Any]]:
    """Return the effect section of a preset, v3 list or rebuilt from the legacy spec."""
    effects = data.get("effects")
    if isinstance(effects, list):
        return [dict(entry) for entry in effects if isinstance(entry, dict)]
    rebuilt: list[dict[str, Any]] = []
    for stage, instances in (("pre", spec.pre_effects), ("post", spec.post_effects)):
        rebuilt.extend({
            "name": instance.effect_id,
            "params": dict(instance.params),
            "enabled": instance.enabled,
            "stage": stage,
            "mask": None,
        } for instance in instances)
    return rebuilt


def _swatches_from_spec(spec: PipelineSpec) -> tuple[str, ...]:
    """Return up to five palette swatches, declared colours first, builtin palette second."""
    palette = spec.palette
    if palette is None:
        return ()
    declared = [colour for colour in palette.colors if _HEX_RE.fullmatch(colour)]
    if declared:
        return tuple(_dedupe(declared)[:MAX_SWATCHES])
    if palette.source == "builtin" and palette.name in builtin_names():
        rows = get_builtin(palette.name)
        return tuple(_row_hex(row) for row in rows[:MAX_SWATCHES])
    return ()


def _row_hex(row: Any) -> str:
    """Format one float palette row as #RRGGBB."""
    channels = [max(0, min(255, int(round(float(value) * 255.0)))) for value in row[:3]]
    return "#{:02X}{:02X}{:02X}".format(*channels)


def _dedupe(colours: list[str]) -> list[str]:
    """Return colours without repeats, first occurrence winning, uppercase hex."""
    seen: dict[str, None] = {}
    for colour in colours:
        seen.setdefault(colour.upper(), None)
    return list(seen)


def _write_user_look(target: Path, payload: dict[str, Any]) -> LookEntry:
    """Validate payload through the regular loader, then atomically install it."""
    temporary = target.with_name(f".{target.name}.tmp")
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    temporary.write_text(text, encoding="utf-8")
    try:
        mode, spec, _ = load_look_spec(temporary)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    os.replace(temporary, target)
    meta = payload.get("meta")
    name = str(meta.get("name") or target.stem) if isinstance(meta, dict) else target.stem
    return LookEntry(
        id=target.stem,
        name=name,
        family="mine",
        mode=mode,
        path=target.resolve(),
        swatches=_swatches_from_spec(spec),
        aliases=_string_tuple(meta.get("aliases") if isinstance(meta, dict) else None),
        readonly=False,
        order=0,
    )


def _require_mutable(entry: LookEntry) -> None:
    """Refuse any write on a curated, read-only entry."""
    if entry.readonly:
        raise PermissionError(f"look {entry.name!r} is curated and read-only")


def _title(name: str) -> str:
    """Return a non-empty display title with surrounding whitespace removed."""
    title = str(name).strip()
    if not title:
        raise ValueError("a look needs a non-empty name")
    return title


def _slugify(name: str) -> str:
    """Return a filesystem-safe slug: folded, lowercase, [a-z0-9_] only."""
    slug = _SLUG_RE.sub("_", _fold(name)).strip("_")
    return slug or "look"


def _fold(text: object) -> str:
    """Fold case and accents with NFKD, keeping the base letters."""
    decomposed = unicodedata.normalize("NFKD", str(text))
    return "".join(char for char in decomposed if not unicodedata.combining(char)).casefold()


def _safe_slug(slug: str) -> str:
    """Return slug, renamed when it would collide with the reserved catalogue index.

    ``index.json`` is the curated index and is excluded from the user tier by
    ``_scan_json``, so a user look must never be written under that name: a look named
    "Index" lands in ``index_2.json`` and stays visible in the catalogue.
    """
    if slug == INDEX_NAME.removesuffix(".json"):
        return f"{slug}_2"
    return slug


def _free_path(directory: Path, slug: str) -> Path:
    """Return the first unused slug_N.json path in directory, starting at slug_2."""
    candidate = directory / f"{slug}.json"
    if not candidate.exists():
        return candidate
    index = 2
    while True:
        candidate = directory / f"{slug}_{index}.json"
        if not candidate.exists():
            return candidate
        index += 1


def _meta_section(payload: dict[str, Any]) -> dict[str, Any]:
    """Return the mutable meta object of payload, creating it when absent."""
    meta = payload.setdefault("meta", {})
    if not isinstance(meta, dict):
        raise ValueError("preset meta must be an object")
    return meta


def _copy_payload(payload: dict) -> dict[str, Any]:
    """Deep-copy a JSON-serialisable payload without touching the caller's dict."""
    if not isinstance(payload, dict):
        raise ValueError("a look payload must be a JSON object")
    try:
        copied = json.loads(json.dumps(payload))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"look payload is not JSON-serialisable: {exc}") from exc
    if not isinstance(copied, dict):
        raise ValueError("a look payload must be a JSON object")
    return copied


def _scan_json(directory: Path) -> list[Path]:
    """Return the JSON files of directory, empty when it does not exist."""
    try:
        return [path for path in directory.glob("*.json")
                if path.is_file() and path.name != INDEX_NAME]
    except OSError:
        return []


def _read_json_object(path: Path) -> dict[str, Any]:
    """Read a JSON object from path, naming the file in every error."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path}: invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return data


def _string_tuple(value: object) -> tuple[str, ...]:
    """Return a tuple of strings from a list-like value, ignoring anything else."""
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(str(item) for item in value if isinstance(item, str))


__all__ = [
    "CURATED_DIR",
    "CURATED_FAMILIES",
    "GLYPH_RENDERERS",
    "LOOK_FAMILIES",
    "LOOK_MODES",
    "MAX_SWATCHES",
    "LookEntry",
    "delete_user_look",
    "duplicate_user_look",
    "load_all_looks",
    "load_curated_looks",
    "load_look_spec",
    "load_user_looks",
    "matches_query",
    "rename_user_look",
    "save_user_look",
    "update_user_look",
    "user_looks_dir",
]
