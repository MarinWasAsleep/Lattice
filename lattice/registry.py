"""Registries of dithering algorithms and image effects."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

import numpy as np

from lattice.types import Image, Indices, Palette, ParamSpec

if TYPE_CHECKING:
    from lattice.plugins import PluginReport

LOGGER = logging.getLogger(__name__)

AlgorithmFn = Callable[[Image, Palette, dict], Indices]
EffectFn = Callable[[Image, dict, np.random.Generator], Image]

Family = Literal["error_diffusion", "ordered", "halftone", "other"]
_FAMILY_ORDER: dict[str, int] = {"error_diffusion": 0, "ordered": 1, "halftone": 2, "other": 3}


@dataclass(frozen=True)
class AlgorithmInfo:
    """Registration record of one dithering algorithm."""

    id: str
    name: str
    family: Family
    params: tuple[ParamSpec, ...]
    fn: AlgorithmFn


@dataclass(frozen=True)
class EffectInfo:
    """Registration record of one image effect."""

    id: str
    name: str
    params: tuple[ParamSpec, ...]
    fn: EffectFn
    # Values applied when the user adds the effect from the UI: visible at once, unlike the
    # registry defaults, which stay neutral so a preset that omits a key keeps its look.
    starter: Mapping[str, object] = field(default_factory=dict)


_ALGORITHMS: dict[str, AlgorithmInfo] = {}
_EFFECTS: dict[str, EffectInfo] = {}
_DYNAMIC_PARAMS: dict[str, Callable[[], tuple[ParamSpec, ...]]] = {}
_CHOICE_VALIDATORS: dict[tuple[str, str, object], Callable[[object], bool]] = {}


def register_dynamic_params(
    algorithm_id: str, provider: Callable[[], tuple[ParamSpec, ...]]
) -> None:
    """Attach a dynamic parameter provider to a registered algorithm id."""
    _DYNAMIC_PARAMS[algorithm_id] = provider


def register_choice_validator(
    spec_id: str,
    label: str,
    default: object,
    validator: Callable[[object], bool],
) -> None:
    """Register an extra validator for a choice ParamSpec (e.g. file paths)."""
    _CHOICE_VALIDATORS[(spec_id, label, default)] = validator


def _materialize_algorithm(info: AlgorithmInfo) -> AlgorithmInfo:
    """Return info with fresh dynamic parameters when a provider is registered."""
    provider = _DYNAMIC_PARAMS.get(info.id)
    if provider is None:
        return info
    try:
        params = tuple(provider())
    except Exception as exc:
        LOGGER.warning("Failed to refresh dynamic parameters for %s: %s", info.id, exc)
        return info
    return AlgorithmInfo(info.id, info.name, info.family, params, info.fn)


def register_algorithm(
    id: str, name: str, family: str, params: tuple[ParamSpec, ...] = ()
) -> Callable[[AlgorithmFn], AlgorithmFn]:
    """Return a decorator that registers an algorithm under id."""
    if family not in _FAMILY_ORDER:
        raise ValueError(f"unknown family: {family!r}")

    def decorator(fn: AlgorithmFn) -> AlgorithmFn:
        if id in _ALGORITHMS:
            raise ValueError(f"duplicate algorithm id: {id!r}")
        _ALGORITHMS[id] = AlgorithmInfo(id, name, family, tuple(params), fn)
        return fn

    return decorator


def register_effect(
    id: str, name: str, params: tuple[ParamSpec, ...] = (),
    starter: Mapping[str, object] | None = None,
) -> Callable[[EffectFn], EffectFn]:
    """Return a decorator that registers an effect under id."""

    def decorator(fn: EffectFn) -> EffectFn:
        if id in _EFFECTS:
            raise ValueError(f"duplicate effect id: {id!r}")
        _EFFECTS[id] = EffectInfo(id, name, tuple(params), fn, dict(starter or {}))
        return fn

    return decorator


def get_algorithm(id: str) -> AlgorithmInfo:
    """Return the algorithm registered under id, or raise KeyError."""
    return _materialize_algorithm(_ALGORITHMS[id])


def list_algorithms() -> list[AlgorithmInfo]:
    """Return every registered algorithm, sorted by family then name."""
    return sorted(
        (_materialize_algorithm(info) for info in _ALGORITHMS.values()),
        key=lambda info: (_FAMILY_ORDER[info.family], info.name),
    )


def get_effect(id: str) -> EffectInfo:
    """Return the effect registered under id, or raise KeyError."""
    return _EFFECTS[id]


def list_effects() -> list[EffectInfo]:
    """Return every registered effect, sorted by name."""
    return sorted(_EFFECTS.values(), key=lambda info: info.name)


def _split_choice(value: str) -> tuple[str, ...]:
    """Split a composed choice ("rotate+scale") into its names, dropping empties."""
    return tuple(part for part in value.replace(",", "+").split("+") if part)


_OPS: dict[str, Callable[[object, object], bool]] = {
    "==": lambda a, b: a == b,
    "!=": lambda a, b: a != b,
    ">": lambda a, b: a > b,
    ">=": lambda a, b: a >= b,
    "<": lambda a, b: a < b,
    "<=": lambda a, b: a <= b,
    "in": lambda a, b: a in b,
    "not in": lambda a, b: a not in b,
}


def param_active(spec: ParamSpec, params: Mapping[str, object]) -> bool:
    """Return True when every active_when condition of spec holds on the resolved params."""
    return all(_OPS[op](params[key], value) for key, op, value in spec.active_when)


def filter_known_params(effect_id: str, params: Mapping[str, object]) -> dict:
    """Return params without the keys the effect no longer declares.

    A preset saved before a parameter was removed (crt.seed) must still render: the file is
    data, not code, so an unknown key is dropped rather than raising. An effect that is not
    registered at all is left untouched, so a preset for a missing plugin keeps its keys.
    """
    try:
        info = get_effect(effect_id)
    except KeyError:
        return dict(params)
    known = {spec.id for spec in info.params}
    dropped = sorted(key for key in params if key not in known)
    if dropped:
        LOGGER.debug("dropping parameters %s no longer declared by %r", dropped, effect_id)
    return {key: value for key, value in params.items() if key in known}


def starter_params(effect_id: str) -> dict:
    """Return the params to give an effect the user adds from the UI (visible at once)."""
    return dict(get_effect(effect_id).starter)


def resolve_params(specs: tuple[ParamSpec, ...], given: dict, *,
                   strict: bool = True) -> dict:
    """Fill defaults, clamp numbers to their bounds, cast ints and validate choices.

    strict rejects a key the specs do not declare, which catches typos in code. A saved
    preset may name a parameter that a later version removed (crt.seed): callers that
    read data from disk pass strict=False to drop it instead of failing the render.
    """
    known = {spec.id for spec in specs}
    if not strict:
        dropped = sorted(key for key in given if key not in known)
        if dropped:
            LOGGER.debug("dropping parameters no longer declared: %s", ", ".join(dropped))
            given = {key: value for key, value in given.items() if key in known}
    for key in given:
        if key not in known:
            raise ValueError(f"unknown parameter: {key!r}")
    resolved: dict = {}
    for spec in specs:
        value = given.get(spec.id, spec.default)
        if spec.kind == "float":
            number = float(value)
            if spec.min is not None:
                number = max(spec.min, number)
            if spec.max is not None:
                number = min(spec.max, number)
            resolved[spec.id] = number
        elif spec.kind == "int":
            integer = int(round(float(value)))
            if spec.min is not None:
                integer = max(int(spec.min), integer)
            if spec.max is not None:
                integer = min(int(spec.max), integer)
            resolved[spec.id] = integer
        elif spec.kind == "bool":
            resolved[spec.id] = bool(value)
        elif spec.kind == "choice":
            if value not in spec.choices:
                joined = (
                    isinstance(value, str)
                    and spec.composable
                    and all(part in spec.choices for part in _split_choice(value))
                )
                validator = _CHOICE_VALIDATORS.get((spec.id, spec.label, spec.default))
                custom_ok = validator is not None and bool(validator(value))
                if not joined and not custom_ok:
                    raise ValueError(f"invalid choice for {spec.id!r}: {value!r}")
                if custom_ok and not isinstance(value, str):
                    value = str(value)
            resolved[spec.id] = value
        else:
            raise ValueError(f"unknown parameter kind: {spec.kind!r}")
    return resolved


def load_plugins(
    *, groups: Iterable[str] | None = None, reload: bool = False
) -> PluginReport:
    """Discover and load third-party Lattice plugins via Python entry points."""
    from lattice.plugins import discover_plugins

    return discover_plugins(groups=groups, reload=reload)
