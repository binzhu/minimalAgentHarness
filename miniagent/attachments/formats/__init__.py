"""Format modules are discovered, not listed.

Every module in this package exports `FORMATS`, a tuple of `Format` objects.
Dropping a new module in the folder is the whole registration step — there is
no central table to edit, and no import order to get right. The detection
signatures happen to be disjoint (PDF's `%PDF-`, OOXML's zip header plus member
names, OLE2's compound header, each image's own magic), so discovery order
cannot shadow one format with another. A future format that *does* share
bytes with another would claim them with a longer-read `detect`, which is a
detail of that format, not of this loop.
"""

from __future__ import annotations

import importlib
import pkgutil

from ..protocol import Format


def discover() -> tuple[Format, ...]:
    found: list[Format] = []
    for info in pkgutil.iter_modules(__path__):
        if info.name.startswith("_"):
            continue
        module = importlib.import_module(f"{__name__}.{info.name}")
        found.extend(getattr(module, "FORMATS", ()))
    return tuple(found)


FORMATS = discover()

__all__ = ["FORMATS", "discover"]
