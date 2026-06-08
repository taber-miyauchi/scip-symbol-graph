"""FastAPI app: serves the SPA and the graph-building endpoint."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from . import sourcegraph

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

app = FastAPI(title="scip-symbol-graph")


class GraphRequest(BaseModel):
    query: str


@app.post("/api/graph")
async def graph(req: GraphRequest):
    query = (req.query or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="Query must not be empty.")
    try:
        return await sourcegraph.build_graph(query)
    except sourcegraph.ConfigError as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    except sourcegraph.SourcegraphError as exc:
        raise HTTPException(status_code=502, detail=f"Sourcegraph error: {exc}")


@app.get("/api/config")
async def config():
    return {"sg_url": sourcegraph.SG_URL}


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")
