"""Parser for UniProt ptmlist.txt flat-file format."""

from __future__ import annotations

import functools
import re
import warnings
from importlib.resources import as_file, files
from pathlib import Path

from uniprotptmpy._download import download
from uniprotptmpy._formula import parse_ptm_formula
from uniprotptmpy.database import PtmDatabase
from uniprotptmpy.errors import UniprotPtmError, UniprotPtmParseError
from uniprotptmpy.models import CrossReference, FeatureType, PtmEntry, TaxonomicRange

_MULTI_VALUE = {"TR", "KW", "DR"}
_TR_TAXID_RE = re.compile(r"taxId:(\d+)")


def _read_parenthesised(text: str, start: int = 0) -> tuple[str, int] | None:
    """Text of the first outermost pair of parentheses at or after ``start``, keeping nested pairs whole.

    UniProt wraps the organism name in parentheses, and a strain qualifier adds
    another pair inside it, e.g. ``(Methylocystis sp. (strain SB2))``. Matching
    up to the first ``)`` cuts the qualifier short, so track depth instead.
    Returns the inner text and the index just past the closing parenthesis, or
    None if there is no complete pair.
    """
    first = -1
    depth = 0
    for i in range(start, len(text)):
        ch = text[i]
        if ch == "(":
            if depth == 0:
                first = i
            depth += 1
        elif ch == ")" and depth:
            depth -= 1
            if depth == 0:
                return text[first + 1 : i], i + 1
    return None


def _tr_description(text: str) -> str:
    """Text inside the first outermost pair of parentheses, keeping nested pairs whole."""
    found = _read_parenthesised(text)
    return found[0] if found else ""


def _tr_tax_names(text: str) -> tuple[str, ...]:
    """The name in parentheses after each ``taxId:N``, in order; "" if a taxon has none."""
    names: list[str] = []
    for m in _TR_TAXID_RE.finditer(text):
        rest = text[m.end() :].lstrip()
        offset = len(text) - len(rest)
        found = _read_parenthesised(text, offset) if rest.startswith("(") else None
        names.append(found[0] if found else "")
    return tuple(names)


def _strip_period(s: str) -> str:
    return s.rstrip(".")


def _parse_tr(raw: str) -> TaxonomicRange:
    raw_clean = _strip_period(raw)
    tax_ids = tuple(int(m) for m in _TR_TAXID_RE.findall(raw_clean))
    if "; taxId:" in raw_clean:
        taxon_name, _ = raw_clean.split("; taxId:", 1)
    else:
        taxon_name = raw_clean
    tax_id = tax_ids[0] if tax_ids else None
    description = _tr_description(raw_clean)
    return TaxonomicRange(
        taxon_name=taxon_name,
        tax_id=tax_id,
        description=description,
        raw=raw_clean,
        tax_ids=tax_ids,
        tax_names=_tr_tax_names(raw_clean),
    )


def _parse_dr(raw: str) -> CrossReference:
    raw_clean = _strip_period(raw)
    if "; " in raw_clean:
        database, accession = raw_clean.split("; ", 1)
    else:
        database, accession = raw_clean, ""
    return CrossReference(database=database, accession=accession)


def _feature_type(raw: str, where: str) -> FeatureType | str:
    try:
        return FeatureType(raw)
    except ValueError:
        warnings.warn(f"{where}: unknown feature type FT {raw!r}; kept as a plain string", stacklevel=4)
        return raw


def _float(fields: dict, code: str, where: str) -> float | None:
    if code not in fields:
        return None
    try:
        return float(fields[code])
    except ValueError:
        raise UniprotPtmParseError(f"{where}: {code} {fields[code]!r} is not a number") from None


