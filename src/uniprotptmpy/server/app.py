"""FastAPI app exposing the uniprotptmpy database as REST and MCP."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.routing import APIRoute
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import Field

import uniprotptmpy
from uniprotptmpy._mass import parse_site
from uniprotptmpy.errors import UniprotPtmError
from uniprotptmpy.server.dashboard import dashboard_entries
from uniprotptmpy.server.models import (
    EntryListResponse,
    HealthResponse,
    MassMatch,
    PtmEntry,
    PtmSummary,
    SearchMassResponse,
    SearchResponse,
    SiteResponse,
    UnprocessableResponse,
    to_mass_match,
    to_ptm_entry,
    to_ptm_summary,
)

_db = uniprotptmpy.load()
_PACKAGE = "uniprotptmpy"


# Render dashboard payload once at import time.
_DATA_JSON = json.dumps(dashboard_entries(_db), separators=(",", ":")).encode()


# Locate the static dashboard. On Vercel the function bundle includes ``docs/``
# (see vercel.json includeFiles); locally it lives at the repo root.
def _load_dashboard_html() -> str | None:
    for candidate in (
        Path.cwd() / "docs" / "index.html",
        Path(__file__).resolve().parents[3] / "docs" / "index.html",
    ):
        try:
            if candidate.is_file():
                return candidate.read_text(encoding="utf-8")
        except OSError:
            continue
    return None


_DASHBOARD_HTML = _load_dashboard_html()


# ---------------------------------------------------------------------------
# MCP server (mounted at /, exposes its own /mcp route)
# ---------------------------------------------------------------------------


class _StrictArgumentsMCPServer(MCPServer):
    """An ``MCPServer`` whose tools reject an argument they do not declare.

    The SDK's argument model ignores extra keys and offers no setting to forbid them, so a
    caller sending ``{"delta": 79.966, "tolerance": 10, "unit": "ppm"}`` got a 10 Da search
    and no hint. This is the same rule the REST routes apply to query parameters. The
    accepted names are read from the tool's own advertised ``inputSchema``, so a tool added
    later is covered without touching this class.
    """

    async def call_tool(self, name: str, arguments: dict[str, Any], context: Any = None) -> Any:
        tool = next((t for t in await self.list_tools() if t.name == name), None)
        if tool is not None:
            accepted = set(tool.input_schema.get("properties", {}))
            unknown = sorted(set(arguments) - accepted)
            if unknown:
                names = ", ".join(repr(n) for n in unknown)
                allowed = ", ".join(sorted(accepted)) if accepted else "no arguments"
                raise ToolError(f"unknown argument{'s' if len(unknown) > 1 else ''} {names}; {name} accepts: {allowed}")
        return await super().call_tool(name, arguments, context)


def _build_mcp() -> MCPServer:
    mcp = _StrictArgumentsMCPServer(
        _PACKAGE,
        instructions="Query the UniProt PTM controlled vocabulary.",
    )

    @mcp.tool()
    def get_by_id(id: str) -> PtmEntry | None:
        """Look up a PTM by accession. Accepts ``"PTM-0450"`` or bare ``"0450"``."""
        entry = _db.get_by_id(id)
        return to_ptm_entry(entry) if entry else None

    @mcp.tool()
    def get_by_name(name: str) -> PtmEntry | None:
        """Look up a PTM by exact name (case-insensitive)."""
        entry = _db.get_by_name(name)
        return to_ptm_entry(entry) if entry else None

    @mcp.tool()
    def search(
        query: Annotated[str, Field(min_length=1)], limit: Annotated[int, Field(ge=1, le=500)] = 25
    ) -> list[PtmSummary]:
        """Free-text search over name, ID, target, and keywords.

        ``query`` must be non-empty. Returns up to ``limit`` (1-500) lightweight
        summaries.  Call ``get_by_id`` on any returned ``id`` to fetch the full entry.
        """
        return [to_ptm_summary(e) for e in _db.search(query)[:limit]]

    @mcp.tool()
    def search_mass(
        delta: float,
        tolerance: Annotated[float, Field(ge=0)] = 0.01,
        site: str | None = None,
        position: str | None = None,
        limit: Annotated[int, Field(ge=1, le=500)] = 25,
    ) -> list[MassMatch]:
        """Find PTMs by monoisotopic delta mass, closest first.

        Returns up to ``limit`` (1-500) entries whose monoisotopic mass is within ``tolerance``
        Da (default 0.01, >= 0) of ``delta``, each a lightweight summary plus ``error``, the
        signed difference ``delta - mass`` in Da. ``site`` narrows to residue letters (``"S"``,
        ``"STY"`` for any of them) or ``"N-term"``/``"C-term"``; ``position`` is one of
        ``"anywhere"``, ``"peptide n-term"``, ``"peptide c-term"``, ``"protein n-term"``,
        ``"protein c-term"``. An unknown site or position is an error naming the bad value.
        """
        try:
            hits = _db.search_mass(delta, tolerance=tolerance, site=site, position=position)
        except UniprotPtmError as exc:
            # Without ToolError the SDK reports a crash, and the model is told only
            # "Error executing tool search_mass" with no way to correct the call.
            raise ToolError(str(exc)) from exc
        return [to_mass_match(e, err) for e, err in hits[:limit]]

    return mcp


# Module-level instance for inspection / re-export.
mcp = _build_mcp()


# ---------------------------------------------------------------------------
# REST API
# ---------------------------------------------------------------------------


# Vercel doesn't fire ASGI lifespan events, and StreamableHTTPSessionManager.run()
# can only be called once per instance, so we build a fresh MCPServer per request.
class _MCPWrapper:
    async def __call__(self, scope, receive, send) -> None:
        m = _build_mcp()
        http_app = m.streamable_http_app(
            stateless_http=True,
            transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        )
        async with m.session_manager.run():
            await http_app(scope, receive, send)


def _declared_query_params(route: APIRoute) -> frozenset[str]:
    """The query-parameter names ``route`` itself declares.

    Read from the route's own parsed signature rather than from a list kept here, so a
    route added later is covered without touching this function and a renamed parameter
    cannot drift from the check.
    """
    return frozenset(field.alias for field in route.dependant.query_params)


# The dashboard page and its payload are opened in a browser, where a shared link may
# carry a tracking parameter; answering 422 would hide the page over a harmless extra.
# The API routes are machine-facing, where silently ignoring a parameter is the worse
# failure: a client asking for ``tolerance=10&unit=ppm`` got a 10 Da window and no hint.
_UNVALIDATED_QUERY_PATHS = frozenset({"/", "/data.json"})


def _reject_unknown_query_params(request: Request) -> None:
    """422 for a query parameter the matched route does not declare.

    Registered once as an app-wide dependency, so every API route gets it and no route
    carries its own copy. Mounted sub-applications (``/mcp``) do not run app
    dependencies and are unaffected.
    """
    route = request.scope.get("route")
    if not isinstance(route, APIRoute) or route.path in _UNVALIDATED_QUERY_PATHS:
        return
    accepted = _declared_query_params(route)
    unknown = sorted(set(request.query_params) - accepted)
    if not unknown:
        return
    names = ", ".join(repr(name) for name in unknown)
    allowed = ", ".join(sorted(accepted)) if accepted else "no query parameters"
    raise HTTPException(
        status_code=422,
        detail=f"unknown query parameter{'s' if len(unknown) > 1 else ''} {names}; {route.path} accepts: {allowed}",
    )


app = FastAPI(
    title="uniprotptmpy API",
    description="REST + MCP interface to the UniProt PTM controlled vocabulary.",
    version=uniprotptmpy.__version__,
    dependencies=[Depends(_reject_unknown_query_params)],
    # Declared app-wide because every API route can answer 422: the unknown-parameter check
    # and the UniprotPtmError mapping send ``detail`` as a string, FastAPI's own validation
    # sends a list. FastAPI's default declaration covers only the list, and only on routes
    # that take parameters. The dashboard routes are excluded from the schema.
    responses={422: {"model": UnprocessableResponse, "description": "Unprocessable request"}},
)


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def dashboard() -> str:
    if _DASHBOARD_HTML is None:
        raise HTTPException(status_code=404, detail="Dashboard not bundled with deployment")
    return _DASHBOARD_HTML


@app.get("/data.json", include_in_schema=False)
def dashboard_data() -> Response:
    return Response(
        content=_DATA_JSON,
        media_type="application/json",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/api/health", response_model=HealthResponse)
def health() -> HealthResponse:
    return HealthResponse(ok=True, package=_PACKAGE, version=uniprotptmpy.__version__, count=len(_db))


@app.get("/api/entries", response_model=EntryListResponse)
def list_entries(
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
) -> EntryListResponse:
    entries = list(_db)
    page = entries[offset : offset + limit]
    return EntryListResponse(
        total=len(entries),
        limit=limit,
        offset=offset,
        items=[to_ptm_entry(e) for e in page],
    )


@app.get("/api/entries/{id}", response_model=PtmEntry)
def get_entry(id: str) -> PtmEntry:
    entry = _db.get_by_id(id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"No entry for id={id!r}")
    return to_ptm_entry(entry)


@app.get("/api/entries/by-name/{name}", response_model=PtmEntry)
def get_entry_by_name(name: str) -> PtmEntry:
    entry = _db.get_by_name(name)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"No entry for name={name!r}")
    return to_ptm_entry(entry)


@app.get("/api/entries/by-site/{residue}", response_model=SiteResponse)
def get_entries_by_site(residue: str) -> SiteResponse:
    """Entries that can occur on one residue letter (``S``); crosslinks appear under each residue.

    ``N-term`` and ``C-term`` are accepted and match nothing, as UniProt has no terminus-only entries.
    """
    try:
        terminus, _ = parse_site(residue, UniprotPtmError)
    except UniprotPtmError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not terminus and len(residue.strip()) != 1:
        raise HTTPException(status_code=422, detail=f"site must be exactly one residue, got {residue!r}")
    results = _db.get_by_site(residue)
    return SiteResponse(site=residue, total=len(results), items=[to_ptm_summary(e) for e in results])


@app.get("/api/search", response_model=SearchResponse)
def search_entries(
    q: str = Query(..., min_length=1),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
) -> SearchResponse:
    results = _db.search(q)
    return SearchResponse(
        query=q,
        total=len(results),
        limit=limit,
        items=[to_ptm_summary(e) for e in results[offset : offset + limit]],
    )


@app.get("/api/search-mass", response_model=SearchMassResponse)
def search_mass_entries(
    delta: float,
    tolerance: float = Query(0.01, ge=0),
    site: str | None = None,
    position: str | None = None,
    limit: int = Query(50, ge=1, le=500),
) -> SearchMassResponse:
    """Entries within ``tolerance`` Da of the monoisotopic ``delta``, closest first, with signed error."""
    try:
        results = _db.search_mass(delta, tolerance=tolerance, site=site, position=position)
    except UniprotPtmError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return SearchMassResponse(
        delta=delta,
        tolerance=tolerance,
        site=site,
        position=position,
        total=len(results),
        limit=limit,
        items=[to_mass_match(e, err) for e, err in results[:limit]],
    )


# Mount MCP at the root; its inner app exposes /mcp.
app.mount("/", _MCPWrapper())
