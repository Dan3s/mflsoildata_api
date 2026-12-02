"""What the data download puts in the file: it has the upload template's layout (one row per
sample, a column per variable), so that a downloaded file can be uploaded again."""
import io
import os
import sys
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from openpyxl import load_workbook

from routes import download
from services import etl


def _row(**overrides):
    """One measurement, shaped like a row of the download query."""
    base = dict(
        project_code="CLIMALOCA", project_name="Clima-LoCa", project_country=None, project_donor=None,
        site_code="S1", country="Colombia", admin_1=None, admin_2=None, admin_3=None, altitude_m=None,
        latitude=4.6, longitude=-74.1, location_precision="EXACT",
        event_date=date(2019, 3, 1), event_activity=None, event_type=None,
        sample_id=1, sample_code="M-1", sample_type_code="SOIL",
        variable_id=10, variable_name="pH (Un)", matrix="SOIL",
        value_numeric=Decimal("6.10"), value_text=None, value_boolean=None, value_date=None, qualifier=None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _rec(**overrides):
    """A sample record as ``_pivot`` builds it."""
    base = {c.id: None for c in etl.STRUCTURAL_COLUMNS}
    base.update(project_code="CLIMALOCA", project_name="Clima-LoCa", site_code="S1", sample_code="M-1")
    base.update(overrides)
    return base


# ── which columns the file has ───────────────────────────────────────────────


def test_required_columns_never_disappear_and_unused_optional_ones_are_left_out():
    ids = download._structural_ids([_rec(), _rec(site_code="S2")])
    assert set(etl.REQUIRED_STRUCTURAL_IDS) <= set(ids)
    assert "admin_2" not in ids and "project_donor" not in ids and "latitude" not in ids


def test_an_optional_column_with_any_value_stays_in_the_template_order():
    ids = download._structural_ids([_rec(), _rec(admin_1="Meta", latitude=4.6, longitude=-74.1)])
    assert {"admin_1", "latitude", "longitude"} <= set(ids)
    canonical = [c.id for c in etl.STRUCTURAL_COLUMNS]
    assert ids == [i for i in canonical if i in ids]


def test_variables_come_grouped_by_matrix_then_by_name():
    meta = {1: ("LEAF", "Zn"), 2: ("SOIL", "pH"), 3: ("SOIL", "Arcilla"), 4: ("GRAIN", "Cd"), 5: (None, "Otra")}
    assert download._variable_order(meta) == [3, 2, 1, 4, 5]


# ── one row per sample, a column per variable ────────────────────────────────


def test_measurements_of_one_sample_become_one_row():
    rows = [
        _row(measurement=1, variable_id=10, variable_name="pH (Un)"),
        _row(variable_id=11, variable_name="Arcilla (%)", value_numeric=Decimal("40")),
        _row(sample_id=2, sample_code="M-2", value_numeric=Decimal("5.5")),
    ]
    samples, var_meta, _attrs, dropped = download._pivot(rows, [])
    assert len(samples) == 2 and dropped == 0
    first = samples[1]
    assert first["_cells"] == {"var:10": 6.1, "var:11": 40.0}
    assert samples[2]["_cells"] == {"var:10": 5.5}
    assert var_meta == {10: ("SOIL", "pH (Un)"), 11: ("SOIL", "Arcilla (%)")}


def test_a_repeated_variable_in_a_sample_shows_the_first_value_and_is_counted():
    rows = [_row(value_numeric=Decimal("6.1")), _row(value_numeric=Decimal("7.7"))]
    samples, _, _, dropped = download._pivot(rows, [])
    assert samples[1]["_cells"]["var:10"] == 6.1 and dropped == 1


def test_a_site_placed_by_its_municipality_has_no_coordinates_of_its_own():
    exact = download._pivot([_row()], [])[0][1]
    approx = download._pivot([_row(location_precision="ADMIN_2", admin_1="Meta", admin_2="Acacías")], [])[0][1]
    assert exact["latitude"] == 4.6 and exact["longitude"] == -74.1
    assert approx["latitude"] is None and approx["longitude"] is None
    assert approx["admin_1"] == "Meta" and approx["admin_2"] == "Acacías"


def test_sample_attributes_join_the_row_and_the_untied_value_wins():
    attrs = [(1, "DEPTH_TEXT", "Profundidad (texto)", None, "0-20 cm", None, None),
             (1, "DEPTH_TEXT", "Profundidad (texto)", None, "older", None, None)]
    samples, _, names, _ = download._pivot([_row()], attrs)
    assert samples[1]["_cells"]["attr:DEPTH_TEXT"] == "0-20 cm"
    assert names == {"DEPTH_TEXT": "Profundidad (texto)"}


# ── what a cell says ─────────────────────────────────────────────────────────


def test_a_result_with_a_qualifier_is_written_the_way_the_upload_reads_it():
    assert download._cell(Decimal("0.50"), None, None, None, "<") == "<0.5"
    assert download._cell(None, None, None, None, "<LOQ") == "<LOQ"
    assert download._cell(None, None, None, None, "ND") == "ND"
    assert download._cell(Decimal("6.1"), None, None, None, None) == 6.1
    assert download._cell(None, "Franca", None, None, None) == "Franca"
    assert download._cell(None, None, True, None, None) is True
    assert download._cell(None, None, None, date(2024, 1, 2), None) == "2024-01-02"
    assert download._cell(None, None, None, None, None) is None


def test_every_qualified_cell_is_read_back_as_the_same_result():
    for value, qualifier in ((Decimal("0.5"), "<"), (None, "<LOQ"), (None, "ND"), (Decimal("12"), None)):
        text = download._cell(value, None, None, None, qualifier)
        back, back_qualifier, ok = etl.parse_numeric(text)
        assert ok and back == value and back_qualifier == qualifier


# ── the file ─────────────────────────────────────────────────────────────────


def _specs(*ids):
    spec = []
    for cid in ids:
        if cid in etl.STRUCTURAL_BY_ID:
            sc = etl.STRUCTURAL_BY_ID[cid]
            spec.append(etl.ColumnSpec(id=cid, kind="structural", label=sc.label, value_type=sc.value_type,
                                       required=sc.required, code=cid, db_target=sc.db_target))
        else:
            spec.append(etl.ColumnSpec(id=cid, kind="var", label="pH (Un)", value_type="numeric", code="SOIL_PH"))
    return spec


def test_xlsx_has_names_then_hidden_ids_then_the_data():
    specs = _specs("project_code", "site_code", "var:10")
    content, media = etl.build_data_file(specs, [["P", "S1", 6.1]], "xlsx", "en",
                                         [("Exported", "now"), ("Rows (samples)", "1")])
    wb = load_workbook(io.BytesIO(content))
    ws = wb["Template"]
    assert [c.value for c in ws[1]] == ["Project Code", "Site Code", "pH (Un)"]
    assert [c.value for c in ws[2]] == ["project_code", "site_code", "var:10"] and ws.row_dimensions[2].hidden
    assert [c.value for c in ws[3]] == ["P", "S1", 6.1]
    assert "Glossary" in wb.sheetnames and ["Exported", "now"] in [[c.value for c in r] for r in wb["Export info"].iter_rows()]
    assert media.endswith("spreadsheetml.sheet")


def test_csv_has_ids_then_names_as_a_comment_then_the_data():
    specs = _specs("project_code", "site_code", "var:10")
    content, media = etl.build_data_file(specs, [["P", "S1", 6.1]], "csv", "en", [("Exported", "now")])
    lines = content.decode("utf-8-sig").splitlines()
    assert lines[0] == "project_code,site_code,var:10"
    assert lines[1].startswith("# Project Code")
    assert lines[2] == "P,S1,6.1" and lines[-1] == "# Exported: now" and media == "text/csv"


def test_a_downloaded_file_is_read_back_by_the_upload():
    """The point of the layout: both formats parse as an upload, with the same columns and rows."""
    specs = _specs("project_code", "site_code", "var:10")
    table = [["P", "S1", 6.1], ["P", "S2", "<LOQ"]]
    for fmt, name in (("xlsx", "d.xlsx"), ("csv", "d.csv")):
        content, _ = etl.build_data_file(specs, table, fmt, "en", [("Exported", "now")])
        parsed = etl.parse_file(content, name, None, None, None)
        assert parsed.column_ids == ["project_code", "site_code", "var:10"]
        assert [r["site_code"] for r in parsed.rows] == ["S1", "S2"]


# ── name and recorded filters ────────────────────────────────────────────────


def test_filename_names_the_project_matrix_and_day():
    name = download._export_filename([{"project_code": "CLIMALOCA"}, {"project_code": "CLIMALOCA"}], "SOIL", "xlsx")
    assert name.startswith("soilhealthdatahub_CLIMALOCA_SOIL_") and name.endswith(".xlsx")


def test_filename_for_several_projects_and_for_no_data():
    two = download._export_filename([{"project_code": "A"}, {"project_code": "B"}], None, "csv")
    assert two.startswith("soilhealthdatahub_2-projects_") and two.endswith(".csv")
    assert download._export_filename([], None, "csv").startswith("soilhealthdatahub_no-data_")


def test_filename_is_safe_for_a_header():
    name = download._export_filename([{"project_code": 'A/B "x"'}], None, "csv")
    assert '"' not in name and "/" not in name and " " not in name


def test_info_lists_only_the_filters_that_were_applied():
    keys = [k for k, _ in download._info_rows("en", 3, 20, 0, {"institution": "CIAT", "country": None, "matrix": "SOIL"})]
    assert "Filter · Institution" in keys and "Filter · Matrix" in keys and "Filter · Country" not in keys
    es = [k for k, _ in download._info_rows("es", 3, 20, 2, {"institution": "CIAT"})]
    assert "Filtro · Institución" in es and any("repetidas" in k for k in es)