def _build_entry(fields: dict, start_line: int, path: Path) -> PtmEntry | None:
    """Build one entry; None (with a warning) if the block lacks AC, ID, FT or TG."""
    ac = fields.get("AC", "").strip()
    name = fields.get("ID", "").strip()
    where = f"{path.name} line {start_line} ({ac or name or 'entry'})"
    missing = [code for code, value in (("AC", ac), ("ID", name)) if not value]
    missing += [code for code in ("FT", "TG") if not fields.get(code, "").strip()]
    if missing:
        warnings.warn(f"{where}: block without {'/'.join(missing)} skipped", stacklevel=3)
        return None
    cf = fields.get("CF")
    if cf is not None:
        try:
            parse_ptm_formula(cf)
        except UniprotPtmParseError as exc:
            warnings.warn(f"{where}: {exc}; its dict_composition and proforma_formula are None", stacklevel=3)
    return PtmEntry(
        id=ac,
        name=name,
        feature_type=_feature_type(fields["FT"].strip(), where),
        target=_strip_period(fields["TG"]),
        amino_acid_position=_strip_period(fields["PA"]) if "PA" in fields else None,
        polypeptide_position=_strip_period(fields["PP"]) if "PP" in fields else None,
        correction_formula=cf,
        monoisotopic_mass=_float(fields, "MM", where),
        average_mass=_float(fields, "MA", where),
        cellular_location=_strip_period(fields["LC"]) if "LC" in fields else None,
        taxonomic_ranges=tuple(_parse_tr(v) for v in fields.get("TR", [])),
        # One KW line may list several keywords: "Glycoprotein; Hydroxylation."
        keywords=tuple(kw for v in fields.get("KW", []) for kw in _strip_period(v).split("; ")),
        cross_references=tuple(_parse_dr(v) for v in fields.get("DR", [])),
    )


def parse_ptm_list(path: Path | str) -> PtmDatabase:
    """Parse a ptmlist.txt file into a PtmDatabase.

    Raises UniprotPtmParseError for a malformed value (non-numeric MM/MA, no closing ``//``)
    and UniprotPtmError for a duplicate accession, naming the file line. A block without an
    AC, ID, FT or TG is skipped, and an unknown FT is kept as a plain string; both warn.
    """
    path = Path(path)
    entries: list[PtmEntry] = []
    in_entry = False
    start_line = 0
    current_fields: dict = {}
    seen: dict[str, int] = {}

    with path.open(encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, start=1):
            line = line.rstrip("\n")
            if len(line) < 2:
                continue
            code = line[:2]
            value = line[5:] if len(line) > 5 else ""

            if code == "ID":
                if in_entry:
                    raise UniprotPtmParseError(
                        f"{path.name} line {lineno}: ID before the closing // of line {start_line}"
                    )
                in_entry = True
                start_line = lineno
                current_fields = {"ID": value}
            elif code == "//" and in_entry:
                entry = _build_entry(current_fields, start_line, path)
                if entry is not None:
                    if entry.id in seen:
                        raise UniprotPtmError(
                            f"{path.name} line {start_line}: duplicate accession {entry.id!r} "
                            f"(first at line {seen[entry.id]})"
                        )
                    seen[entry.id] = start_line
                    entries.append(entry)
                in_entry = False
                current_fields = {}
            elif in_entry:
                if code in _MULTI_VALUE:
                    current_fields.setdefault(code, []).append(value)
                elif code.strip():
                    current_fields[code] = value

    if in_entry:
        raise UniprotPtmParseError(f"{path.name} line {start_line}: unterminated entry (no closing //)")
    return PtmDatabase(entries)


@functools.cache
def _load_bundled() -> PtmDatabase:
    """Parse the bundled ptmlist.txt once; backs ``load(cache=True)``."""
    return load()


def load(source: Path | str | None = None, *, refresh: bool = False, cache: bool = False) -> PtmDatabase:
    """Load the PTM database: the bundled ptmlist.txt by default, or ``source`` if given.

    ``refresh=True`` downloads the current release from UniProt to the cache
    (``download(force=True)``) and parses that instead; it cannot be combined with ``source``.

    ``cache=True`` parses the bundled file only once per process and returns that same
    database object on every later ``load(cache=True)`` call. The returned database is
    shared by every ``load(cache=True)`` caller in the process: do not modify it (or its
    attributes); a change is seen by every later caller. It cannot be combined with
    ``source`` or ``refresh`` (``ValueError``). Default False: a new database each call.
    """
    if cache:
        if source is not None or refresh:
            raise ValueError("cache=True only applies to the bundled file; drop source and refresh")
        return _load_bundled()
    if refresh:
        if source is not None:
            raise ValueError("pass either source or refresh=True, not both")
        return parse_ptm_list(download(force=True))
    if source is not None:
        return parse_ptm_list(source)
    ref = files("uniprotptmpy") / "data" / "ptmlist.txt"
    with as_file(ref) as path:
        return parse_ptm_list(path)
