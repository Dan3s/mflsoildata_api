"""Data download endpoints (descarga de datos).

``estimate`` and ``export`` share the exact same query builder so the estimated
record count matches what is actually downloaded.
"""

import re
from datetime import date, datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from sqlalchemy import func
from sqlalchemy.orm import aliased

from mflsoildata_orm.database import SessionLocal
from mflsoildata_orm.models import (
    DownloadLog,
    Lab,
    LabBatch,
    Measurement,
    Project,
    Sample,
    SampleAttribute,
    SampleAttributeValue,
    SampleType,
    SamplingEvent,
    Site,
    Unit,
    Variable,
)
from dependencies.auth import CurrentUser, get_current_user, get_optional_user, require_admin
from dependencies.access import accessible_project_ids, narrow, project_ids_by_institution
from schemas.download import DownloadEstimate, DownloadFacets, RecentDownload
from services import etl

router = APIRouter(prefix="/download", tags=["Download"])

# A download has the layout of the upload template: one row per sample, a column per variable
# (Excel: names in row 1, technical ids in a hidden row 2; CSV: ids, then the names as a comment),
# so a downloaded file can be uploaded again as it is. After the identification columns come the
# sample attributes and then the variables, grouped by matrix like the template does.
# Columns that many datasets do not have are left out when nothing fills them in.
INFO_LABELS = {
    "en": {
        "exported": "Exported",
        "rows": "Rows (samples)",
        "measurements": "Measurements",
        "source": "Source",
        "dropped": "Repeated measurements not shown (one value per sample and variable)",
        "filter": "Filter",
        "institution": "Institution",
        "country": "Country",
        "matrix": "Matrix",
        "date_from": "Date from",
        "date_to": "Date to",
    },
    "es": {
        "exported": "Exportado",
        "rows": "Filas (muestras)",
        "measurements": "Mediciones",
        "source": "Fuente",
        "dropped": "Mediciones repetidas no mostradas (un valor por muestra y variable)",
        "filter": "Filtro",
        "institution": "Institución",
        "country": "País",
        "matrix": "Matriz",
        "date_from": "Fecha desde",
        "date_to": "Fecha hasta",
    },
}


def _structural_ids(records) -> List[str]:
    """Identification columns of the file, in the template's order. The required ones are always
    there; the others only when some sample has a value for them."""
    return [
        c.id
        for c in etl.STRUCTURAL_COLUMNS
        if c.required or any(rec.get(c.id) not in (None, "") for rec in records)
    ]


def _export_filename(records, matrix: Optional[str], ext: str) -> str:
    """``soilhealthdatahub_<project>_<matrix>_<date>.<ext>`` so different downloads do not overwrite each other."""
    codes = sorted({rec["project_code"] for rec in records if rec.get("project_code")})
    if len(codes) == 1:
        scope = codes[0]
    elif codes:
        scope = f"{len(codes)}-projects"
    else:
        scope = "no-data"
    parts = ["soilhealthdatahub", scope, matrix, datetime.utcnow().strftime("%Y%m%d")]
    name = "_".join(re.sub(r"[^A-Za-z0-9-]+", "-", str(p)).strip("-") for p in parts if p)
    return f"{name}.{ext}"


def _cell(value_numeric, value_text, value_boolean, value_date, qualifier):
    """What goes in a cell of the file. A result with a qualifier is written the way the upload
    accepts it ("<0.5", "<LOQ", "ND"), so nothing is lost on the way back in."""
    if value_numeric is not None:
        if qualifier:
            return f"{qualifier}{format(value_numeric.normalize(), 'f')}"
        return float(value_numeric)
    if value_text is not None:
        return value_text
    if value_boolean is not None:
        return value_boolean
    if value_date is not None:
        return value_date.isoformat()
    return qualifier or None


