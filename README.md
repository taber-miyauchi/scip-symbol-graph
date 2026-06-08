# scip-symbol-graph

An interactive **spider-web visualization** of code symbols and their precise
relationships, powered by the [Sourcegraph](https://sourcegraph.com) GraphQL API
and SCIP code intelligence.

Paste a Sourcegraph symbol search query, hit **Build graph**, and get an
interactive network where every class, function, method, and variable is a node,
connected by **precise** (non-heuristic) relationships:

- **CONTAINS** — module → class → method → field nesting
- **EXTENDS / IMPLEMENTS** — inheritance / interface relationships

Symbols with **0 references** (dead code) are outlined in red.

> **Phase 1 prototype.** Every edge here is precise — derived directly from SCIP
> data, no guessing. Caller→callee reference edges (which require heuristics) are
> intentionally **not** included yet; see [Roadmap](#roadmap).

## How it works

```diagram
 1. search (type:symbol)        ──▶  symbol nodes (name, kind, location)
 2. codeGraphData.occurrences   ──▶  SCIP symbol string per node (once per file)
 3. parse SCIP descriptors      ──▶  CONTAINS edges  (module⊃class⊃method⊃field)
 4. usagesForSymbol (classes)   ──▶  EXTENDS / IMPLEMENTS edges  (SUPER / IMPLEMENTATION)
 5. lsif.references(first:1)     ──▶  dead / used status per node
```

The key insight: a SCIP symbol string like
`` scip-python python order-service 2.1.0 `order_service.errors`/AppError#__init__().(message) ``
encodes the full containment hierarchy in its descriptors, so the structural
edges need **no extra API calls** — just parsing ([app/scip.py](app/scip.py)).

## Quick start

Requires Python 3.9+. Set your two env vars, then one command:

```bash
export SG_URL=https://demo.sourcegraph.com
export SG_TOKEN=your-access-token
./run.sh
```

First run sets up the venv and installs deps, then serves at
http://127.0.0.1:8010 (override with `PORT=...`). The frontend loads
Cytoscape.js from a CDN — no npm/build step.

### Configuration

| Variable         | Description                                              |
| ---------------- | -------------------------------------------------------- |
| `SG_URL`         | Sourcegraph base URL (no `/.api/graphql`).               |
| `SG_TOKEN`       | Sourcegraph access token.                                |
| `SG_CONCURRENCY` | Max concurrent GraphQL calls (default `10`).             |
| `SG_MAX_SYMBOLS` | Cap on nodes for a single graph (default `1500`).        |
| `PORT`           | Server port (default `8010`).                            |

## Example query

```
repo:^github\.com/sg-distributed-systems/order-service$ type:symbol /.*/ -lang:markdown
```

`type:symbol` and `count:all` are appended automatically if missing.

## API

`POST /api/graph` → `{ "query": "..." }` returns:

```json
{
  "query": "...",
  "effective_query": "... type:symbol count:all",
  "stats": { "node_count": 62, "edge_count": 57, "dead_nodes": 18,
             "precise_nodes": 50, "symbols_found": 50, "file_count": 9,
             "warnings": [], "truncated": false },
  "nodes": [ { "id": "scip:...", "label": "AppError", "kind": "CLASS",
               "scip_symbol": "...", "repo": "...", "path": "...", "line": 12,
               "synthetic": false, "external": false, "precision": "precise",
               "reference_status": "used" } ],
  "edges": [ { "id": "e:...", "source": "...", "target": "...",
               "type": "CONTAINS", "confidence": "precise" } ]
}
```

## Notes & caveats

- Requires **precise SCIP indexes** on the target repos. Nodes without SCIP data
  fall back to `precision: "search_only"` (no containment edges).
- Inheritance edges use the experimental `usagesForSymbol` API; reference
  counting uses the legacy `lsif.references` API (it paginates correctly
  cross-repo, unlike `usagesForSymbol` for high-volume symbols).
- Language built-ins / stdlib symbols generally won't resolve precisely.
- `codeGraphData` and `usagesForSymbol` are **experimental** Sourcegraph APIs.

## Roadmap

- **Phase 2 (heuristic):** caller → callee `REFERENCES` edges, by attributing
  each reference location to its nearest enclosing definition. Marked as
  `confidence: "heuristic"` and toggleable, since there is no API field that
  returns the enclosing symbol of a reference.
