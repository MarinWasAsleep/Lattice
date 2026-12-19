"""Discovery and resilient loading of third-party Lattice plugins via entry points.

Plugin discovery is strictly opt-in: importing Lattice or its registries never
loads third-party plugins automatically. Callers such as the CLI or GUI invoke
``discover_plugins()`` (or ``lattice.registry.load_plugins()``) explicitly at
startup when external plugin support is desired.

Supported entry point groups (declared in a plugin package's pyproject.toml):
- ``lattice.algorithms``: dithering algorithms registered via ``@register_algorithm``.
- ``lattice.effects``: image effects registered via ``@register_effect``.
- ``lattice.renderers``: cell renderers registered via ``register_renderer``.

Plugin contract:
Each entry point may reference either a module whose import registers its items
using the standard registration helpers, or a zero-argument callable such as
``my_plugin:register``. When the loaded target is callable, it is called with no
arguments. When the loaded target (or the callable's return value) is an
unregistered ``AlgorithmInfo``, ``EffectInfo`` or ``CellRenderer`` instance, it
is registered automatically in the matching registry. Returning a descriptor
whose id or name is already registered with a different target raises
``ValueError``.

Error isolation and reload semantics:
Every entry point executes inside an atomic rollback guard: if loading or
registration raises an exception, any partial registrations added to the
algorithm, effect or renderer registries by that entry point are removed before
recording a ``PluginFailure``. With ``reload=True``, the loaded-key tracking
for the requested groups is cleared and entry points are re-evaluated; returning
the exact same descriptor or callable is treated as an idempotent no-op, while
conflicting re-registrations are captured in ``report.failed``.
"""

from __future__ import annotations

import importlib.metadata
import logging
import os
import threading
from collections.abc import Iterable
from dataclasses import dataclass, field

from lattice import cell, registry
from lattice.cell import CellRenderer, register_renderer
from lattice.registry import AlgorithmInfo, EffectInfo, register_algorithm, register_effect

GROUP_ALGORITHMS = "lattice.algorithms"
GROUP_EFFECTS = "lattice.effects"
GROUP_RENDERERS = "lattice.renderers"
PLUGIN_GROUPS: tuple[str, ...] = (GROUP_ALGORITHMS, GROUP_EFFECTS, GROUP_RENDERERS)
DISABLE_ENV_VAR = "LATTICE_DISABLE_PLUGINS"

LOGGER = logging.getLogger(__name__)

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_PLUGIN_LOCK = threading.RLock()
_LOADED_KEYS: set[tuple[str, str, str]] = set()


@dataclass(frozen=True)
class PluginEntry:
    """Metadata of one discovered plugin entry point."""

    group: str
    name: str
    value: str


@dataclass(frozen=True)
class PluginFailure:
    """Error captured while loading or registering one plugin entry point."""

    group: str
    name: str
    value: str
    error: str
    exception: Exception | None = None


@dataclass
class PluginReport:
    """Summary returned by ``discover_plugins`` and ``load_plugins``."""

    loaded: list[PluginEntry] = field(default_factory=list)
    failed: list[PluginFailure] = field(default_factory=list)
    skipped: list[PluginEntry] = field(default_factory=list)
    disabled: bool = False


def _plugins_disabled() -> bool:
    """Return True when external plugin discovery is disabled by environment."""
    return os.environ.get(DISABLE_ENV_VAR, "").strip().lower() in _TRUTHY


def _normalize_groups(groups: Iterable[str] | None) -> tuple[str, ...]:
    """Validate and deduplicate the requested entry point groups."""
    if groups is None:
        return PLUGIN_GROUPS
    selected = (groups,) if isinstance(groups, str) else tuple(groups)
    for group in selected:
        if group not in PLUGIN_GROUPS:
            raise ValueError(f"unknown plugin group: {group!r}")
    return tuple(dict.fromkeys(selected))