def _variable_order(var_meta: dict) -> List[int]:
    """Variables grouped by matrix (the template's order), by name inside each group."""
    rank = {m: i for i, m in enumerate(etl.MATRIX_ORDER)}

    def key(item):
        _vid, (matrix, name) = item
        group = rank.get(matrix, len(rank) if matrix else len(rank) + 1)
        return (group, matrix or "", (name or "").casefold())

    return [vid for vid, _ in sorted(var_meta.items(), key=key)]


def _pivot(rows, attributes):
    """Measurements (one per row) -> one record per sample.

    Returns (samples, var_meta, attr_names, dropped): ``samples`` keeps the order of ``rows`` and
    each record carries the identification columns plus ``_cells`` (``var:<id>`` / ``attr:<code>``
    -> cell). A sample that has the same variable more than once (e.g. from two lab batches)
    shows the first value; ``dropped`` counts the rest.
    """
    samples: dict = {}
    var_meta: dict = {}
    dropped = 0
    for row in rows:
        rec = samples.get(row.sample_id)
        if rec is None:
            # A site placed at the centre of its municipality/department has no coordinates of
            # its own: leave them empty (its admin names say where it is), as an upload would.
            exact = row.location_precision in (None, "EXACT")
            rec = {
                "project_code": row.project_code,
                "project_name": row.project_name,
                "site_code": row.site_code,
                "latitude": float(row.latitude) if exact and row.latitude is not None else None,
                "longitude": float(row.longitude) if exact and row.longitude is not None else None,
                "event_date": row.event_date.isoformat() if row.event_date else None,
                "sample_code": row.sample_code,
                "sample_type_code": row.sample_type_code,
                "project_country": row.project_country,
                "project_donor": row.project_donor,
                "site_country": row.country,
                "admin_1": row.admin_1,
                "admin_2": row.admin_2,
                "admin_3": row.admin_3,
                "altitude_m": float(row.altitude_m) if row.altitude_m is not None else None,
                "event_activity": row.event_activity,
                "event_type": row.event_type,
                "_cells": {},
            }
            samples[row.sample_id] = rec
        column = f"var:{row.variable_id}"
        if column in rec["_cells"]:
            dropped += 1
            continue
        rec["_cells"][column] = _cell(
            row.value_numeric, row.value_text, row.value_boolean, row.value_date, row.qualifier
        )
        var_meta.setdefault(row.variable_id, (row.matrix, row.variable_name))

    attr_names: dict = {}
    for sample_id, code, name, v_num, v_text, v_bool, v_date in attributes:
        rec = samples.get(sample_id)
        column = f"attr:{code}"
        if rec is None or column in rec["_cells"]:
            continue
        cell = _cell(v_num, v_text, v_bool, v_date, None)
        if cell is None:
            continue
        rec["_cells"][column] = cell
        attr_names.setdefault(code, name)
    return samples, var_meta, attr_names, dropped


def _attribute_rows(db, sample_ids, chunk: int = 5000):
    """Sample attribute values of the given samples (the one that is not tied to a date first)."""
    ids = list(sample_ids)
    for start in range(0, len(ids), chunk):
        query = (
            db.query(
                SampleAttributeValue.sample_id,
                SampleAttribute.sample_attribute_code,
                SampleAttribute.name,
                SampleAttributeValue.value_numeric,
                SampleAttributeValue.value_text,
                SampleAttributeValue.value_boolean,
                SampleAttributeValue.value_date,
            )
            .join(SampleAttribute, SampleAttributeValue.sample_attribute_id == SampleAttribute.id)
            .filter(SampleAttributeValue.sample_id.in_(ids[start : start + chunk]))
            .order_by(SampleAttributeValue.effective_date.is_(None).desc(), SampleAttributeValue.id.desc())
        )
        yield from query.all()


