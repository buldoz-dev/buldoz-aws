"""Type drivers of the native AWS provider, by registry type name.

Two kinds, one interface (``Driver``): a type with a mapping file
(``buldoz_aws/mappings``) is served by the generic ``MappedDriver``
(docs/plan/m2-native-mapping.md); the others keep a hand-written driver here.
A type may not have both.
"""

from __future__ import annotations

import threading

from .base import Driver

# Hand-written drivers (a module here per family): none left since every native type
# got a mapping; kept as the escape hatch for a type a mapping cannot express.
HAND_WRITTEN: dict[str, Driver] = {}


def _drivers() -> dict[str, dict[str, Driver]]:
    from ..native import load_all  # the interpreter builds on .base: loaded on first use

    mapped: dict[str, Driver] = dict(load_all())
    both = sorted(set(HAND_WRITTEN) & set(mapped))
    if both:
        raise RuntimeError(f"types with both a mapping and a hand-written driver: {both}")
    return {"MAPPED": mapped, "DRIVERS": {**HAND_WRITTEN, **mapped}}


_loaded: dict[str, dict[str, Driver]] = {}
_lock = threading.Lock()  # the provider's warm-up thread and its first call may both load them


def __getattr__(name: str) -> dict[str, Driver]:
    """``DRIVERS`` (every type) and ``MAPPED`` (the types served by a mapping)."""
    if name not in ("DRIVERS", "MAPPED"):
        raise AttributeError(name)
    if not _loaded:
        with _lock:
            if not _loaded:
                _loaded.update(_drivers())
    return _loaded[name]
