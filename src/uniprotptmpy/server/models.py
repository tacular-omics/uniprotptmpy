"""Pydantic response models for the uniprotptmpy REST + MCP server.

These models are the single source of truth for the wire shape returned by
both transports.  Keeping the models here (rather than inline in ``app.py``)
lets tests import them and lets FastMCP derive ``outputSchema`` automatically.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from uniprotptmpy.models import CrossReference as _CrossReference
from uniprotptmpy.models import PtmEntry as _PtmEntry
from uniprotptmpy.models import TaxonomicRange as _TaxonomicRange


class CrossReference(BaseModel):
    database: str
    accession: str


class Reference(BaseModel):
    """A database reference from a DR line, shaped like psimodpy/unimodpy ``Reference``."""

    type: str
    accession: str | None = None
    value: str | None = None


class TaxonomicRange(BaseModel):
    taxon_name: str
    tax_id: int | None
    description: str
    raw: str
    tax_ids: list[int]
    tax_names: list[str]


class PtmEntry(BaseModel):
    """Full UniProt PTM entry."""

    id: str
    accession: str
    name: str
    feature_type: str
    target: str
    amino_acid_position: str | None
    polypeptide_position: str | None
    correction_formula: str | None
    proforma_formula: str | None
    monoisotopic_mass: float | None
    average_mass: float | None
    cellular_location: str | None
    keywords: list[str]
    dict_composition: dict[str, int] | None
    taxonomic_ranges: list[TaxonomicRange]
    cross_references: list[CrossReference]
    references: list[Reference] = Field(
        description="The DR cross-references as {type, accession}, the shape psimodpy and unimodpy use.",
    )


class PtmSummary(BaseModel):
    """Compact entry shape returned by ``search`` and similar list endpoints."""

    id: str
    accession: str
    name: str
    feature_type: str
    target: str
    monoisotopic_mass: float | None


class MassMatch(PtmSummary):
    """A ``PtmSummary`` plus the signed mass error of one ``search_mass`` hit."""

    error: float = Field(description="Signed error in Da: the queried delta minus the entry's monoisotopic mass.")


class ValidationErrorItem(BaseModel):
    """One item of FastAPI's request-validation ``detail`` list."""

    loc: list[str | int]
    msg: str
    type: str


class UnprocessableResponse(BaseModel):
    """The body of every 422 this API returns."""

    detail: str | list[ValidationErrorItem] = Field(
        description=(
            "A message string when the request names an unknown query parameter or a value the library "
            "rejects (an unknown site or position, a non-finite delta); a list of validation errors when a "
            "parameter is missing, has the wrong type or is out of bounds."
        ),
    )


class HealthResponse(BaseModel):
    ok: bool
    package: str
    version: str
    count: int


class EntryListResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[PtmEntry]


class SearchResponse(BaseModel):
    query: str
    total: int
    limit: int
    items: list[PtmSummary] = Field(
        description="Lightweight summaries; call get_by_id for the full record.",
    )


class SearchMassResponse(BaseModel):
    delta: float
    tolerance: float
    site: str | None
    position: str | None
    total: int
    limit: int
    items: list[MassMatch] = Field(
        description="Matches closest first, each a PtmSummary plus the signed error in Da (delta minus mass).",
    )


class SiteResponse(BaseModel):
    site: str
    total: int
    items: list[PtmSummary] = Field(
        description="Entries whose target includes the residue, in file order; call get_by_id for the full record.",
    )


# ---------------------------------------------------------------------------
# Converters from domain dataclasses to Pydantic models
# ---------------------------------------------------------------------------


def _xref(x: _CrossReference) -> CrossReference:
    return CrossReference(database=x.database, accession=x.accession)


def _reference(x: _CrossReference) -> Reference:
    return Reference(type=x.database, accession=x.accession or None)


def _taxonomic_range(t: _TaxonomicRange) -> TaxonomicRange:
    return TaxonomicRange(
        taxon_name=t.taxon_name,
        tax_id=t.tax_id,
        description=t.description,
        raw=t.raw,
        tax_ids=list(t.tax_ids),
        tax_names=list(t.tax_names),
    )


def to_ptm_entry(entry: _PtmEntry) -> PtmEntry:
    return PtmEntry(
        id=entry.id,
        accession=entry.accession,
        name=entry.name,
        feature_type=str(entry.feature_type),
        target=entry.target,
        amino_acid_position=entry.amino_acid_position,
        polypeptide_position=entry.polypeptide_position,
        correction_formula=entry.correction_formula,
        proforma_formula=entry.proforma_formula,
        monoisotopic_mass=entry.monoisotopic_mass,
        average_mass=entry.average_mass,
        cellular_location=entry.cellular_location,
        keywords=list(entry.keywords),
        dict_composition=entry.dict_composition,
        taxonomic_ranges=[_taxonomic_range(t) for t in entry.taxonomic_ranges],
        cross_references=[_xref(x) for x in entry.cross_references],
        references=[_reference(x) for x in entry.cross_references],
    )


def to_ptm_summary(entry: _PtmEntry) -> PtmSummary:
    return PtmSummary(
        id=entry.id,
        accession=entry.accession,
        name=entry.name,
        feature_type=str(entry.feature_type),
        target=entry.target,
        monoisotopic_mass=entry.monoisotopic_mass,
    )


def to_mass_match(entry: _PtmEntry, error: float) -> MassMatch:
    return MassMatch(**to_ptm_summary(entry).model_dump(), error=error)