def _info_rows(lang: str, samples: int, measurements: int, dropped: int, applied: Optional[dict]) -> List[tuple]:
    labels = INFO_LABELS.get(lang, INFO_LABELS["en"])
    rows = [
        (labels["exported"], datetime.utcnow().isoformat(timespec="seconds")),
        (labels["rows"], str(samples)),
        (labels["measurements"], str(measurements)),
        (labels["source"], "Soil Health Data Hub"),
    ]
    if dropped:
        rows.append((labels["dropped"], str(dropped)))
    # Filters that narrowed the download but have no column of their own (institution)
    # or that explain an empty one (dates), so the file says what it is a slice of.
    for key in ("institution", "country", "matrix", "date_from", "date_to"):
        value = (applied or {}).get(key)
        if value:
            rows.append((f"{labels['filter']} · {labels[key]}", str(value)))
    return rows


def _filtered_query(
    db,
    project_ids: Optional[List[int]],
    site_ids: Optional[List[int]],
    variable_ids: Optional[List[int]],
    date_from: Optional[date],
    date_to: Optional[date],
    matrix: Optional[str],
    country: Optional[str] = None,
):
    measurement_unit = aliased(Unit)
    default_unit = aliased(Unit)

    query = (
        db.query(
            Project.code.label("project_code"),
            Project.name.label("project_name"),
            Project.country.label("project_country"),
            Project.donor.label("project_donor"),
            Project.id.label("project_id"),
            Variable.id.label("variable_id"),
            Site.id.label("site_id"),
            Site.site_code.label("site_code"),
            Site.country.label("country"),
            Site.admin_1.label("admin_1"),
            Site.admin_2.label("admin_2"),
            Site.admin_3.label("admin_3"),
            Site.altitude_m.label("altitude_m"),
            func.ST_Y(Site.geom).label("latitude"),
            func.ST_X(Site.geom).label("longitude"),
            Site.location_precision.label("location_precision"),
            SamplingEvent.event_date.label("event_date"),
            SamplingEvent.activity.label("event_activity"),
            SamplingEvent.event_type.label("event_type"),
            Sample.id.label("sample_id"),
            Sample.sample_code.label("sample_code"),
            SampleType.sample_type_code.label("sample_type_code"),
            Variable.variable_code.label("variable_code"),
            Variable.name.label("variable_name"),
            Variable.matrix.label("matrix"),
            Measurement.id.label("measurement_id"),
            Measurement.value_numeric.label("value_numeric"),
            Measurement.value_text.label("value_text"),
            Measurement.value_boolean.label("value_boolean"),
            Measurement.value_date.label("value_date"),
            Measurement.qualifier_result.label("qualifier"),
            measurement_unit.symbol.label("measurement_unit_symbol"),
            default_unit.symbol.label("default_unit_symbol"),
            Lab.name.label("laboratory"),
        )
        .select_from(Measurement)
        .join(Sample, Measurement.sample_id == Sample.id)
        .join(SampleType, Sample.sample_type_id == SampleType.id)
        .join(Variable, Measurement.variable_id == Variable.id)
        .join(SamplingEvent, Sample.event_id == SamplingEvent.id)
        .join(Project, SamplingEvent.project_id == Project.id)
        .outerjoin(Site, Sample.site_id == Site.id)
        .outerjoin(LabBatch, Measurement.lab_batch_id == LabBatch.id)
        .outerjoin(Lab, LabBatch.lab_id == Lab.id)
        .outerjoin(measurement_unit, Measurement.unit_id == measurement_unit.id)
        .outerjoin(default_unit, Variable.default_unit_id == default_unit.id)
    )

    if project_ids:
        query = query.filter(Project.id.in_(project_ids))
    if site_ids:
        query = query.filter(Site.id.in_(site_ids))
    if variable_ids:
        query = query.filter(Variable.id.in_(variable_ids))
    if matrix:
        query = query.filter(Variable.matrix == matrix)
    if country:
        query = query.filter(Site.country == country)
    if date_from is not None:
        query = query.filter(SamplingEvent.event_date >= date_from)
    if date_to is not None:
        query = query.filter(SamplingEvent.event_date <= date_to)

    return query


