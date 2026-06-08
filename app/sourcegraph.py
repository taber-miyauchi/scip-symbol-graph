"""Build a symbol graph from Sourcegraph + SCIP precise code intelligence.

Phase 1 (no heuristics):
  - Nodes: symbols from a `type:symbol` search, enriched with their SCIP symbol
    string via `codeGraphData.occurrences` (fetched once per file).
  - CONTAINS edges: derived purely from SCIP symbol descriptors (module -> class
    -> method -> field). No extra API calls.
  - EXTENDS / IMPLEMENTS edges: from `usagesForSymbol` SUPER / IMPLEMENTATION
    usage kinds (precise, class-like nodes only).
  - Dead-code status: a cheap `lsif.references(first: 1)` probe per symbol.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
from typing import Any

import httpx
from dotenv import load_dotenv

from . import scip

load_dotenv()

SG_URL = os.environ.get("SG_URL", "").rstrip("/")
SG_TOKEN = os.environ.get("SG_TOKEN", "")
CONCURRENCY = int(os.environ.get("SG_CONCURRENCY", "10") or "10")
MAX_SYMBOLS = int(os.environ.get("SG_MAX_SYMBOLS", "1500") or "1500")

CLASS_LIKE = {"CLASS", "INTERFACE", "STRUCT", "TRAIT", "ENUM"}


class ConfigError(RuntimeError):
    pass


class SourcegraphError(RuntimeError):
    pass


def _endpoint() -> str:
    if not SG_URL or not SG_TOKEN:
        raise ConfigError("SG_URL and SG_TOKEN must be set in the environment.")
    return SG_URL + "/.api/graphql"


def _hid(prefix: str, key: str) -> str:
    return prefix + ":" + hashlib.sha1(key.encode()).hexdigest()[:12]


def ensure_symbol_query(query: str) -> str:
    q = query.strip()
    if "type:symbol" not in q.lower():
        q = f"{q} type:symbol".strip()
    if "count:" not in q.lower():
        q = f"{q} count:all".strip()
    return q


# --------------------------------------------------------------------------- #
# GraphQL                                                                      #
# --------------------------------------------------------------------------- #

SEARCH_GQL = """
query($query: String!) {
  search(query: $query, version: V3) {
    results {
      matchCount
      limitHit
      results {
        __typename
        ... on FileMatch {
          symbols {
            name
            kind
            language
            location {
              resource { path commit { oid } repository { name } }
              range { start { line character } end { line character } }
            }
          }
        }
      }
    }
  }
}
"""

OCCURRENCES_GQL = """
query($repo: String!, $rev: String!, $path: String!) {
  repository(name: $repo) {
    commit(rev: $rev) {
      blob(path: $path) {
        codeGraphData(filter: {provenance: {equals: PRECISE}}) {
          provenance
          occurrences {
            nodes {
              symbol
              roles
              range { start { line character } end { line character } }
            }
          }
        }
      }
    }
  }
}
"""

USAGES_GQL = """
query($repo: String!, $rev: String!, $path: String!, $s: PositionInput!, $e: PositionInput!, $first: Int!) {
  usagesForSymbol(range: {repository: $repo, revision: $rev, path: $path, start: $s, end: $e}, first: $first) {
    nodes {
      symbol { name }
      usageKind
    }
    pageInfo { hasNextPage }
  }
}
"""

REFERENCES_PROBE_GQL = """
query($repo: String!, $rev: String!, $path: String!, $line: Int!, $character: Int!) {
  repository(name: $repo) {
    commit(rev: $rev) {
      blob(path: $path) {
        lsif {
          references(line: $line, character: $character, first: 1) {
            nodes { resource { path } }
            pageInfo { hasNextPage }
          }
        }
      }
    }
  }
}
"""


async def _graphql(client: httpx.AsyncClient, query: str, variables: dict) -> dict:
    resp = await client.post(
        _endpoint(),
        json={"query": query, "variables": variables},
        headers={"Authorization": f"token {SG_TOKEN}"},
    )
    resp.raise_for_status()
    payload = resp.json()
    if payload.get("errors") and not payload.get("data"):
        raise SourcegraphError("; ".join(e.get("message", str(e)) for e in payload["errors"]))
    return payload.get("data") or {}


# --------------------------------------------------------------------------- #
# Steps                                                                        #
# --------------------------------------------------------------------------- #

async def _search(client: httpx.AsyncClient, query: str) -> tuple[list[dict], bool]:
    data = await _graphql(client, SEARCH_GQL, {"query": query})
    results = (((data.get("search") or {}).get("results")) or {})
    limit_hit = bool(results.get("limitHit"))
    out, seen = [], set()
    for m in results.get("results") or []:
        if m.get("__typename") != "FileMatch":
            continue
        for s in m.get("symbols") or []:
            loc = s.get("location") or {}
            res = loc.get("resource") or {}
            rng = loc.get("range") or {}
            start = rng.get("start") or {}
            repo = (res.get("repository") or {}).get("name")
            oid = (res.get("commit") or {}).get("oid")
            path = res.get("path")
            if None in (repo, oid, path, start.get("line"), start.get("character")):
                continue
            key = (repo, oid, path, start["line"], start["character"], s.get("name"))
            if key in seen:
                continue
            seen.add(key)
            out.append({
                "name": s.get("name"),
                "kind": s.get("kind"),
                "language": s.get("language"),
                "repo": repo, "rev": oid, "path": path,
                "line": start["line"], "character": start["character"],
            })
    return out, limit_hit


async def _occurrences(client: httpx.AsyncClient, repo: str, rev: str, path: str) -> dict:
    """Return {(line, character): {"symbol":..., "range":...}} for DEFINITION occurrences."""
    try:
        data = await _graphql(client, OCCURRENCES_GQL, {"repo": repo, "rev": rev, "path": path})
    except (SourcegraphError, httpx.HTTPError):
        return {}
    cgd = (((data.get("repository") or {}).get("commit") or {}).get("blob") or {}).get("codeGraphData") or []
    index: dict[tuple, dict] = {}
    for entry in cgd:
        for occ in ((entry.get("occurrences") or {}).get("nodes")) or []:
            if "DEFINITION" not in (occ.get("roles") or []):
                continue
            start = (occ.get("range") or {}).get("start") or {}
            if "line" not in start:
                continue
            index[(start["line"], start["character"])] = {
                "symbol": occ.get("symbol"),
                "range": occ.get("range"),
            }
    return index


async def _usages(client: httpx.AsyncClient, node: dict) -> list[dict]:
    rng = node.get("scip_range")
    if not rng:
        return []
    try:
        data = await _graphql(client, USAGES_GQL, {
            "repo": node["repo"], "rev": node["rev"], "path": node["path"],
            "s": rng["start"], "e": rng["end"], "first": 200,
        })
    except (SourcegraphError, httpx.HTTPError):
        return []
    return ((data.get("usagesForSymbol") or {}).get("nodes")) or []


async def _dead_probe(client: httpx.AsyncClient, node: dict) -> str:
    try:
        data = await _graphql(client, REFERENCES_PROBE_GQL, {
            "repo": node["repo"], "rev": node["rev"], "path": node["path"],
            "line": node["line"], "character": node["character"],
        })
    except (SourcegraphError, httpx.HTTPError):
        return "unknown"
    lsif = (((data.get("repository") or {}).get("commit") or {}).get("blob") or {}).get("lsif")
    if not lsif:
        return "unknown"
    refs = lsif.get("references") or {}
    nodes = refs.get("nodes") or []
    more = bool((refs.get("pageInfo") or {}).get("hasNextPage"))
    return "used" if (nodes or more) else "dead"


# --------------------------------------------------------------------------- #
# Orchestration                                                                #
# --------------------------------------------------------------------------- #

async def build_graph(query: str) -> dict[str, Any]:
    effective = ensure_symbol_query(query)
    warnings: list[str] = []

    async with httpx.AsyncClient(timeout=90.0) as client:
        symbols, limit_hit = await _search(client, effective)
        if limit_hit:
            warnings.append("Search result limit hit; some symbols may be missing.")
        truncated = len(symbols) > MAX_SYMBOLS
        if truncated:
            warnings.append(f"Capped at {MAX_SYMBOLS} symbols (found {len(symbols)}).")
            symbols = symbols[:MAX_SYMBOLS]

        sem = asyncio.Semaphore(CONCURRENCY)

        # 1) occurrences per unique file
        files = sorted({(s["repo"], s["rev"], s["path"]) for s in symbols})

        async def occ_for(f):
            async with sem:
                return f, await _occurrences(client, *f)

        occ_index = {f: idx for f, idx in await asyncio.gather(*(occ_for(f) for f in files))}

        # 2) build primary nodes, enriching with SCIP symbol + exact range
        nodes: dict[str, dict] = {}
        node_by_symbol: dict[str, str] = {}
        precise_count = 0

        for s in symbols:
            fidx = occ_index.get((s["repo"], s["rev"], s["path"]), {})
            match = fidx.get((s["line"], s["character"]))
            scip_symbol = match["symbol"] if match else None
            if scip_symbol:
                nid = _hid("scip", scip_symbol)
                precise_count += 1
            else:
                nid = _hid("loc", f"{s['repo']}\0{s['rev']}\0{s['path']}\0{s['line']}\0{s['character']}\0{s['name']}")
            node = {
                "id": nid, "label": s["name"], "kind": s["kind"], "language": s.get("language"),
                "scip_symbol": scip_symbol, "scip_range": match["range"] if match else None,
                "repo": s["repo"], "rev": s["rev"], "path": s["path"],
                "line": s["line"], "character": s["character"],
                "synthetic": False, "external": False,
                "precision": "precise" if scip_symbol else "search_only",
                "reference_status": "unknown",
            }
            nodes.setdefault(nid, node)
            if scip_symbol:
                node_by_symbol.setdefault(scip_symbol, nid)

        # 3) CONTAINS edges from SCIP descriptors (+ synthetic ancestors)
        edges: dict[str, dict] = {}

        def add_edge(src, tgt, etype, confidence="precise"):
            if src == tgt:
                return
            eid = _hid("e", f"{etype}|{src}|{tgt}")
            edges.setdefault(eid, {"id": eid, "source": src, "target": tgt,
                                   "type": etype, "confidence": confidence})

        def ensure_synthetic(symbol: str) -> str:
            nid = node_by_symbol.get(symbol)
            if nid:
                return nid
            nid = _hid("scip", symbol)
            if nid not in nodes:
                nodes[nid] = {
                    "id": nid, "label": scip.display_name(symbol), "kind": scip.leaf_kind(symbol),
                    "scip_symbol": symbol, "scip_range": None,
                    "repo": None, "rev": None, "path": None, "line": None, "character": None,
                    "synthetic": True, "external": False, "precision": "synthetic",
                    "reference_status": "n/a",
                }
            node_by_symbol[symbol] = nid
            return nid

        for node in list(nodes.values()):
            sym = node.get("scip_symbol")
            if not sym:
                continue
            child_id = node["id"]
            parent = scip.parent_symbol(sym)
            while parent:
                parent_id = ensure_synthetic(parent)
                add_edge(parent_id, child_id, "CONTAINS")
                child_id = parent_id
                parent = scip.parent_symbol(parent)

        # 4) inheritance edges (class-like precise nodes)
        class_nodes = [n for n in nodes.values()
                       if not n["synthetic"] and n["kind"] in CLASS_LIKE and n.get("scip_range")]

        async def usages_for(n):
            async with sem:
                return n, await _usages(client, n)

        def resolve_target(target_symbol: str) -> str:
            if target_symbol in node_by_symbol:
                return node_by_symbol[target_symbol]
            tgt = _hid("scip", target_symbol)
            if tgt not in nodes:
                nodes[tgt] = {
                    "id": tgt, "label": scip.display_name(target_symbol),
                    "kind": scip.leaf_kind(target_symbol), "scip_symbol": target_symbol,
                    "scip_range": None, "repo": None, "rev": None, "path": None,
                    "line": None, "character": None, "synthetic": False, "external": True,
                    "precision": "precise", "reference_status": "n/a",
                }
            node_by_symbol[target_symbol] = tgt
            return tgt

        # usagesForSymbol semantics (direction confirmed against the live API):
        #   SUPER          -> the target is a supertype of the queried symbol  (queried EXTENDS target)
        #   IMPLEMENTATION  -> the target *implements* the queried symbol       (target IMPLEMENTS queried)
        for n, usages in await asyncio.gather(*(usages_for(n) for n in class_nodes)):
            for u in usages:
                kind = u.get("usageKind")
                if kind not in ("SUPER", "IMPLEMENTATION"):
                    continue
                target_symbol = (u.get("symbol") or {}).get("name")
                if not target_symbol or target_symbol == n["scip_symbol"]:
                    continue
                tgt = resolve_target(target_symbol)
                if kind == "SUPER":
                    add_edge(n["id"], tgt, "EXTENDS")
                else:
                    add_edge(tgt, n["id"], "IMPLEMENTS")

        # Drop IMPLEMENTS edges that duplicate an EXTENDS between the same pair
        # (e.g. Python subclassing surfaces as both SUPER and IMPLEMENTATION).
        extends_pairs = {frozenset((e["source"], e["target"]))
                         for e in edges.values() if e["type"] == "EXTENDS"}
        for eid in [eid for eid, e in edges.items()
                    if e["type"] == "IMPLEMENTS"
                    and frozenset((e["source"], e["target"])) in extends_pairs]:
            del edges[eid]

        # 5) dead-code probe for real (non-synthetic, non-external) nodes
        probe_nodes = [n for n in nodes.values() if not n["synthetic"] and not n["external"]]

        async def probe(n):
            async with sem:
                n["reference_status"] = await _dead_probe(client, n)

        await asyncio.gather(*(probe(n) for n in probe_nodes))

    node_list = list(nodes.values())
    dead = sum(1 for n in node_list if n["reference_status"] == "dead")
    return {
        "query": query,
        "effective_query": effective,
        "stats": {
            "symbols_found": len(symbols),
            "node_count": len(node_list),
            "edge_count": len(edges),
            "precise_nodes": precise_count,
            "dead_nodes": dead,
            "file_count": len(files),
            "warnings": warnings,
            "truncated": truncated,
        },
        "nodes": node_list,
        "edges": list(edges.values()),
    }
