"""Parser for SCIP symbol strings.

A SCIP symbol looks like:

    scip-python python order-service 2.1.0 `order_service.errors`/AppError#__init__().(message)
    └── scheme ┘ └ mgr ┘ └── package ──┘ └ ver ┘ └──────────── descriptors ───────────────┘

The descriptor suffixes encode the containment hierarchy:

    name/   namespace (module/package)
    name#   type (class/interface/struct)
    name.   term (field/variable/constant)
    name(). method
    (name)  parameter
    [name]  type-parameter
    name:   meta

Reference: https://github.com/sourcegraph/scip/blob/main/scip.proto
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Descriptor:
    name: str
    kind: str   # namespace | type | term | method | parameter | type-parameter | meta
    raw: str    # exact source substring, so the symbol can be re-assembled losslessly


@dataclass
class ParsedSymbol:
    raw: str
    is_local: bool
    package_prefix: str          # "scheme mgr pkg ver " (trailing space) or "" for locals
    scheme: str
    manager: str
    package: str
    version: str
    descriptors: list[Descriptor]


# Map descriptor kind -> a coarse node kind for display.
KIND_FROM_DESCRIPTOR = {
    "namespace": "MODULE",
    "type": "CLASS",
    "term": "VARIABLE",
    "method": "METHOD",
    "parameter": "PARAMETER",
    "type-parameter": "TYPE_PARAMETER",
    "meta": "META",
}

_STOP = set("/#.():[]`")


def _read_name(s: str, i: int) -> tuple[str, int]:
    """Read a (possibly backtick-escaped) name starting at i. Returns (name, next_i)."""
    if i < len(s) and s[i] == "`":
        j = i + 1
        buf = []
        while j < len(s):
            if s[j] == "`":
                if j + 1 < len(s) and s[j + 1] == "`":  # escaped backtick
                    buf.append("`")
                    j += 2
                    continue
                break
            buf.append(s[j])
            j += 1
        return "".join(buf), j + 1  # skip closing backtick
    j = i
    while j < len(s) and s[j] not in _STOP:
        j += 1
    return s[i:j], j


def parse_descriptors(desc: str) -> list[Descriptor]:
    comps: list[Descriptor] = []
    i = 0
    n = len(desc)
    while i < n:
        start = i
        c = desc[i]
        if c == "(":  # parameter
            j = desc.find(")", i)
            if j == -1:
                break
            comps.append(Descriptor(desc[i + 1 : j], "parameter", desc[start : j + 1]))
            i = j + 1
            continue
        if c == "[":  # type-parameter
            j = desc.find("]", i)
            if j == -1:
                break
            comps.append(Descriptor(desc[i + 1 : j], "type-parameter", desc[start : j + 1]))
            i = j + 1
            continue

        name, i = _read_name(desc, i)
        if i < n and desc[i] == "(":  # method: name() then .
            k = desc.find(")", i)
            if k == -1:
                break
            i = k + 1
            if i < n and desc[i] == ".":
                i += 1
            comps.append(Descriptor(name, "method", desc[start:i]))
        elif i < n and desc[i] == "/":
            i += 1
            comps.append(Descriptor(name, "namespace", desc[start:i]))
        elif i < n and desc[i] == "#":
            i += 1
            comps.append(Descriptor(name, "type", desc[start:i]))
        elif i < n and desc[i] == ":":
            i += 1
            comps.append(Descriptor(name, "meta", desc[start:i]))
        elif i < n and desc[i] == ".":
            i += 1
            comps.append(Descriptor(name, "term", desc[start:i]))
        else:
            comps.append(Descriptor(name, "term", desc[start:i] or name))
    return comps


def parse_symbol(symbol: str) -> ParsedSymbol:
    if symbol.startswith("local "):
        return ParsedSymbol(symbol, True, "", "local", "", "", "", parse_descriptors(symbol[len("local ") :]))
    parts = symbol.split(" ", 4)
    if len(parts) < 5:
        # Unrecognized shape; treat whole thing as descriptors.
        return ParsedSymbol(symbol, False, "", "", "", "", "", parse_descriptors(symbol))
    scheme, manager, package, version, desc = parts
    prefix = f"{scheme} {manager} {package} {version} "
    return ParsedSymbol(
        symbol, False, prefix, scheme, manager, package, version, parse_descriptors(desc)
    )


def parent_symbol(symbol: str) -> str | None:
    """Return the SCIP symbol of the immediate container, or None if top-level."""
    p = parse_symbol(symbol)
    if len(p.descriptors) <= 1:
        return None
    # Skip a trailing meta descriptor like `__init__:` so e.g. a module's
    # `__init__:` self-marker doesn't become its own parent level.
    descs = p.descriptors
    parent_descs = descs[:-1]
    if not parent_descs:
        return None
    return p.package_prefix + "".join(d.raw for d in parent_descs)


def display_name(symbol: str) -> str:
    p = parse_symbol(symbol)
    if not p.descriptors:
        return symbol
    last = p.descriptors[-1]
    return last.name or symbol


def leaf_kind(symbol: str) -> str:
    p = parse_symbol(symbol)
    if not p.descriptors:
        return "UNKNOWN"
    return KIND_FROM_DESCRIPTOR.get(p.descriptors[-1].kind, "UNKNOWN")
