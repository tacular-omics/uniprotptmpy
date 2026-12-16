"""Compare the hosted browser's Da filter and ordering with search_mass()."""

from __future__ import annotations

import json
import math
import runpy
import shutil
import subprocess
from pathlib import Path

import pytest

import uniprotptmpy


def test_browser_mass_search() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("browser mass search requires node")

    root = Path(__file__).resolve().parents[1]
    # Importing server.__init__ would require the optional FastAPI and MCP dependencies.
    dashboard_entries = runpy.run_path(str(root / "src/uniprotptmpy/server/dashboard.py"))["dashboard_entries"]
    html = (root / "docs/index.html").read_text(encoding="utf-8")
    config = html[html.index("const MASS_CFG=") : html.index("let ALL=")]
    block = html[html.index("// ---- Mass search:") : html.index("// ---- end mass search ----")]
    runner = """
const {rows, cases} = JSON.parse(require('fs').readFileSync(0, 'utf8'));
MS.on = true;
MS.field = 'monoisotopic_mass';
rows.forEach((row, i) => MS.idx.set(row, i));
// Force massCmp to restore database order even on a stable JS sort.
rows.reverse();
console.log(JSON.stringify(cases.map(([delta, tol]) => {
  MS.delta = delta;
  MS.tolDa = tol;
  MS.err.clear();
  return rows.filter(massKeep).sort(massCmp).map(row => row.id);
})));
"""
    # The database contains 24 Da. At delta 25 the error is exactly 1,
    # so equality *including* slack distinguishes > from >= in massKeep.
    edge = 1.0 - 1e-9 * 25
    assert edge + 1e-9 * 25 == 1.0
    # Negative tolerances are rejected before massKeep runs.
    cases = [
        (25.0, 1.0),
        (25.0, edge),
        (25.0, math.nextafter(edge, 0.0)),
        (79.976331, 0.01),
        (79.966331, 0.0),
        (-17.026549, 0.0),
        (-17.026549 + 1e-8, 0.0),
        (0.984016 + 9.9e-10, 0.0),  # slack has a floor below 1 Da
        (0.0, 15.994915),  # +/-15.994915 tie, with multiple entries at the positive mass
        (100.0, 500.0),
    ]
    result = subprocess.run(
        [node, "-e", config + "let sortDir=1;\n" + block + runner],
        input=json.dumps({"rows": dashboard_entries(), "cases": cases}),
        text=True,
        capture_output=True,
        check=True,
        timeout=15,
    )
    db = uniprotptmpy.load()
    for (delta, tol), ids in zip(cases, json.loads(result.stdout), strict=True):
        assert ids == [e.id for e, _ in db.search_mass(delta, tolerance=tol)], (delta, tol)