@router.get("/estimate", response_model=DownloadEstimate)
async def estimate(
    project_ids: List[int] = Query(default=[]),
    site_ids: List[int] = Query(default=[]),
    variable_ids: List[int] = Query(default=[]),
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    matrix: Optional[str] = Query(None),
    country: Optional[str] = Query(None),
    user: CurrentUser = Depends(get_current_user),
    institution: Optional[str] = Query(None, description="Institution that owns the data (dataset data_source)"),
):
    """Real record/sample/site counts for the given filters (matches /export)."""
    db = SessionLocal()
    try:
        query = _filtered_query(db, project_ids, site_ids, variable_ids, date_from, date_to, matrix, country)
        allowed = accessible_project_ids(db, user)
        # Same shape as the access filter, so both narrow the same project set.
        allowed = narrow(allowed, project_ids_by_institution(db, institution))
        if allowed is not None:
            query = query.filter(Project.id.in_(allowed))
        subq = query.subquery()
        record_count = db.query(func.count()).select_from(subq).scalar() or 0
        sample_count = db.query(func.count(func.distinct(subq.c.sample_id))).scalar() or 0
        site_count = db.query(func.count(func.distinct(subq.c.site_id))).scalar() or 0
        return DownloadEstimate(
            record_count=record_count,
            sample_count=sample_count,
            site_count=site_count,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    finally:
        db.close()


@router.get("/facets", response_model=DownloadFacets)
async def facets(
    project_ids: List[int] = Query(default=[]),
    site_ids: List[int] = Query(default=[]),
    variable_ids: List[int] = Query(default=[]),
    matrix: Optional[str] = Query(None),
    country: Optional[str] = Query(None),
    user: CurrentUser = Depends(get_current_user),
    institution: Optional[str] = Query(None, description="Institution that owns the data (dataset data_source)"),
):
    """Options that have data under the current choices (cascading filters).

    - ``project_ids`` (output): projects with data under institution/country/matrix only,
      ignoring which projects are already ticked, so the list can shrink but never traps.
    - ``variable_ids``: variables measured within the chosen projects/sites.
    - ``date_min``/``date_max``: the real time span of the chosen projects/sites/variables.
    """
    db = SessionLocal()
    try:
        allowed = accessible_project_ids(db, user)
        allowed = narrow(allowed, project_ids_by_institution(db, institution))

        def scoped(pids, sids, vids):
            query = _filtered_query(db, pids, sids, vids, None, None, matrix, country)
            if allowed is not None:
                query = query.filter(Project.id.in_(allowed))
            return query.subquery()

        in_scope = scoped(None, None, None)
        projects = sorted(r[0] for r in db.query(in_scope.c.project_id).distinct().all())

        chosen = scoped(project_ids, site_ids, None)
        counts = {
            vid: n
            for vid, n in db.query(chosen.c.variable_id, func.count()).group_by(chosen.c.variable_id).all()
        }
        variables = sorted(counts)

        span = scoped(project_ids, site_ids, variable_ids)
        date_min, date_max = db.query(func.min(span.c.event_date), func.max(span.c.event_date)).one()

        return DownloadFacets(
            project_ids=projects,
            variable_ids=variables,
            variable_counts=counts,
            date_min=date_min,
            date_max=date_max,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    finally:
        db.close()


def _log_download(db, user: Optional[CurrentUser], filters: dict, fmt: str, record_count: int) -> None:
    """Best-effort audit entry (RF32); never let logging break the download."""
    try:
        db.add(
            DownloadLog(
                user_sub=user.sub if user else None,
                user_email=user.email if user else None,
                username=user.username if user else None,
                organization=getattr(user, "organization", None) if user else None,
                country=getattr(user, "country", None) if user else None,
                format=fmt,
                record_count=record_count,
                filters=filters,
            )
        )
        db.commit()
    except Exception:
        db.rollback()


@router.get("/export")
async def export(
    project_ids: List[int] = Query(default=[]),
    site_ids: List[int] = Query(default=[]),
    variable_ids: List[int] = Query(default=[]),
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    matrix: Optional[str] = Query(None),
    country: Optional[str] = Query(None),
    format: str = Query("xlsx"),
    include_metadata: bool = Query(False),
    lang: str = Query(etl.LANG_DEFAULT, description="Column-name language: 'en' (default) or 'es'."),
    user: Optional[CurrentUser] = Depends(get_optional_user),
    institution: Optional[str] = Query(None, description="Institution that owns the data (dataset data_source)"),
):
    """Export the filtered data as an xlsx/csv file in the layout of the upload template
    (one row per sample, one column per variable)."""
    fmt = format.lower()
    if fmt not in {"xlsx", "csv"}:
        raise HTTPException(status_code=400, detail="format must be 'xlsx' or 'csv'")
    lang = lang if lang in INFO_LABELS else etl.LANG_DEFAULT

    db = SessionLocal()
    try:
        query = _filtered_query(db, project_ids, site_ids, variable_ids, date_from, date_to, matrix, country)
        allowed = accessible_project_ids(db, user)
        # Same shape as the access filter, so both narrow the same project set.
        allowed = narrow(allowed, project_ids_by_institution(db, institution))
        if allowed is not None:
            query = query.filter(Project.id.in_(allowed))
        rows = query.order_by(
            Project.code, Site.site_code, SamplingEvent.event_date, Sample.sample_code, Measurement.id
        ).all()

        samples, var_meta, attr_names, dropped = _pivot(rows, _attribute_rows(db, {r.sample_id for r in rows}))
        records = list(samples.values())

        ordered_ids = (
            _structural_ids(records)
            + [f"attr:{code}" for code in sorted(attr_names, key=lambda c: attr_names[c].casefold())]
            + [f"var:{vid}" for vid in _variable_order(var_meta)]
        )
        resolved, _ = etl.resolve_columns(db, ordered_ids, lang)
        by_id = {spec.id: spec for spec in resolved}
        specs = [by_id[cid] for cid in ordered_ids if cid in by_id]
        table = [
            [rec.get(spec.id) if spec.kind == "structural" else rec["_cells"].get(spec.id) for spec in specs]
            for rec in records
        ]

        applied = {
            "institution": institution,
            "country": country,
            "matrix": matrix,
            "date_from": date_from.isoformat() if date_from else None,
            "date_to": date_to.isoformat() if date_to else None,
        }
        info = _info_rows(lang, len(records), len(rows), dropped, applied) if include_metadata else None
        content, media_type = etl.build_data_file(specs, table, fmt, lang, info)

        _log_download(
            db,
            user,
            {
                "project_ids": project_ids,
                "site_ids": site_ids,
                "variable_ids": variable_ids,
                "date_from": date_from.isoformat() if date_from else None,
                "date_to": date_to.isoformat() if date_to else None,
                "matrix": matrix,
                "country": country,
                "include_metadata": include_metadata,
            },
            fmt,
            len(rows),
        )

        filename = _export_filename(records, matrix, fmt)
        return Response(
            content=content,
            media_type=media_type,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    finally:
        db.close()


@router.get("/audit", response_model=List[RecentDownload])
async def download_audit(
    limit: int = Query(20, ge=1, le=200),
    _admin: CurrentUser = Depends(require_admin),
):
    """Download audit log (RF32) — ADMIN ONLY: all users' recent exports.

    Ordered newest first. A human-readable filename is synthesized from the
    timestamp + format (the export file itself is not stored).
    """
    db = SessionLocal()
    try:
        rows = (
            db.query(DownloadLog)
            .order_by(DownloadLog.created_at.desc())
            .limit(limit)
            .all()
        )
        return [
            RecentDownload(
                id=row.id,
                filename=f"export_{row.created_at.strftime('%Y%m%d')}.{row.format}",
                created_at=row.created_at,
                format=row.format,
                record_count=row.record_count,
                username=row.username,
                user_email=row.user_email,
                organization=row.organization,
                country=row.country,
            )
            for row in rows
        ]
    finally:
        db.close()