def _register_descriptor(group: str, descriptor: object) -> None:
    """Register a returned descriptor, raising ValueError on id/name collision."""
    if descriptor is None:
        return
    if group == GROUP_ALGORITHMS and isinstance(descriptor, AlgorithmInfo):
        existing = registry._ALGORITHMS.get(descriptor.id)
        if existing is None:
            register_algorithm(
                descriptor.id, descriptor.name, descriptor.family, descriptor.params
            )(descriptor.fn)
        elif (
            existing.fn is not descriptor.fn
            or existing.name != descriptor.name
            or existing.family != descriptor.family
            or existing.params != descriptor.params
        ):
            raise ValueError(f"duplicate algorithm id: {descriptor.id!r}")
    elif group == GROUP_EFFECTS and isinstance(descriptor, EffectInfo):
        existing_eff = registry._EFFECTS.get(descriptor.id)
        if existing_eff is None:
            register_effect(descriptor.id, descriptor.name, descriptor.params)(descriptor.fn)
        elif (
            existing_eff.fn is not descriptor.fn
            or existing_eff.name != descriptor.name
            or existing_eff.params != descriptor.params
        ):
            raise ValueError(f"duplicate effect id: {descriptor.id!r}")
    elif (
        group == GROUP_RENDERERS
        and not isinstance(descriptor, type)
        and isinstance(descriptor, CellRenderer)
    ):
        existing_rend = cell._RENDERERS.get(descriptor.name)
        if existing_rend is None:
            register_renderer(descriptor)
        elif existing_rend is not descriptor:
            raise ValueError(f"duplicate renderer name: {descriptor.name!r}")


def _rollback_registries(
    before_algos: set[str], before_effects: set[str], before_renderers: set[str]
) -> None:
    """Remove any registry entries added since the snapshot was taken."""
    for algo_id in set(registry._ALGORITHMS) - before_algos:
        registry._ALGORITHMS.pop(algo_id, None)
        registry._DYNAMIC_PARAMS.pop(algo_id, None)
    for effect_id in set(registry._EFFECTS) - before_effects:
        registry._EFFECTS.pop(effect_id, None)
    for renderer_name in set(cell._RENDERERS) - before_renderers:
        cell._RENDERERS.pop(renderer_name, None)


def discover_plugins(
    *, groups: Iterable[str] | None = None, reload: bool = False
) -> PluginReport:
    """Discover and load third-party Lattice plugins from Python entry points.

    Thread-safe and opt-in (never executed at import time). Idempotent by
    default: already-loaded entry points are recorded in ``report.skipped``
    unless ``reload=True``. Any exception raised while loading or registering
    a plugin rolls back its partial registrations, logs a warning and appends
    a ``PluginFailure`` to ``report.failed`` without aborting remaining plugins.
    """
    selected_groups = _normalize_groups(groups)
    if _plugins_disabled():
        return PluginReport(disabled=True)

    with _PLUGIN_LOCK:
        if reload:
            _LOADED_KEYS.difference_update(
                {key for key in _LOADED_KEYS if key[0] in selected_groups}
            )

        report = PluginReport()
        for group in selected_groups:
            for ep in importlib.metadata.entry_points(group=group):
                key = (group, ep.name, ep.value)
                entry = PluginEntry(group=group, name=ep.name, value=ep.value)
                if not reload and key in _LOADED_KEYS:
                    report.skipped.append(entry)
                    continue
                before_algos = set(registry._ALGORITHMS)
                before_effects = set(registry._EFFECTS)
                before_renderers = set(cell._RENDERERS)
                try:
                    target = ep.load()
                    result = target() if callable(target) else target
                    _register_descriptor(group, result)
                except Exception as exc:
                    _rollback_registries(before_algos, before_effects, before_renderers)
                    LOGGER.warning(
                        "Failed to load plugin %s:%s (%s): %s", group, ep.name, ep.value, exc
                    )
                    report.failed.append(
                        PluginFailure(
                            group=group,
                            name=ep.name,
                            value=ep.value,
                            error=f"{type(exc).__name__}: {exc}",
                            exception=exc,
                        )
                    )
                    continue
                _LOADED_KEYS.add(key)
                report.loaded.append(entry)
        return report


def load_plugins(
    *, groups: Iterable[str] | None = None, reload: bool = False
) -> PluginReport:
    """Alias for ``discover_plugins``."""
    return discover_plugins(groups=groups, reload=reload)


def reset_plugin_state() -> None:
    """Clear the record of already-loaded entry points (thread-safe)."""
    with _PLUGIN_LOCK:
        _LOADED_KEYS.clear()
