from __future__ import annotations

import io
import struct
import types
import zipfile
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from source_audit import auditor
from source_audit.catalog import SGS_CODES, SIDRA_DATASETS, inventory


def _matched_focus_identity_rows(year: int = 2026) -> list[dict[str, str]]:
    annual = [
        {"identity": f"focus:{key}:{indicator}|{target}|{base}", "status": "matched"}
        for key, indicator in auditor.FOCUS_ANNUAL.items()
        for target in range(year, year + 5)
        for base in (0, 1)
    ]
    return annual + [{"identity": f"focus:{auditor.FOCUS_12M}:IPCA|2026-11|0|S", "status": "matched"}]


def _database_focus_rows(year: int = 2026) -> dict[str, list[dict[str, object]]]:
    current = []
    for key, indicator in auditor.FOCUS_ANNUAL.items():
        for target in range(year, year + 5):
            for base in (0, 1):
                current.append({
                    "indicator": key, "date": "2026-10-20", "fetched_at": "2026-10-20T12:00:00Z",
                    "data_json": {
                        "Indicador": indicator, "Data": "2026-10-20", "DataReferencia": str(target),
                        "baseCalculo": base, "Mediana": 4.0,
                    },
                })
    current.append({
        "indicator": auditor.FOCUS_12M, "date": "2026-10-20", "fetched_at": "2026-10-20T12:00:00Z",
        "data_json": {
            "Indicador": "IPCA", "Data": "2026-10-20", "DataReferencia": "2026-11",
            "baseCalculo": 0, "Suavizada": "S", "Mediana": 4.0,
        },
    })
    return {"focus": current, "focus_vintages": []}


def _verified_snapshot_request() -> dict[str, object]:
    return {
        "matches_expected_production_host": True,
        "api_observed_matches_expected_host": True,
        "configured_host": "xbray-api.vercel.app",
        "api_observed_host": "xbray-api.vercel.app",
    }


def test_focus_coverage_counts_full_canonical_51_identity_set() -> None:
    rows = _matched_focus_identity_rows()
    coverage = auditor._focus_coverage(rows, "2026-10-24T12:00:00Z", _database_focus_rows())
    assert coverage["complete"] is True
    assert coverage["as_of_year"] == 2026
    assert coverage["expected_identities"] == 51
    assert coverage["checked_identities"] == 51
    assert f"focus:{auditor.FOCUS_12M}:IPCA|2026-11|0|S" in coverage["expected_identity_ids"]
    assert all("|N" not in identity for identity in coverage["expected_identity_ids"])
    assert coverage["missing_source_identities"] == []
    assert coverage["missing_database_identities"] == []
    assert coverage["unexpected_identities"] == []


def test_focus_coverage_rejects_same_missing_horizon_base_across_every_family() -> None:
    rows = [row for row in _matched_focus_identity_rows() if not row["identity"].endswith("|2030|1")]
    coverage = auditor._focus_coverage(rows, "2026-10-24T12:00:00Z", _database_focus_rows())
    assert coverage["complete"] is False
    assert coverage["expected_identities"] == 51
    assert coverage["checked_identities"] == 46
    assert set(coverage["missing_source_dimensions_by_series"]) == set(auditor.FOCUS_ANNUAL)
    assert all(missing == [("2030", "1")] for missing in coverage["missing_source_dimensions_by_series"].values())


def test_focus_coverage_does_not_treat_annual_smoothing_qualifier_as_canonical() -> None:
    rows = [row for row in _matched_focus_identity_rows() if not row["identity"].endswith("|2030|1")]
    rows.extend({
        "identity": f"focus:{key}:{indicator}|2030|1|N", "status": "matched",
    } for key, indicator in auditor.FOCUS_ANNUAL.items())
    coverage = auditor._focus_coverage(rows, "2026-10-24T12:00:00Z", _database_focus_rows())
    assert coverage["complete"] is False
    assert coverage["checked_identities"] == 46
    assert all(value == [("2030", "1")] for value in coverage["missing_source_dimensions_by_series"].values())
    assert len(coverage["unexpected_identities"]) == 5


def test_focus_coverage_requires_rolling_identity_with_exact_smoothing_and_base() -> None:
    rows = _matched_focus_identity_rows()
    rows[-1] = {"identity": f"focus:{auditor.FOCUS_12M}:IPCA|2026-11|0|N", "status": "matched"}
    coverage = auditor._focus_coverage(rows, "2026-10-24T12:00:00Z", _database_focus_rows())
    assert coverage["complete"] is False
    assert coverage["missing_source_identities"] == [f"focus:{auditor.FOCUS_12M}:<rolling_12m_current>"]
    assert coverage["rolling_12m_checked"] == 1


def test_focus_coverage_reports_source_and_database_missing_for_one_family() -> None:
    missing_id = "focus:Selic:Selic|2028|0"
    rows = [row for row in _matched_focus_identity_rows() if row["identity"] != missing_id]
    db = _database_focus_rows()
    db["focus"] = [row for row in db["focus"] if not (
        row["indicator"] == "Selic" and row["data_json"]["DataReferencia"] == "2028"
        and row["data_json"]["baseCalculo"] == 0
    )]
    coverage = auditor._focus_coverage(rows, "2026-10-24T12:00:00Z", db)
    assert coverage["complete"] is False
    assert missing_id in coverage["missing_source_identities"]
    assert missing_id in coverage["missing_database_identities"]


def test_focus_extra_horizons_do_not_substitute_for_canonical_required_identities() -> None:
    rows = [row for row in _matched_focus_identity_rows() if not row["identity"].endswith("|2030|1")]
    rows.extend({
        "identity": f"focus:{key}:{indicator}|2099|1", "status": "matched",
    } for key, indicator in auditor.FOCUS_ANNUAL.items())
    coverage = auditor._focus_coverage(rows, "2026-10-24T12:00:00Z", _database_focus_rows())
    assert coverage["complete"] is False
    assert len(coverage["unexpected_identities"]) == 5
    assert all(value == [("2030", "1")] for value in coverage["missing_source_dimensions_by_series"].values())


@pytest.mark.parametrize(
    ("timestamp", "expected_year"),
    [("2026-12-31T23:30:00-05:00", 2027), ("2027-01-01T00:30:00+02:00", 2026)],
)
def test_focus_contract_year_uses_utc_calendar_boundary(timestamp: str, expected_year: int) -> None:
    coverage = auditor._focus_coverage([], timestamp, {"focus": [], "focus_vintages": []})
    assert coverage["as_of_year"] == expected_year
    assert coverage["expected_identity_ids"][0].split("|")[1] == str(expected_year)


def test_focus_contract_uses_snapshot_utc_year_when_probe_clock_crosses_year(monkeypatch) -> None:
    observed_as_of: list[str | None] = []
    monkeypatch.setattr(auditor, "_probe_sgs", lambda *_: [{"identity": f"bcb_sgs:{code}", "status": "matched"} for code in SGS_CODES])
    monkeypatch.setattr(auditor, "_probe_focus", lambda _db, _checked, as_of: (
        observed_as_of.append(as_of) or _matched_focus_identity_rows(year=2027)
    ))
    monkeypatch.setattr(auditor, "_probe_sidra", lambda *_: [{"identity": f"ibge_sidra:{spec.key}", "status": "matched"} for spec in SIDRA_DATASETS.values()])
    monkeypatch.setattr(auditor, "_probe_b3", lambda *_: [{"identity": "b3_di:DI1", "status": "matched"}])
    monkeypatch.setattr(auditor, "_probe_anbima", lambda *_: [{"identity": "anbima:IMA-B:series", "status": "matched"}])
    monkeypatch.setattr(auditor, "_probe_treasury", lambda *_: [{"identity": "tesouro:bond:rate", "status": "matched"}])
    report = auditor.run_audit({
        "request_provenance": _verified_snapshot_request(),
        "database_snapshot_at": "2027-01-01T00:15:00Z",
        "database": {**_database_focus_rows(year=2027), "audit_limits": [{}]},
    }, clock=datetime(2026, 12, 31, 23, 45, tzinfo=timezone.utc))
    assert observed_as_of == ["2027-01-01T00:15:00Z"]
    assert report["coverage"]["focus_identity_coverage"]["as_of_year"] == 2027
    assert report["coverage"]["focus_identity_coverage"]["complete"] is True


def test_catalog_covers_every_current_source_family_and_sgs_series() -> None:
    catalog = inventory()
    assert len(catalog["sgs"]) == len(SGS_CODES)
    assert len({item["provider_code"] for item in catalog["sgs"]}) == len(SGS_CODES)
    assert len(catalog["focus_annual"]) == 5
    assert catalog["focus_contract"]["version"] == "source-audit-focus-contract-v2"
    assert catalog["focus_contract"]["annual_identity_dimensions"] == ["indicator", "target_year", "baseCalculo"]
    assert catalog["focus_contract"]["annual_horizon_offsets"] == [0, 1, 2, 3, 4]
    assert catalog["focus_contract"]["annual_bases"] == [0, 1]
    assert len(catalog["sidra"]) == 5
    assert {"anbima", "treasury", "b3_di"} <= catalog.keys()
    assert "Polymarket" in catalog["excluded"][0]
    assert {group for item in catalog["sgs"] for group in item["refresh_groups"]} == {
        "juros", "inflacao", "atividade", "fiscal", "credito", "cambio",
        "setor_externo", "complementares", "ipca_grupos", "ipca_naturezas",
        "ipca_nucleos", "ipca_precos",
    }


def test_catalog_matches_live_refresh_and_frontend_retirement_surface() -> None:
    from config import (
        ACTIVITY_REFRESH,
        COMPLEMENTARY_REFRESH,
        CREDIT,
        EXCHANGE,
        FISCAL,
        INFLATION,
        INTEREST_RATES,
        IPCA_CORE,
        IPCA_GROUPS,
        IPCA_NATURE,
        IPCA_PRICES,
        SETOR_EXTERNO,
    )
    from refresh import RefreshDependencies, _tasks

    active = {int(code) for mapping in (
        ACTIVITY_REFRESH, COMPLEMENTARY_REFRESH, CREDIT, EXCHANGE, FISCAL,
        INFLATION, INTEREST_RATES, IPCA_CORE, IPCA_GROUPS, IPCA_NATURE,
        IPCA_PRICES, SETOR_EXTERNO,
    ) for code in mapping.values()}
    assert active == set(SGS_CODES)
    assert len(SIDRA_DATASETS) == 5
    assert all(task.name != "polymarket" for task in _tasks(True, RefreshDependencies()))


@pytest.mark.parametrize(
    ("source_ref", "db_ref", "source_value", "db_value", "expected"),
    [
        ("2026-10-02", "2026-10-01", "1", 1.0, "source_newer"),
        ("2026-10-01", "2026-10-02", "1", 1.0, "database_ahead"),
        ("2026-10-02", "2026-10-02", "1.0000000000000000", 1.0, "matched"),
        ("2026-10-02", "2026-10-02", "1.1", 1.0, "same_reference_value_mismatch"),
        ("2026-10-02", None, "1", None, "database_missing"),
        (None, "2026-10-02", None, 1.0, "source_unavailable"),
    ],
)
def test_compare_observation_statuses(source_ref, db_ref, source_value, db_value, expected) -> None:
    result = auditor.compare_observation(
        source_ref, source_value, db_ref, db_value, source_checked_at="2026-10-24T12:00:00Z", identity="test"
    )
    assert result["status"] == expected


def test_compare_observation_uses_real32_cast_not_two_decimal_display_tolerance() -> None:
    rounded = struct.unpack("!f", struct.pack("!f", 1.23456789))[0]
    same_storage_value = auditor.compare_observation(
        "2026-10-02", "1.23456789", "2026-10-02", rounded,
        source_checked_at="checked", identity="float32",
    )
    two_decimal_only_match = auditor.compare_observation(
        "2026-10-02", "1.23456789", "2026-10-02", 1.23,
        source_checked_at="checked", identity="float32",
    )
    assert same_storage_value["status"] == "matched"
    assert two_decimal_only_match["status"] == "same_reference_value_mismatch"


def test_latest_valid_sgs_skips_invalid_trailing_record() -> None:
    latest = auditor._valid_latest(
        [{"data": "01/10/2026", "valor": "2.5"}, {"data": "bad", "valor": "9"}],
        "data", "valor",
    )
    assert latest == {"data": "01/10/2026", "valor": "2.5"}


@pytest.mark.parametrize(("value", "expected"), [
    (None, None), (True, None), ("n/a", None), ("NaN", None), ("1,25", "1.25"),
])
def test_number_parser_rejects_unusable_values_and_normalizes_decimal_comma(value, expected) -> None:
    result = auditor._number(value)
    assert (str(result) if result is not None else None) == expected


@pytest.mark.parametrize(("value", "expected"), [
    ("202610", "2026-10-01"), ("2026", "2026-01-01"),
    ("24/10/2026", "2026-10-24"), ("20261024", "2026-10-24"),
    ("not-a-date", None), (None, None),
])
def test_date_parser_handles_provider_period_formats(value, expected) -> None:
    result = auditor._date(value)
    assert (result.isoformat() if result else None) == expected


def test_json_adapter_bounds_payload_and_rejects_malformed_json(monkeypatch) -> None:
    monkeypatch.setattr(auditor, "_get", lambda *_args, **_kwargs: b"{broken")
    with pytest.raises(ValueError, match="invalid_source_json"):
        auditor._json("https://example.test")


def test_bounded_audit_get_merges_safe_sidra_encoding_context(monkeypatch) -> None:
    captured: dict[str, object] = {}

    def bounded(_url, **kwargs):
        captured.update(kwargs)
        return types.SimpleNamespace(content=b"[]")

    monkeypatch.setattr(auditor, "get_provider_response_bounded", bounded)
    payload = auditor._get(
        "https://apisidra.ibge.gov.br/values", {"formato": "json"}, 128,
        headers={"Accept-Encoding": "identity"}, capture_decode_context=True,
    )
    assert payload == b"[]"
    assert captured["headers"] == {
        "Accept": "application/json, text/csv, application/vnd.ms-excel, application/zip, */*",
        "Accept-Encoding": "identity",
    }
    assert captured["capture_decode_context"] is True
    assert captured["max_attempts"] == 2


def test_sidra_probe_requests_identity_encoding_and_reports_safe_decode_context(monkeypatch) -> None:
    calls: list[dict[str, object]] = []

    def failed_json(_url, _params, **kwargs):
        calls.append(kwargs)
        raise auditor.ProviderResponseDecodingError(200, "gzip", "identity")

    monkeypatch.setattr(auditor, "_json", failed_json)
    results = auditor._probe_sidra({"sidra": []}, "checked")
    assert len(calls) == len(SIDRA_DATASETS) == len(results)
    assert all(call == {
        "headers": {"Accept-Encoding": "identity"}, "capture_decode_context": True,
    } for call in calls)
    assert all(result["error_code"] == "provider_response_decoding_error" for result in results)
    assert all(result["http_status"] == 200 for result in results)
    assert all(result["content_encoding"] == "gzip" for result in results)
    assert all(result["request_accept_encoding"] == "identity" for result in results)


def test_focus_keeps_distinct_annual_horizons_and_exact_latest_vintages() -> None:
    def response(url, params):
        indicator = params["$filter"].split("'")[1]
        return {"value": [
            {"Indicador": indicator, "DataReferencia": "2026", "baseCalculo": 0, "Data": "2026-10-20", "Mediana": 4.1},
            {"Indicador": indicator, "DataReferencia": "2027", "baseCalculo": 0, "Data": "2026-10-21", "Mediana": 3.9},
            {"Indicador": indicator, "DataReferencia": "2027", "baseCalculo": 1, "Data": "2026-10-22", "Mediana": 8.8},
        ]}
    with patch.object(auditor, "_json", side_effect=response):
        results = auditor._probe_focus({"focus_vintages": []}, "checked")
    annual_ipca = [row for row in results if row["identity"].startswith("focus:IPCA:")]
    assert len(annual_ipca) == 3
    assert {row["source_target"] for row in annual_ipca} == {"2026", "2027"}
    assert any(row["identity"].endswith("|1") for row in annual_ipca)


def test_b3_parser_rejects_corrupt_zip_and_archive_limits() -> None:
    with pytest.raises(zipfile.BadZipFile):
        auditor._parse_b3(b"not-a-zip", {})
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipped:
        for index in range(101):
            zipped.writestr(f"{index}.txt", b"x")
    with pytest.raises(ValueError, match="archive_limits"):
        auditor._parse_b3(archive.getvalue(), {})


def test_b3_empty_http_body_is_unavailable_not_invalid_zip() -> None:
    result = auditor._probe_failure("b3", "2026-10-25T00:00:00Z", auditor.EmptySourceResponseError("empty_http_200_body"))
    assert result["status"] == "source_unavailable"
    assert result["failure_class"] == "source_unavailable"
    with pytest.raises(auditor.EmptySourceResponseError, match="empty_http_200_body"):
        auditor._parse_b3(b"", {})


def test_sidra_zero_dash_is_valid_and_placeholders_are_skipped() -> None:
    rows = auditor._sidra_rows([
        {"D1C": "1", "D3C": "202608", "V": "...", "MC": "30"},
        {"D1C": "1", "D3C": "202607", "V": "-", "MC": "30"},
        {"D1C": "1", "D3C": "202609", "V": "8", "MC": "30"},
    ], {"territory_code": "1"}).observations
    assert rows == [{
        "reference_period": "202609", "value": "8", "unit_code": "30",
        "row": {"D1C": "1", "D3C": "202609", "V": "8", "MC": "30"},
        "latest_source_period": "202609", "unavailable_newer_rows": 0,
    }]
    assert any(item["value"] == "0" for item in rows) is False
    zero = auditor._sidra_rows([{"header": "value"}, {"D1C": "1", "D3C": "202607", "V": "-", "MC": "30"}], {"territory_code": "1"}).observations
    assert zero[0]["value"] == "0"


def test_sidra_rejects_wrong_unit_or_classification_category() -> None:
    body = [{"header": "value"}, {"D1C": "1", "D3C": "202607", "V": "2", "MC": "31", "D4C": "129314"}]
    assert auditor._sidra_rows(body, {"territory_code": "1", "unit_code": "30", "category_id": 129314}).observations == []
    assert auditor._sidra_rows(body, {"territory_code": "1", "unit_code": "31", "category_id": 999}).observations == []


def test_sidra_header_and_bad_shape_are_not_observations() -> None:
    with pytest.raises(ValueError, match="invalid_source_shape"):
        auditor._sidra_rows([], {"territory_code": "1"})


def test_sidra_probe_falls_back_to_last_five_when_latest_is_only_suppressed(monkeypatch) -> None:
    spec = next(iter(SIDRA_DATASETS.values()))
    monkeypatch.setattr(auditor, "SIDRA_DATASETS", {spec.key: spec})
    latest = [{"header": "V"}, {"D1C": "1", "D2C": str(spec.variable_id), "D3C": "202610", "V": "...", "MC": spec.unit_code, "D4C": str(spec.category_id)}]
    fallback = [
        {"header": "V"},
        {"D1C": "1", "D2C": str(spec.variable_id), "D3C": "202610", "V": "...", "MC": spec.unit_code, "D4C": str(spec.category_id)},
        {"D1C": "1", "D2C": str(spec.variable_id), "D3C": "202609", "V": "0", "MC": spec.unit_code, "D4C": str(spec.category_id)},
    ]
    with patch.object(auditor, "_json", side_effect=[latest, fallback]) as fetch:
        result = auditor._probe_sidra({"sidra": []}, "checked")
    assert fetch.call_count == 2
    assert result[0]["status"] == "invalid_source"
    assert result[0]["error_code"] == "newer_sidra_observation_unavailable"
    assert result[0]["source_reference"] == "202609"
    assert result[0]["source_latest_period"] == "202610"
    assert result[0]["source_unavailable_newer_rows"] == 1


def test_sidra_selects_latest_valid_period_only_after_scope_filters_and_marks_newer_placeholders() -> None:
    expected = {"territory_code": "1", "variable_id": 10, "unit_code": "30", "category_id": 5}
    payload = [
        {"header": "value"},
        {"D1C": "1", "D2C": "10", "D3C": "202607", "D4C": "5", "MC": "30", "V": "3.5"},
        {"D1C": "1", "D2C": "10", "D3C": "202608", "D4C": "5", "MC": "30", "V": "..."},
        {"D1C": "1", "D2C": "10", "D3C": "202609", "D4C": "5", "MC": "30", "V": "X"},
        {"D1C": "2", "D2C": "10", "D3C": "202612", "D4C": "5", "MC": "30", "V": "99"},
        {"D1C": "1", "D2C": "10", "D3C": "202611", "D4C": "999", "MC": "30", "V": "98"},
        {"D1C": "1", "D2C": "999", "D3C": "202610", "D4C": "5", "MC": "30", "V": "97"},
    ]
    selection = auditor._sidra_rows(payload, expected)
    rows = selection.observations
    assert len(rows) == 1
    assert rows[0]["reference_period"] == "202607"
    assert rows[0]["value"] == "3.5"
    assert rows[0]["latest_source_period"] == "202609"
    assert rows[0]["unavailable_newer_rows"] == 2


def test_sidra_latest_dash_is_a_valid_zero_and_not_an_older_period() -> None:
    expected = {"territory_code": "1", "variable_id": 10, "unit_code": "30", "category_id": 5}
    rows = auditor._sidra_rows([
        {"D1C": "1", "D2C": "10", "D3C": "202607", "D4C": "5", "MC": "30", "V": "3.5"},
        {"D1C": "1", "D2C": "10", "D3C": "202608", "D4C": "5", "MC": "30", "V": "-"},
    ], expected).observations
    assert len(rows) == 1
    assert rows[0]["reference_period"] == "202608"
    assert rows[0]["value"] == "0"
    assert rows[0]["unavailable_newer_rows"] == 0


def test_sidra_newer_placeholder_keeps_older_comparison_but_cannot_pass_healthy(monkeypatch) -> None:
    spec = next(iter(SIDRA_DATASETS.values()))
    monkeypatch.setattr(auditor, "SIDRA_DATASETS", {spec.key: spec})
    latest = [{"header": "V"}, {
        "D1C": "1", "D2C": str(spec.variable_id), "D3C": "202610",
        "V": "...", "MC": spec.unit_code, "D4C": str(spec.category_id),
    }]
    recent = [
        {"header": "V"},
        {"D1C": "1", "D2C": str(spec.variable_id), "D3C": "202610", "V": "...", "MC": spec.unit_code, "D4C": str(spec.category_id)},
        {"D1C": "1", "D2C": str(spec.variable_id), "D3C": "202609", "V": "X", "MC": spec.unit_code, "D4C": str(spec.category_id)},
        {"D1C": "1", "D2C": str(spec.variable_id), "D3C": "202608", "V": "4.2", "MC": spec.unit_code, "D4C": str(spec.category_id)},
    ]
    db = [{"dataset_key": spec.key, "reference_period": "202608", "value": 4.1, "unit": spec.unit, "available_at": "db-time"}]
    with patch.object(auditor, "_json", side_effect=[latest, recent]):
        result = auditor._probe_sidra({"sidra": db}, "checked")[0]
    assert result["source_reference"] == "202608"
    assert result["source_value"] == "4.2"
    assert result["database_value"] == 4.1
    assert result["database_reference"] == "202608"
    assert result["status"] == "invalid_source"
    assert result["error_code"] == "newer_sidra_observation_unavailable"
    assert result["source_latest_period"] == "202610"
    assert result["source_unavailable_rows"] == 2
    assert result["source_unavailable_newer_rows"] == 2


def test_sidra_response_with_only_out_of_scope_rows_is_invalid_not_healthy(monkeypatch) -> None:
    spec = next(iter(SIDRA_DATASETS.values()))
    monkeypatch.setattr(auditor, "SIDRA_DATASETS", {spec.key: spec})
    wrong_territory = [{"header": "V"}, {
        "D1C": "2", "D2C": str(spec.variable_id), "D3C": "202610",
        "V": "9", "MC": spec.unit_code, "D4C": str(spec.category_id),
    }]
    with patch.object(auditor, "_json", side_effect=[wrong_territory, wrong_territory]):
        result = auditor._probe_sidra({"sidra": []}, "checked")[0]
    assert result["status"] == "invalid_source"
    assert result["error_code"] == "no_valid_sidra_observation"


def test_focus_uses_latest_records_by_target_dimension_and_vintages() -> None:
    source_records = [
        {"Indicador": "IPCA", "Data": "2026-10-20", "DataReferencia": "2027", "baseCalculo": 0, "Mediana": 4.1},
        {"Indicador": "IPCA", "Data": "2026-10-20", "DataReferencia": "2028", "baseCalculo": 0, "Mediana": 3.9},
    ]
    saved = [
        {"series_key": "IPCA", "available_at": "2026-10-20T12:00:00Z", "raw_value_json": row}
        for row in source_records
    ]
    with patch.object(auditor, "_json", return_value={"value": source_records}):
        result = auditor._probe_focus({"focus_vintages": saved}, "2026-10-24T12:00:00Z")
    annual = [row for row in result if row["identity"].startswith("focus:IPCA:")]
    assert len(annual) == 2
    assert {row["status"] for row in annual} == {"matched"}


def test_focus_prefers_current_storage_and_reports_vintage_divergence() -> None:
    source = {"value": [{
        "Indicador": "IPCA", "Data": "2026-10-16", "DataReferencia": "2027",
        "baseCalculo": 0, "Mediana": 4.2,
    }]}

    def fake_json(url, params):
        if "ExpectativasMercadoAnuais" in url and params["$filter"] == "Indicador eq 'IPCA'":
            return source
        return {"value": []}

    identity = {"Indicador": "IPCA", "Data": "2026-10-16", "DataReferencia": "2027",
                "baseCalculo": 0, "Suavizada": "N", "Mediana": 4.2}
    vintage = {**identity, "Data": "2026-10-02", "Mediana": 4.1}
    with patch.object(auditor, "_json", side_effect=fake_json):
        result = auditor._probe_focus({
            "focus": [{"indicator": "IPCA", "date": "2026-10-16", "data_json": identity, "fetched_at": "capture-current"}],
            "focus_vintages": [{"series_key": "IPCA", "raw_value_json": vintage, "available_at": "capture-vintage"}],
        }, "2026-10-24T12:00:00Z")
    annual = next(row for row in result if row.get("identity") == "focus:IPCA:IPCA|2027|0")
    assert annual["status"] == "source_newer"
    assert annual["comparison_basis"] == "focus_vintages"
    assert annual["database_storage_divergence"] is True
    assert annual["database_vintage_reference"] == "2026-10-02"


def test_focus_ignores_observations_after_snapshot_cutoff() -> None:
    future = {"Indicador": "IPCA", "Data": "2026-10-25", "DataReferencia": "2027",
              "baseCalculo": 0, "Mediana": 4.2}
    with patch.object(auditor, "_json", return_value={"value": [future]}):
        result = auditor._probe_focus({"focus": [], "focus_vintages": []}, "2026-10-24T23:00:00Z")
    assert not any(row.get("source_reference") == "2026-10-25" for row in result)


def test_focus_12m_requires_exact_filters_and_flags_missing_database_rows() -> None:
    focus_rows = []

    def fake_json(url, params):
        if "Inflacao12Meses" in url:
            assert params["$filter"] == "Indicador eq 'IPCA' and Suavizada eq 'S' and baseCalculo eq 0"
            return {"value": [{"Indicador": "IPCA", "Data": "2026-10-20", "DataReferencia": "2027-10", "baseCalculo": 0, "Suavizada": "S", "Mediana": 4.0}]}
        indicator = next(key for key, value in auditor.FOCUS_ANNUAL.items() if value in params["$filter"])
        return {"value": [{"Indicador": auditor.FOCUS_ANNUAL[indicator], "Data": "2026-10-20", "DataReferencia": "2027", "baseCalculo": 0, "Mediana": 4.0}]}

    with patch.object(auditor, "_json", side_effect=fake_json):
        results = auditor._probe_focus({"focus_vintages": focus_rows}, "2026-10-24T12:00:00Z")
    focus12 = next(item for item in results if item["identity"].startswith("focus:IPCA_12M"))
    assert focus12["status"] == "database_missing"


def test_focus_12m_compares_only_latest_survey_and_uses_target_tiebreak_for_identity() -> None:
    rolling_source = [
        {"Indicador": "IPCA", "Data": "2026-10-22", "DataReferencia": "2026-12",
         "baseCalculo": 0, "Suavizada": "S", "Mediana": 4.0},
        {"Indicador": "IPCA", "Data": "2026-10-23", "DataReferencia": "2026-11",
         "baseCalculo": 0, "Suavizada": "S", "Mediana": 4.1},
        {"Indicador": "IPCA", "Data": "2026-10-23", "DataReferencia": "2026-12",
         "baseCalculo": 0, "Suavizada": "S", "Mediana": 4.2},
    ]

    def fake_json(url, _params):
        return {"value": rolling_source} if "Inflacao12Meses" in url else {"value": []}

    unrelated_latest_database_target = {
        "Indicador": "IPCA", "Data": "2026-10-24", "DataReferencia": "2026-11",
        "baseCalculo": 0, "Suavizada": "S", "Mediana": 4.1,
    }
    with patch.object(auditor, "_json", side_effect=fake_json):
        results = auditor._probe_focus({"focus": [{
            "indicator": auditor.FOCUS_12M, "data_json": unrelated_latest_database_target,
            "fetched_at": "latest-database-time",
        }]}, "2026-10-24T12:00:00Z")
    rolling = [row for row in results if row["identity"].startswith(f"focus:{auditor.FOCUS_12M}:")]
    assert len(rolling) == 1
    assert rolling[0]["identity"] == f"focus:{auditor.FOCUS_12M}:IPCA|2026-12|0|S"
    assert rolling[0]["source_reference"] == "2026-10-23"
    assert rolling[0]["source_value"] == "4.2"
    assert rolling[0]["status"] == "database_missing"


def test_focus_invalid_json_is_reported_per_indicator_not_hidden() -> None:
    with patch.object(auditor, "_json", return_value={"wrong": []}):
        results = auditor._probe_focus({"focus_vintages": []}, "checked")
    assert len(results) == 6
    assert all(row["status"] == "source_unavailable" for row in results)


def test_anbima_independent_workbook_probe_compares_every_numeric_series(monkeypatch) -> None:
    class Worksheet:
        def to_python(self):
            return [
                ["Data de Referência", "IMA-B", "IMA-B 5"],
                ["2026-10-23", 100.25, 99.5],
                ["2026-10-24", 100.5, 99.75],
            ]

    class Workbook:
        def __init__(self):
            self.sheet_names = ["IMA-B"]

        def get_sheet_by_name(self, _name):
            return Worksheet()

    class Calamine:
        @staticmethod
        def from_filelike(_stream):
            return Workbook()

    monkeypatch.setitem(__import__("sys").modules, "python_calamine", types.SimpleNamespace(CalamineWorkbook=Calamine))
    monkeypatch.setattr(auditor, "_get", lambda *_args, **_kwargs: b"bounded-xls-content")
    database = {"anbima": [
        {"sheet_name": "ima_b", "row_index": 1, "date": "2026-10-24", "fetched_at": "db-time",
         "data_json": {"Data de Referência": "2026-10-24", "IMA-B": 100.5, "IMA-B 5": 99.75}},
    ]}
    results = auditor._probe_anbima(database, "checked")
    assert len(results) == 2
    assert {row["status"] for row in results} == {"matched"}
    assert {row["identity"] for row in results} == {"anbima:IMA-B:IMA-B", "anbima:IMA-B:IMA-B 5"}


def test_anbima_unsupported_xls_parser_returns_error_not_success(monkeypatch) -> None:
    monkeypatch.setattr(auditor, "_get", lambda *_args, **_kwargs: b"bad workbook")
    class BrokenCalamine:
        @staticmethod
        def from_filelike(_stream):
            raise ValueError("bad xls")
    monkeypatch.setitem(__import__("sys").modules, "python_calamine", types.SimpleNamespace(CalamineWorkbook=BrokenCalamine))
    result = auditor._probe_anbima({}, "checked")
    assert result == [{"identity": "anbima:IMA-B", "status": "source_unavailable", "error_code": "ValueError", "source_checked_at": "checked"}]


def test_treasury_probe_compares_all_published_prices_and_yields(monkeypatch) -> None:
    today = datetime.now(timezone.utc).date()
    maturity = today.replace(year=today.year + 5).strftime("%d/%m/%Y")
    base_date = today.strftime("%d/%m/%Y")
    db_base = today.isoformat()
    csv_bytes = (
        b"Tipo Titulo;Data Vencimento;Data Base;Taxa Compra Manha;Taxa Venda Manha;PU Compra Manha;PU Venda Manha;PU Base Manha\n"
        + f"Tesouro Prefixado;{maturity};{base_date};11,1;11,2;900,1;901,2;899,0\n".encode()
        + f"Tesouro Prefixado;01/01/2020;{base_date};11,1;11,2;900,1;901,2;899,0\n".encode()
    )
    saved = {
        "name": "Tesouro Prefixado", "maturityDate": maturity,
        "_db_base_date": db_base, "_db_fetched_at": "db-time",
        "buyRate": 11.1, "sellRate": 11.2, "buyPrice": 900.1,
        "sellPrice": 901.2, "basePrice": 899.0,
    }
    monkeypatch.setattr(auditor, "_get", lambda *_args, **_kwargs: csv_bytes)
    result = auditor._probe_treasury({"treasury": [{"data_json": saved, "base_date": db_base, "fetched_at": "db-time"}]}, "checked")
    assert len(result) == 5
    assert all(row["status"] == "matched" for row in result)
    assert {row["identity"].rsplit(":", 1)[-1] for row in result} == {
        "buy_rate", "sell_rate", "buy_price", "sell_price", "base_price",
    }


def test_treasury_probe_marks_new_active_instrument_database_missing(monkeypatch) -> None:
    today = datetime.now(timezone.utc).date()
    maturity = today.replace(year=today.year + 5).strftime("%d/%m/%Y")
    base_date = today.strftime("%d/%m/%Y")
    body = f"Tipo Titulo;Data Vencimento;Data Base;Taxa Venda Manha\nTesouro Prefixado;{maturity};{base_date};11,2\n".encode()
    monkeypatch.setattr(auditor, "_get", lambda *_args, **_kwargs: body)
    result = auditor._probe_treasury({"treasury": []}, "checked")
    assert result[0]["status"] == "database_missing"
    assert result[0]["identity"].endswith(":buy_rate")


def test_sgs_probe_visits_all_catalog_series_without_production_fetchers() -> None:
    body = [{"data": "01/09/2026", "valor": "0.82"}]
    tr_body = [{"data": "01/09/2026", "dataFim": "01/10/2026", "valor": "0.82"}]
    with patch.object(
        auditor, "_json",
        side_effect=lambda url, *_args, **_kwargs: tr_body if ".226/" in url else body,
    ) as get_json:
        result = auditor._probe_sgs({"sgs": []}, "2026-10-24T12:00:00Z")
    assert len(result) == len(SGS_CODES)
    assert get_json.call_count == len(SGS_CODES) + 1
    assert all(item["status"] == "database_missing" for item in result)


def test_sgs_tr_probe_compares_complete_period_cohort_including_future_end(monkeypatch) -> None:
    monkeypatch.setattr(auditor, "SGS_CODES", (226,))
    source = [
        {"data": "22/10/2026", "dataFim": "21/11/2026", "valor": "0.1690"},
        {"data": "22/10/2026", "dataFim": "22/11/2026", "valor": "0.1700"},
        {"data": "21/10/2026", "dataFim": "20/11/2026", "valor": "0.1710"},
    ]
    db = {"tr_periods": [
        {"period_start": "2026-10-22", "period_end": "2026-11-21", "value": 0.169},
        {"period_start": "2026-10-22", "period_end": "2026-11-22", "value": 0.17},
    ]}
    with patch.object(auditor, "_json", return_value=source):
        result = auditor._probe_sgs(db, "2026-10-25T12:00:00Z")
    assert result[0]["status"] == "matched"
    assert result[0]["source_reference"] == "2026-10-22"
    assert len(result[0]["source_periods"]) == 2


def test_sgs_tr_future_starts_use_bounded_fallback_and_match_past_start_future_end(monkeypatch) -> None:
    monkeypatch.setattr(auditor, "SGS_CODES", (226,))
    future = [{"data": "31/10/2026", "dataFim": "30/11/2026", "valor": "0.18"}]
    fallback = [
        {"data": "22/10/2026", "dataFim": "21/11/2026", "valor": "0.169"},
        {"data": "22/10/2026", "dataFim": "22/11/2026", "valor": "0.17"},
    ]
    database = {"tr_periods": [
        {"period_start": "2026-10-22", "period_end": "2026-11-21", "value": 0.169},
        {"period_start": "2026-10-22", "period_end": "2026-11-22", "value": 0.17},
    ]}
    with patch.object(auditor, "_json", side_effect=[future, fallback, fallback]) as fetch:
        result = auditor._probe_sgs(database, "2026-10-25T12:00:00Z")[0]
    assert fetch.call_count == 3
    assert fetch.call_args_list[1].args[1] == {
        "formato": "json", "dataInicial": "26/08/2026", "dataFinal": "25/10/2026"
    }
    assert fetch.call_args_list[2].args[1]["dataInicial"] == "22/10/2026"
    assert fetch.call_args_list[2].args[1]["dataFinal"] == "22/10/2026"
    assert result["status"] == "matched"
    assert result["source_reference"] == "2026-10-22"
    assert result["source_future_start_count"] == 1
    assert result["warning_code"] == "bounded_tr_history_fallback"


def test_sgs_tr_future_only_and_empty_fallback_are_inconclusive_not_database_missing(monkeypatch) -> None:
    monkeypatch.setattr(auditor, "SGS_CODES", (226,))
    future = [{"data": "31/10/2026", "dataFim": "30/11/2026", "valor": "0.18"}]
    with patch.object(auditor, "_json", side_effect=[future, []]) as fetch:
        result = auditor._probe_sgs({"tr_periods": []}, "2026-10-25T12:00:00Z")[0]
    assert fetch.call_count == 2
    assert result["status"] == "source_anomaly_inconclusive"
    assert result["error_code"] == "no_eligible_published_period"
    assert result["warning_code"] == "future_tr_period_starts_excluded"
    assert result["status"] != "database_missing"


def test_sgs_tr_future_only_fallback_failure_is_source_unavailable(monkeypatch) -> None:
    monkeypatch.setattr(auditor, "SGS_CODES", (226,))
    future = [{"data": "31/10/2026", "dataFim": "30/11/2026", "valor": "0.18"}]
    with patch.object(auditor, "_json", side_effect=[future, TimeoutError("source timeout")]):
        result = auditor._probe_sgs({"tr_periods": []}, "2026-10-25T12:00:00Z")[0]
    assert result["status"] == "source_unavailable"


def test_sgs_tr_eligible_start_with_future_end_does_not_trigger_fallback(monkeypatch) -> None:
    monkeypatch.setattr(auditor, "SGS_CODES", (226,))
    source = [{"data": "22/10/2026", "dataFim": "22/11/2026", "valor": "0.17"}]
    database = {"tr_periods": [
        {"period_start": "2026-10-22", "period_end": "2026-11-22", "value": 0.17}
    ]}
    with patch.object(auditor, "_json", side_effect=[source, source]) as fetch:
        result = auditor._probe_sgs(database, "2026-10-25T12:00:00Z")[0]
    assert fetch.call_count == 2
    assert result["status"] == "matched"


@pytest.mark.parametrize("database", [{"tr_periods": []}, {"tr_periods": [
    {"period_start": "2026-10-22", "period_end": "2026-11-21", "value": 0.169},
    {"period_start": "2026-10-22", "period_end": "2026-11-22", "value": 0.17},
]}])
def test_sgs_tr_empty_exact_cohort_is_inconclusive_not_missing_or_matched(monkeypatch, database) -> None:
    monkeypatch.setattr(auditor, "SGS_CODES", (226,))
    initial = [
        {"data": "22/10/2026", "dataFim": "21/11/2026", "valor": "0.169"},
        {"data": "22/10/2026", "dataFim": "22/11/2026", "valor": "0.17"},
    ]
    with patch.object(auditor, "_json", side_effect=[initial, []]):
        result = auditor._probe_sgs(database, "2026-10-25T12:00:00Z")[0]
    assert result["status"] == "source_anomaly_inconclusive"
    assert result["error_code"] == "tr_period_cohort_missing_or_changed_during_audit"
    assert result["source_candidate_period_count"] == 2


def test_sgs_tr_exact_cohort_with_wrong_start_is_inconclusive(monkeypatch) -> None:
    monkeypatch.setattr(auditor, "SGS_CODES", (226,))
    initial = [{"data": "22/10/2026", "dataFim": "22/11/2026", "valor": "0.17"}]
    changed = [{"data": "21/10/2026", "dataFim": "22/11/2026", "valor": "0.17"}]
    with patch.object(auditor, "_json", side_effect=[initial, changed]):
        result = auditor._probe_sgs({"tr_periods": []}, "2026-10-25T12:00:00Z")[0]
    assert result["status"] == "source_anomaly_inconclusive"
    assert result["error_code"] == "tr_period_cohort_missing_or_changed_during_audit"


def test_sgs_tr_exact_cohort_subset_is_source_disagreement(monkeypatch) -> None:
    monkeypatch.setattr(auditor, "SGS_CODES", (226,))
    initial = [
        {"data": "22/10/2026", "dataFim": "21/11/2026", "valor": "0.169"},
        {"data": "22/10/2026", "dataFim": "22/11/2026", "valor": "0.17"},
    ]
    exact_subset = [initial[0]]
    with patch.object(auditor, "_json", side_effect=[initial, exact_subset]):
        result = auditor._probe_sgs({"tr_periods": []}, "2026-10-25T12:00:00Z")[0]
    assert result["status"] == "source_cohort_disagreement"
    assert result["error_code"] == "tr_period_cohort_changed_during_audit"


def test_sgs_tr_valid_confirmed_cohort_can_still_prove_database_missing(monkeypatch) -> None:
    monkeypatch.setattr(auditor, "SGS_CODES", (226,))
    exact = [{"data": "22/10/2026", "dataFim": "22/11/2026", "valor": "0.17"}]
    with patch.object(auditor, "_json", side_effect=[exact, exact]):
        result = auditor._probe_sgs({"tr_periods": []}, "2026-10-25T12:00:00Z")[0]
    assert result["status"] == "database_missing"
    assert result["source_periods"] == [("2026-11-22", "0.17")]


def test_sgs_tr_conflicting_full_identity_in_exact_cohort_is_invalid_source(monkeypatch) -> None:
    monkeypatch.setattr(auditor, "SGS_CODES", (226,))
    initial = [{"data": "22/10/2026", "dataFim": "22/11/2026", "valor": "0.17"}]
    conflicting = [initial[0], {**initial[0], "valor": "0.18"}]
    with patch.object(auditor, "_json", side_effect=[initial, conflicting]):
        result = auditor._probe_sgs({"tr_periods": []}, "2026-10-25T12:00:00Z")[0]
    assert result["status"] == "invalid_source"
    assert result["error_code"] == "conflicting_tr_period_duplicate"


@pytest.mark.parametrize("stage", ["initial", "fallback", "exact"])
@pytest.mark.parametrize("malformed", [
    [{"data": "22/10/2026", "valor": "0.17"}],
    [{"data": "not-a-date", "dataFim": "22/11/2026", "valor": "0.17"}],
    [{"data": "22/10/2026", "dataFim": "22/11/2026", "valor": "NaN"}],
    [{"data": "22/10/2026", "dataFim": "22/10/2026", "valor": "0.17"}],
    [{"data": "2026", "dataFim": "22/11/2026", "valor": "0.17"}],
    [{"data": "202610", "dataFim": "22/11/2026", "valor": "0.17"}],
    [{"data": "2026-10-22", "dataFim": "22/11/2026", "valor": "0.17"}],
    [{"data": "22/10/2026T00:00:00", "dataFim": "22/11/2026", "valor": "0.17"}],
    [{"data": "22/10/2026garbage", "dataFim": "22/11/2026", "valor": "0.17"}],
    [{"data": " 22/10/2026", "dataFim": "22/11/2026", "valor": "0.17"}],
    [{"data": "۲۲/۱۰/۲۰۲۶", "dataFim": "22/11/2026", "valor": "0.17"}],
    [{"data": "29/02/2023", "dataFim": "22/11/2026", "valor": "0.17"}],
    [{"data": "22/10/2026", "dataFim": "31/04/2027", "valor": "0.17"}],
    [{"data": "22/10/2026", "dataFim": "2027", "valor": "0.17"}],
    [
        {"data": "22/10/2026", "dataFim": "22/11/2026", "valor": "0.17"},
        {"data": "22/10/2026", "dataFim": "22/11/2026", "valor": "0.18"},
    ],
])
def test_sgs_tr_every_source_stage_strictly_rejects_malformed_payload(
    monkeypatch, stage, malformed
) -> None:
    monkeypatch.setattr(auditor, "SGS_CODES", (226,))
    future = [{"data": "31/10/2026", "dataFim": "30/11/2026", "valor": "0.18"}]
    valid = [{"data": "22/10/2026", "dataFim": "22/11/2026", "valor": "0.17"}]
    responses = {
        "initial": [malformed],
        "fallback": [future, malformed],
        "exact": [valid, malformed],
    }[stage]
    with patch.object(auditor, "_json", side_effect=responses) as fetch:
        result = auditor._probe_sgs({"tr_periods": []}, "2026-10-25T12:00:00Z")[0]
    assert result["status"] == "invalid_source"
    assert result["error_code"].startswith((
        "missing_tr_period_date", "invalid_tr_period_interval",
        "invalid_tr_period_value", "conflicting_tr_period_duplicate",
    ))
    assert fetch.call_count == {"initial": 1, "fallback": 2, "exact": 2}[stage]


def test_sgs_tr_valid_row_mixed_with_malformed_row_is_invalid_without_fallback(monkeypatch) -> None:
    monkeypatch.setattr(auditor, "SGS_CODES", (226,))
    mixed = [
        {"data": "22/10/2026", "dataFim": "22/11/2026", "valor": "0.17"},
        {"data": "23/10/2026", "valor": "0.18"},
    ]
    with patch.object(auditor, "_json", return_value=mixed) as fetch:
        result = auditor._probe_sgs({"tr_periods": []}, "2026-10-25T12:00:00Z")[0]
    assert result["status"] == "invalid_source"
    assert result["error_code"] == "missing_tr_period_date"
    fetch.assert_called_once()


@pytest.mark.parametrize("value,expected", [
    ("29/02/2024", date(2024, 2, 29)),
    ("31/12/2026", date(2026, 12, 31)),
    ("29/02/2023", None),
    ("31/04/2026", None),
    ("2026", None),
    ("202610", None),
    ("2026-10-22", None),
    ("22/10/2026tail", None),
    ("22/10/2026T00:00:00", None),
    (" 22/10/2026", None),
    ("２２/１０/２０２６", None),
    (None, None),
    (20261022, None),
    (True, None),
])
def test_tr_source_date_accepts_only_valid_full_bcb_day_month_year(value, expected) -> None:
    assert auditor._tr_source_date(value) == expected


@pytest.mark.parametrize("stage", ["initial", "fallback", "exact"])
@pytest.mark.parametrize("malformed_envelope", [
    {"error": "provider error"},
    "not-json-array",
    ["row"],
    [None],
    [123],
    [True],
    [[]],
    [
        {"data": "22/10/2026", "dataFim": "22/11/2026", "valor": "0.17"},
        None,
    ],
])
def test_sgs_tr_raw_payload_shape_is_validated_at_every_stage(
    monkeypatch, stage, malformed_envelope
) -> None:
    monkeypatch.setattr(auditor, "SGS_CODES", (226,))
    future = [{"data": "31/10/2026", "dataFim": "30/11/2026", "valor": "0.18"}]
    current = [{"data": "22/10/2026", "dataFim": "22/11/2026", "valor": "0.17"}]
    responses = {
        "initial": [malformed_envelope],
        "fallback": [future, malformed_envelope],
        "exact": [current, malformed_envelope],
    }[stage]
    with patch.object(auditor, "_json", side_effect=responses) as fetch:
        result = auditor._probe_sgs({"tr_periods": []}, "2026-10-25T12:00:00Z")[0]
    assert result["status"] == "invalid_source"
    assert result["error_code"] == (
        "invalid_tr_period_payload_shape"
        if isinstance(malformed_envelope, (dict, str))
        else "invalid_tr_period_row"
    )
    assert fetch.call_count == {"initial": 1, "fallback": 2, "exact": 2}[stage]


def test_sgs_tr_raw_validator_runs_before_generic_row_adapter(monkeypatch) -> None:
    monkeypatch.setattr(auditor, "SGS_CODES", (226,))
    valid = [{"data": "22/10/2026", "dataFim": "22/11/2026", "valor": "0.17"}]
    monkeypatch.setattr(auditor, "_source_rows", lambda *_: pytest.fail("generic row adapter called"))
    with patch.object(auditor, "_json", side_effect=[valid, valid]):
        result = auditor._probe_sgs({"tr_periods": []}, "2026-10-25T12:00:00Z")[0]
    assert result["status"] == "database_missing"


def test_sgs_probe_unexpected_internal_failure_is_not_source_unavailable(monkeypatch) -> None:
    monkeypatch.setattr(auditor, "SGS_CODES", (226,))
    with patch.object(auditor, "_json", side_effect=RuntimeError("unexpected adapter fault")):
        result = auditor._probe_sgs({"tr_periods": []}, "2026-10-25T12:00:00Z")[0]
    assert result["status"] == "auditor_internal_error"


def test_sgs_future_rows_use_bounded_historical_fallback_and_warn_nonblocking(monkeypatch) -> None:
    code = SGS_CODES[0]
    monkeypatch.setattr(auditor, "SGS_CODES", (code,))
    future = [{"data": "31/10/2026", "valor": "13.75"}, {"data": "01/11/2026", "valor": "13.75"}]
    history = [{"data": "01/09/2026", "valor": "0.04"}]
    with patch.object(auditor, "_json", side_effect=[future, history]) as fetch:
        result = auditor._probe_sgs({"sgs": [{"series_code": code, "date": "2026-09-01", "value": 0.04}]}, "2026-10-25T01:00:00Z")
    assert fetch.call_count == 2
    assert fetch.call_args_list[1].args[1]["dataFinal"] == "25/10/2026"
    assert result[0]["source_reference"] == "01/09/2026"
    assert result[0]["comparison_status"] == "matched"
    assert result[0]["status"] == "matched"
    assert result[0]["warning_code"] == "future_source_observations_excluded"
    assert result[0]["source_future_observation_count"] == 2


def test_sgs_future_only_is_inconclusive_not_a_false_source_newer() -> None:
    code = SGS_CODES[0]
    with patch.object(auditor, "SGS_CODES", (code,)), patch.object(
        auditor, "_json", side_effect=[[{"data": "31/10/2026", "valor": "13.75"}], []],
    ):
        result = auditor._probe_sgs({"sgs": [{"series_code": code, "date": "2026-09-01", "value": 0.04}]}, "2026-10-25T01:00:00Z")
    assert result[0]["status"] == "source_anomaly_inconclusive"
    assert result[0]["error_code"] == "future_source_observations_without_valid_history"
    assert result[0].get("comparison_status") != "source_newer"


def test_provider_rate_limit_is_typed_and_exposes_only_retry_delay() -> None:
    import httpx

    response = httpx.Response(429, headers={"Retry-After": "75"}, request=httpx.Request("GET", "https://source.example"))
    error = httpx.HTTPStatusError("limited", request=response.request, response=response)
    result = auditor._unavailable_result("source:test", "checked", error)
    assert result["status"] == "source_unavailable"
    assert result["error_code"] == "source_rate_limited"
    assert result["retry_after_seconds"] == 75
    assert "source.example" not in str(result)


def test_treasury_csv_latest_per_bond_and_locale_safe_numeric_values() -> None:
    raw = (
        b"Tipo Titulo;Data Vencimento;Data Base;Taxa Venda Manha\n"
        b"Tesouro Prefixado;01/01/2029;23/10/2026;12,34\n"
        b"Tesouro Prefixado;01/01/2029;24/10/2026;12,50\n"
    )
    result = auditor._parse_treasury_csv(raw)
    assert result[("Tesouro Prefixado", "01/01/2029")]["Data Base"] == "24/10/2026"
    assert auditor._number(result[("Tesouro Prefixado", "01/01/2029")]["Taxa Venda Manha"]) == auditor.Decimal("12.50")


def test_b3_parser_rejects_dtd_and_extracts_official_symbol_rate() -> None:
    identity = {"DI1F30": {"maturity": "2030-01-02", "security_id": "ID-1"}}
    xml = b'''<Document xmlns="urn:bvmf.217.01.xsd"><PricRpt><SctyId><TckrSymb>DI1F30</TckrSymb></SctyId><FinInstrmAttrbts><AdjstdQtTax>12.345</AdjstdQtTax></FinInstrmAttrbts></PricRpt></Document>'''
    assert auditor._parse_b3_xml(xml, identity) == [{"symbol": "DI1F30", "rate": "12.345", "maturity": "2030-01-02", "security_id": None, "trade_date": None}]
    with pytest.raises(ValueError, match="dtd_forbidden"):
        auditor._parse_b3_xml(b"<!DOCTYPE x [<!ENTITY a 'b'>]><x/>", identity)


def test_b3_probe_compares_latest_curve_and_flags_active_missing_contract(monkeypatch) -> None:
    import source_audit.auditor as implementation

    today = datetime.now(timezone.utc).date()
    trade_day = next(today - timedelta(days=offset) for offset in range(5) if (today - timedelta(days=offset)).weekday() < 5)
    trade_date = trade_day.isoformat()
    symbol = "DI1F99"
    identity = {"snapshot_date": trade_date, "report_date": trade_date, "symbol": symbol,
                "security_id": "SEC-99", "maturity": today.replace(year=today.year + 5).isoformat(),
                "trading_start": trade_date, "trading_end": None}
    xml = f'''<Document xmlns="{implementation._B3_NS}"><PricRpt><TradDt><Dt>{trade_date}</Dt></TradDt><SctyId><TckrSymb>{symbol}</TckrSymb></SctyId><FinInstrmId><OthrId><Id>SEC-99</Id></OthrId></FinInstrmId><FinInstrmAttrbts><AdjstdQtTax>12.345</AdjstdQtTax></FinInstrmAttrbts></PricRpt></Document>'''.encode()
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr("quotes.xml", xml)
    monkeypatch.setattr(implementation, "_get", lambda *_args, **_kwargs: archive.getvalue())
    monkeypatch.setattr(implementation.time, "sleep", lambda _seconds: None)
    database = {
        "b3_identity": [identity],
        "b3_di": [{"symbol": symbol, "trade_date": trade_date, "maturity": identity["maturity"], "rate": 12.345, "fetched_at": "db-time"},
                   {"symbol": "DI1F98", "trade_date": trade_date, "maturity": identity["maturity"], "rate": 12.0}],
    }
    result = implementation._probe_b3(database, "checked")
    assert next(row for row in result if row["identity"].startswith("b3_di:DI1F99"))["status"] == "matched"
    assert next(row for row in result if row["identity"].startswith("b3_di:DI1F98"))["error_code"] == "active_contract_missing_from_latest_curve"


def test_independent_sgs_adapter_does_not_call_ingestion_parser_or_cache(monkeypatch) -> None:
    import datafetchers.bcb_sgs as production

    monkeypatch.setattr(production, "fetch_sgs_batch", lambda *_args, **_kwargs: pytest.fail("ingestion called"))
    monkeypatch.setattr(production, "_parse_sgs_payload", lambda *_args, **_kwargs: pytest.fail("ingestion parser called"), raising=False)
    def independent_response(url, *_args, **_kwargs):
        if ".226/" in url:
            return [{"data": "23/10/2026", "dataFim": "22/11/2026", "valor": "0"}]
        return [{"data": "23/10/2026", "valor": "0"}]

    monkeypatch.setattr(auditor, "_json", independent_response)
    result = auditor._probe_sgs({"sgs": []}, "checked")
    assert len(result) == len(SGS_CODES)
    assert all(row["status"] == "database_missing" for row in result)


def test_b3_archive_checks_uncompressed_size_before_reading_members() -> None:
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr("bad.xml", b"<x/>")
    with patch.object(auditor, "MAX_BINARY_BYTES", 1), pytest.raises(ValueError, match="archive_member_limit"):
        auditor._parse_b3(archive.getvalue(), {})


def test_report_markdown_never_includes_environment_secrets() -> None:
    report = {
        "status": "degraded", "generated_at": "now", "database_snapshot_at": "then",
        "coverage": {"checked": 0, "complete": False}, "sources": {},
    }
    text = auditor.render_markdown(report)
    assert "Authorization" not in text and "Bearer" not in text
    assert "auditoria" in text


def test_report_degraded_if_any_family_probe_fails(monkeypatch) -> None:
    monkeypatch.setattr(auditor, "_probe_sgs", lambda *_: [{"identity": "s", "status": "source_unavailable"}])
    monkeypatch.setattr(auditor, "_probe_focus", lambda *_: [{"identity": "f", "status": "matched"}] * 6)
    monkeypatch.setattr(auditor, "_probe_sidra", lambda *_: [{"identity": "i", "status": "matched"}] * 5)
    monkeypatch.setattr(auditor, "_probe_b3", lambda *_: [{"identity": "b", "status": "matched"}])
    monkeypatch.setattr(auditor, "_probe_anbima", lambda *_: [{"identity": "a", "status": "matched"}])
    monkeypatch.setattr(auditor, "_probe_treasury", lambda *_: [{"identity": "t", "status": "matched"}])
    report = auditor.run_audit({"database": {}}, clock=datetime(2026, 10, 24, tzinfo=timezone.utc))
    assert report["status"] == "degraded"
    assert report["coverage"]["expected_static"] == 75


def test_complete_source_inventory_is_healthy_only_when_all_dynamic_sources_match(monkeypatch) -> None:
    monkeypatch.setattr(auditor, "_probe_sgs", lambda *_: [{"identity": f"bcb_sgs:{code}", "status": "matched"} for code in SGS_CODES])
    monkeypatch.setattr(auditor, "_probe_focus", lambda *_: _matched_focus_identity_rows())
    monkeypatch.setattr(auditor, "_probe_sidra", lambda *_: [{"identity": f"ibge_sidra:{spec.key}", "status": "matched"} for spec in SIDRA_DATASETS.values()])
    monkeypatch.setattr(auditor, "_probe_b3", lambda *_: [{"identity": "b3_di:DI1", "status": "matched"}])
    monkeypatch.setattr(auditor, "_probe_anbima", lambda *_: [{"identity": "anbima:IMA-B:IMA-B", "status": "matched"}])
    monkeypatch.setattr(auditor, "_probe_treasury", lambda *_: [{"identity": "tesouro:Tesouro Prefixado:2030:buy_rate", "status": "matched"}])
    report = auditor.run_audit({
        "request_provenance": _verified_snapshot_request(),
        "database": {**_database_focus_rows(), "audit_limits": [{"focus_omitted": 0, "anbima_omitted": 0}]},
    })
    assert report["status"] == "healthy"
    assert report["coverage"]["complete"] is True
    assert report["coverage"]["counts_by_source"] == {
        "sgs": len(SGS_CODES), "focus": 51, "sidra": 5, "b3_di": 1, "anbima": 1, "treasury": 1,
    }


def test_candidate_delivery_does_not_clear_primary_source_incident(monkeypatch) -> None:
    monkeypatch.setattr(auditor, "_probe_sgs", lambda *_: [{"identity": f"bcb_sgs:{code}", "status": "matched"} for code in SGS_CODES])
    monkeypatch.setattr(auditor, "_probe_focus", lambda *_: _matched_focus_identity_rows())
    monkeypatch.setattr(auditor, "_probe_sidra", lambda *_: [{"identity": f"ibge_sidra:{spec.key}", "status": "matched"} for spec in SIDRA_DATASETS.values()])
    monkeypatch.setattr(auditor, "_probe_b3", lambda *_: [{"identity": "b3_di:DI1", "status": "matched"}])
    monkeypatch.setattr(auditor, "_probe_anbima", lambda *_: [{"identity": "anbima:IMA-B:IMA-B", "status": "matched"}])
    monkeypatch.setattr(auditor, "_probe_treasury", lambda *_: [{"identity": "tesouro:Tesouro Prefixado:2030:buy_rate", "status": "matched"}])
    report = auditor.run_audit({
        "request_provenance": _verified_snapshot_request(),
        "database": {
            **_database_focus_rows(),
            "audit_limits": [{"focus_omitted": 0, "anbima_omitted": 0}],
            "source_extractions": [{
                "extraction_id": "candidate-operation-1", "source": "bcb_sgs",
                "indicator": "433", "status": "success", "network_called": 1,
                "error_code": None, "retry_not_before": None,
            }],
                "source_acquisition_commits": [{
                    "extraction_id": "candidate-operation-1", "selected_route": "candidate",
                    "candidate_id": "bcb_sgs:csv:433", "observation_count": 1,
            }],
            "source_acquisition_attempts": [{
                "extraction_id": "candidate-operation-1", "route": "primary",
                "status": "network_error", "error_code": "ReadTimeout",
                "error_category": "network_timeout",
            }],
            "source_observation_origins": [{
                "extraction_id": "candidate-operation-1", "source": "bcb_sgs",
                "contract_id": "sgs:433", "reference_date": "2026-10-25",
                "route": "candidate", "candidate_id": "bcb_sgs:csv:433",
                "captured_at": "2026-10-26T00:00:00+00:00",
            }],
        },
    })

    assert report["status"] == "healthy"
    assert report["needs_attention"] is True
    assert "primary_source_degraded_after_candidate_delivery" in report["attention_reasons"]
    provenance = report["provenance"]
    assert provenance["candidate_fallback_degradations"][0]["primary_incident_cleared"] is False
    assert provenance["candidate_origin_audits"][0]["independent_verification"] == "unverified"


def test_later_primary_success_clears_current_incident_but_retains_fallback_history(monkeypatch) -> None:
    for name in ("_probe_sgs", "_probe_focus", "_probe_sidra", "_probe_b3", "_probe_anbima", "_probe_treasury"):
        monkeypatch.setattr(auditor, name, lambda *_args: [])
    report = auditor.run_audit({
        "database": {
            "audit_limits": [],
            "source_extractions": [{
                "extraction_id": "fallback-op", "source": "bcb_sgs", "indicator": "433",
                "started_at": "2026-10-20T10:00:00+00:00", "finished_at": "2026-10-20T10:01:00+00:00",
            }],
            "source_acquisition_commits": [{
                "extraction_id": "fallback-op", "selected_route": "candidate", "candidate_id": "bcb_sgs:csv:433",
            }],
            "source_acquisition_attempts": [
                {"extraction_id": "fallback-op", "source": "bcb_sgs", "indicator": "433", "route": "primary",
                 "status": "network_error", "finished_at": "2026-10-20T10:01:00+00:00"},
                {"extraction_id": "recovered-op", "source": "bcb_sgs", "indicator": "433", "route": "primary",
                 "status": "success", "finished_at": "2026-10-21T10:01:00+00:00"},
            ],
            "source_observation_origins": [],
        },
    })
    history = report["provenance"]["candidate_fallback_degradations"]
    assert len(history) == 1
    assert history[0]["primary_incident_cleared"] is True
    assert report["needs_attention"] is False


@pytest.mark.parametrize("failed_family", ["sgs", "focus", "sidra", "b3_di", "anbima", "treasury"])
def test_any_provider_failure_prevents_a_healthy_result(monkeypatch, failed_family) -> None:
    expected = {
        "sgs": [{"identity": f"bcb_sgs:{code}", "status": "matched"} for code in SGS_CODES],
        "focus": _matched_focus_identity_rows(),
        "sidra": [{"identity": f"ibge_sidra:{spec.key}", "status": "matched"} for spec in SIDRA_DATASETS.values()],
        "b3_di": [{"identity": "b3_di:DI1", "status": "matched"}],
        "anbima": [{"identity": "anbima:IMA-B:IMA-B", "status": "matched"}],
        "treasury": [{"identity": "tesouro:bond:rate", "status": "matched"}],
    }
    methods = {"sgs": "_probe_sgs", "focus": "_probe_focus", "sidra": "_probe_sidra",
               "b3_di": "_probe_b3", "anbima": "_probe_anbima", "treasury": "_probe_treasury"}
    for family, method in methods.items():
        monkeypatch.setattr(auditor, method, lambda *_args, family=family: expected[family])
    monkeypatch.setattr(auditor, methods[failed_family], lambda *_: [{"identity": f"{failed_family}:test", "status": "source_unavailable", "error_code": "TimeoutException"}])
    report = auditor.run_audit({"database": {}})
    assert report["status"] == "degraded"
    assert report["counts_by_status"]["source_unavailable"] == 1


def test_run_audit_requires_database_snapshot_shape() -> None:
    with pytest.raises(TypeError, match="invalid_database_snapshot"):
        auditor.run_audit({"captured_at": "not-a-database"})


def test_database_latest_identity_cap_is_reported_as_incomplete_not_healthy(monkeypatch) -> None:
    monkeypatch.setattr(auditor, "_probe_sgs", lambda *_: [{"identity": f"bcb_sgs:{code}", "status": "matched"} for code in SGS_CODES])
    monkeypatch.setattr(auditor, "_probe_focus", lambda *_: _matched_focus_identity_rows())
    monkeypatch.setattr(auditor, "_probe_sidra", lambda *_: [{"identity": f"ibge_sidra:{spec.key}", "status": "matched"} for spec in SIDRA_DATASETS.values()])
    monkeypatch.setattr(auditor, "_probe_b3", lambda *_: [{"identity": "b3_di:DI1", "status": "matched"}])
    monkeypatch.setattr(auditor, "_probe_anbima", lambda *_: [{"identity": "anbima:IMA-B:series", "status": "matched"}])
    monkeypatch.setattr(auditor, "_probe_treasury", lambda *_: [{"identity": "tesouro:bond:rate", "status": "matched"}])
    result = auditor.run_audit({"database": {"audit_limits": [{"focus_current_identity_omitted": 1}]}})
    assert result["status"] == "degraded"
    assert result["coverage"]["complete"] is False
    assert result["coverage"]["database_limit_exceeded"] is True


def test_historical_omission_does_not_mean_current_source_coverage_is_missing(monkeypatch) -> None:
    monkeypatch.setattr(auditor, "_probe_sgs", lambda *_: [{"identity": f"bcb_sgs:{code}", "status": "matched"} for code in SGS_CODES])
    monkeypatch.setattr(auditor, "_probe_focus", lambda *_: _matched_focus_identity_rows())
    monkeypatch.setattr(auditor, "_probe_sidra", lambda *_: [{"identity": f"ibge_sidra:{spec.key}", "status": "matched"} for spec in SIDRA_DATASETS.values()])
    monkeypatch.setattr(auditor, "_probe_b3", lambda *_: [{"identity": "b3_di:DI1", "status": "matched"}])
    monkeypatch.setattr(auditor, "_probe_anbima", lambda *_: [{"identity": "anbima:IMA-B:series", "status": "matched"}])
    monkeypatch.setattr(auditor, "_probe_treasury", lambda *_: [{"identity": "tesouro:bond:rate", "status": "matched"}])
    result = auditor.run_audit({
        "request_provenance": _verified_snapshot_request(),
        "database": {**_database_focus_rows(), "audit_limits": [{
            "focus_history_rows_omitted": 137, "focus_vintage_history_rows_omitted": 137,
            "anbima_history_rows_omitted": 5304,
        }]},
    })
    assert result["status"] == "healthy"
    assert result["coverage"]["complete"] is True
    assert result["coverage"]["historical_rows_omitted"]["anbima_history_rows_omitted"] == 5304


def test_snapshot_query_reads_consistent_latest_slices_from_sqlite(tmp_path, monkeypatch) -> None:
    from db import store

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "audit.db")
    monkeypatch.setattr(store, "_conn", None)
    store.init_db()
    store.upsert_sgs(433, [{"data": "01/09/2026", "valor": "0.82"}])
    store.upsert_focus("IPCA", [{"Data": "2020-10-20", "DataReferencia": "2027", "Mediana": 4.1}])
    store.upsert_anbima("ima_b", [{"Data de Referência": "2026-10-20", "IMA-B": 100.1}])
    result = store.source_audit_rows()
    assert result["sgs"][0]["date"] == "2026-09-01"
    assert result["focus_vintages"][0]["provider"] == "focus"
    assert result["anbima"][0]["sheet_name"] == "ima_b"


def test_snapshot_exposes_overflow_counts_instead_of_calling_truncated_coverage_complete(tmp_path, monkeypatch) -> None:
    from db import store

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "limited-audit.db")
    monkeypatch.setattr(store, "_conn", None)
    store.init_db()
    store.upsert_focus("IPCA", [
        {"Data": f"2020-{month:02d}-01", "DataReferencia": "2027", "Mediana": month}
        for month in range(1, 13)
    ])
    store.upsert_anbima("ima_b", [{"value": index} for index in range(501)])
    snapshot = store.source_audit_rows()
    assert snapshot["audit_limits"][0]["focus_history_rows_omitted"] == 11
    assert snapshot["audit_limits"][0]["anbima_history_rows_omitted"] == 500
    assert snapshot["audit_limits"][0]["anbima_latest_series_omitted"] == 0
    assert len(snapshot["focus"]) == 1
    assert len(snapshot["focus_vintages"]) == 1
    assert len(snapshot["anbima"]) == 1


def test_snapshot_excludes_future_focus_rows_but_reports_them_without_mutation(tmp_path, monkeypatch) -> None:
    from db import store

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "future-focus.db")
    monkeypatch.setattr(store, "_conn", None)
    store.init_db()
    store.upsert_focus("IPCA", [
        {"Indicador": "IPCA", "Data": "2020-01-03", "DataReferencia": "2027", "baseCalculo": 0, "Mediana": 4.1},
        {"Indicador": "IPCA", "Data": "2999-01-03", "DataReferencia": "2027", "baseCalculo": 0, "Mediana": 4.2},
    ])
    snapshot = store.source_audit_rows()
    assert len(snapshot["focus"]) == 1
    assert len(snapshot["focus_vintages"]) == 1
    assert snapshot["focus"][0]["date"] == "2020-01-03"
    assert snapshot["audit_limits"][0]["focus_future_rows_excluded"] == 1
    assert snapshot["audit_limits"][0]["focus_vintage_future_rows_excluded"] == 1
    assert snapshot["audit_limits"][0]["focus_latest_future_date"] == "2999-01-03"


def test_snapshot_endpoint_requires_existing_refresh_token_and_never_writes(monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from main import app

    monkeypatch.setenv("XBRAY_ENV", "production")
    monkeypatch.setenv("XBRAY_REFRESH_TOKEN", "test-token")
    monkeypatch.setenv("VERCEL_GIT_COMMIT_SHA", "private-token-not-a-commit")
    monkeypatch.setenv("VERCEL_ENV", "environment=private")
    monkeypatch.setattr("routes.source_audit.source_audit_rows", lambda: {"sgs": []})
    with TestClient(app) as client:
        denied = client.get("/api/source-audit/snapshot")
        assert denied.status_code == 401
    accepted = client.get("/api/source-audit/snapshot", headers={"Authorization": f"Bearer {'test'}-token"})
    assert accepted.status_code == 200
    assert accepted.json()["schema_version"] == "source-audit-snapshot-v1"
    assert accepted.json()["database"]["sgs"] == []
    assert accepted.json()["runtime"] == {"commit_sha": None, "environment": None}
    assert accepted.json()["request_provenance"]["matches_expected_production_host"] is False
    assert accepted.json()["database_provenance"]["focus_current"]["row_count"] == 0


def test_snapshot_endpoint_missing_token_is_503_and_wrong_token_is_401(monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from db import store
    from main import app

    monkeypatch.setenv("XBRAY_ENV", "production")
    monkeypatch.delenv("XBRAY_REFRESH_TOKEN", raising=False)
    monkeypatch.setattr(store, "source_audit_rows", lambda: pytest.fail("auth must reject before reading database"))
    with TestClient(app) as client:
        unconfigured = client.get("/api/source-audit/snapshot")
        monkeypatch.setenv("XBRAY_REFRESH_TOKEN", "expected")
        unauthorized = client.get("/api/source-audit/snapshot", headers={"Authorization": "Bearer wrong"})
        malformed = client.get("/api/source-audit/snapshot", headers={"Authorization": "Basic wrong"})
    assert unconfigured.status_code == 503
    assert unauthorized.status_code == 401
    assert malformed.status_code == 401


def test_snapshot_endpoint_empty_snapshot_includes_fixed_inventory(monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from main import app

    monkeypatch.setenv("XBRAY_ENV", "production")
    monkeypatch.setenv("XBRAY_REFRESH_TOKEN", "token")
    monkeypatch.setattr("routes.source_audit.source_audit_rows", dict)
    with TestClient(app) as client:
        response = client.get("/api/source-audit/snapshot", headers={"Authorization": "Bearer token"})
    body = response.json()
    assert response.status_code == 200
    assert len(body["inventory"]["sgs"]) == len(SGS_CODES)
    assert len(body["inventory"]["focus_annual"]) == 5
    assert len(body["inventory"]["sidra"]) == 5
    assert body["request_provenance"]["request_host"] is None


def test_provider_probe_endpoint_requires_auth_fixed_inputs_and_is_read_only(monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from db import store
    from main import app

    checked_at = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat().replace("+00:00", "Z")
    calls: list[tuple[str, str, str]] = []
    monkeypatch.setenv("XBRAY_ENV", "production")
    monkeypatch.setenv("XBRAY_REFRESH_TOKEN", "fixture-token")
    monkeypatch.setattr(
        "routes.source_audit.collect_provider_probe",
        lambda provider, checked_at, *, environment: calls.append((provider, checked_at, environment)) or {
            "provider": provider, "environment": environment, "status": "valid",
            "source_checked_at": checked_at, "rows": [],
        },
    )
    monkeypatch.setattr(store, "start_source_extraction", lambda *_args, **_kwargs: pytest.fail("probe must not write ledger"))
    with TestClient(app) as client:
        denied = client.get("/api/source-audit/probe", params={"provider": "b3", "checked_at": checked_at})
        accepted = client.get(
            "/api/source-audit/probe",
            params={"provider": "tesouro", "checked_at": checked_at},
            headers={"Authorization": "Bearer fixture-token"},
        )
        invalid_provider = client.get(
            "/api/source-audit/probe",
            params={"provider": "https://arbitrary.invalid", "checked_at": checked_at},
            headers={"Authorization": "Bearer fixture-token"},
        )
        invalid_cutoff = client.get(
            "/api/source-audit/probe",
            params={"provider": "b3", "checked_at": "2026-10-25"},
            headers={"Authorization": "Bearer fixture-token"},
        )
    assert denied.status_code == 401
    assert accepted.status_code == 200
    assert accepted.headers["cache-control"] == "no-store"
    assert invalid_provider.status_code == 422
    assert invalid_cutoff.status_code == 422
    assert calls == [("tesouro", checked_at, "application")]


def test_provider_probe_b3_cooldown_returns_retry_after(monkeypatch) -> None:
    from fastapi.testclient import TestClient

    import routes.source_audit as route
    from main import app

    checked_at = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat().replace("+00:00", "Z")
    monkeypatch.setenv("XBRAY_ENV", "production")
    monkeypatch.setenv("XBRAY_REFRESH_TOKEN", "fixture-token")
    monkeypatch.setattr(route, "_last_b3_probe_started", None)
    ticks = iter((100.0, 110.0, 130.0))
    monkeypatch.setattr(route, "monotonic", lambda: next(ticks))
    calls: list[str] = []
    monkeypatch.setattr(route, "collect_provider_probe", lambda provider, checked_at, *, environment: calls.append(provider) or {
        "provider": provider, "environment": environment, "status": "source_unavailable",
        "cutoff_at": checked_at,
    })
    with TestClient(app) as client:
        headers = {"Authorization": "Bearer fixture-token"}
        params = {"provider": "b3", "checked_at": checked_at}
        first = client.get("/api/source-audit/probe", params=params, headers=headers)
        limited = client.get("/api/source-audit/probe", params=params, headers=headers)
        recovered = client.get("/api/source-audit/probe", params=params, headers=headers)
    assert first.status_code == recovered.status_code == 200
    assert limited.status_code == 429
    assert limited.headers["retry-after"] == "30"
    assert calls == ["b3", "b3"]


def test_snapshot_decode_marks_corrupt_json_instead_of_silently_treating_as_data() -> None:
    from routes.source_audit import _decode_rows

    decoded = _decode_rows({
        "focus": [{"data_json": "not-json"}],
        "anbima": [{"data_json": "{\"x\": 1}"}],
        "treasury": [{"data_json": "null"}],
        "focus_vintages": [{"raw_value_json": "[]"}, {"raw_value_json": "bad"}],
        "sgs": [{"value": 1}],
    })
    assert decoded["focus"][0] == {"data_json": None, "decode_error": True}
    assert decoded["anbima"][0]["data_json"] == {"x": 1}
    assert decoded["treasury"][0]["data_json"] is None
    assert decoded["focus_vintages"][0]["raw_value_json"] == []
    assert decoded["focus_vintages"][1]["decode_error"] is True
    assert decoded["sgs"][0]["value"] == 1


def test_snapshot_decode_preserves_postgres_native_jsonb_objects() -> None:
    from routes.source_audit import _decode_rows

    decoded = _decode_rows({
        "focus": [{"data_json": {"Indicador": "IPCA", "Mediana": 4.1}}],
        "focus_vintages": [{"raw_value_json": {"Indicador": "IPCA"}}],
    })
    assert decoded["focus"][0]["data_json"] == {"Indicador": "IPCA", "Mediana": 4.1}
    assert decoded["focus_vintages"][0]["raw_value_json"] == {"Indicador": "IPCA"}


def test_focus_provenance_fingerprint_is_stable_and_tracks_dates() -> None:
    from routes.source_audit import _snapshot_provenance

    rows = {
        "focus": [{
            "indicator": "IPCA", "fetched_at": "2026-10-19T12:00:00Z",
            "data_json": {"Indicador": "IPCA", "Data": "2026-10-16", "DataReferencia": "2027",
                          "baseCalculo": 0, "Suavizada": "N"},
        }],
        "focus_vintages": [{
            "series_key": "IPCA", "available_at": "2026-10-18T12:00:00Z",
            "raw_value_json": {"Indicador": "IPCA", "Data": "2026-10-02", "DataReferencia": "2027",
                                "baseCalculo": 0, "Suavizada": "N"},
        }],
    }
    first = _snapshot_provenance(rows)
    second = _snapshot_provenance(rows)
    assert first == second
    assert first["focus_current"]["latest_survey_date"] == "2026-10-16"
    assert first["focus_vintages"]["latest_available_at"] == "2026-10-18T12:00:00Z"
    assert first["focus_current"]["identity_reference_sha256"] != first["focus_vintages"]["identity_reference_sha256"]


def test_cli_writes_json_markdown_and_summary_then_exits_degraded(tmp_path, monkeypatch) -> None:
    from source_audit import cli

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "REPORT_JSON", tmp_path / "report.json")
    monkeypatch.setattr(cli, "REPORT_MARKDOWN", tmp_path / "report.md")
    monkeypatch.setattr(cli, "SNAPSHOT_PATH", tmp_path / "offline-snapshot.json")
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setattr(cli, "_snapshot", lambda: {"schema_version": "source-audit-snapshot-v1", "database": {}})
    monkeypatch.setattr(cli, "run_audit", lambda _snapshot, **_kwargs: {
        "schema_version": "source-audit-report-v2", "status": "degraded", "generated_at": "now",
        "database_snapshot_at": "then", "coverage": {"checked": 1, "complete": False},
        "sources": {"sgs": [{"identity": "bcb_sgs:1", "status": "source_unavailable"}]},
    })
    assert cli.main() == 1
    report = __import__("json").loads((tmp_path / "report.json").read_text())
    assert report["status"] == "degraded"
    assert "source_unavailable" in (tmp_path / "report.md").read_text()
    assert summary.read_text() == (tmp_path / "report.md").read_text()


def test_cli_global_failure_emits_safe_degraded_artifact(tmp_path, monkeypatch) -> None:
    from source_audit import cli

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "REPORT_JSON", tmp_path / "report.json")
    monkeypatch.setattr(cli, "REPORT_MARKDOWN", tmp_path / "report.md")
    monkeypatch.setattr(cli, "SNAPSHOT_PATH", tmp_path / "offline-snapshot.json")
    monkeypatch.setattr(cli, "_snapshot", lambda: (_ for _ in ()).throw(RuntimeError("do-not-expose-secret")))
    assert cli.main() == 1
    output = (tmp_path / "report.json").read_text()
    assert "RuntimeError" in output
    assert "do-not-expose-secret" not in output


def test_cli_snapshot_requests_only_authenticated_read_only_endpoint(monkeypatch) -> None:
    from source_audit import cli

    observed: dict[str, object] = {}

    class Response:
        url = cli.httpx.URL("https://xbray-api.vercel.app/api/source-audit/snapshot")
        history = ()

        def raise_for_status(self):
            return None

        @staticmethod
        def json():
            return {"schema_version": "source-audit-snapshot-v1", "database": {}}

    class Client:
        def __init__(self, **kwargs):
            observed["timeout"] = kwargs["timeout"]
            observed["follow_redirects"] = kwargs["follow_redirects"]

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def get(self, url, *, headers):
            observed["url"] = url
            observed["headers"] = headers
            return Response()

    monkeypatch.setenv("XBRAY_API_URL", "https://xbray-api.vercel.app")
    monkeypatch.setenv("XBRAY_REFRESH_TOKEN", "private-test-token")
    monkeypatch.setattr(cli.httpx, "Client", Client)
    snapshot = cli._snapshot()
    assert snapshot["schema_version"] == "source-audit-snapshot-v1"
    assert observed["url"] == "https://xbray-api.vercel.app/api/source-audit/snapshot"
    assert observed["follow_redirects"] is False
    assert observed["headers"] == {"Authorization": "Bearer private-test-token", "Accept": "application/json"}
    assert snapshot["request_provenance"]["matches_expected_production_host"] is True
    assert snapshot["request_provenance"]["effective_request_host"] == "xbray-api.vercel.app"


def test_cli_snapshot_rejects_unknown_url_host_userinfo_or_query(monkeypatch) -> None:
    from source_audit import cli

    monkeypatch.setenv("XBRAY_API_URL", "https://operator:secret@internal.invalid/path?key=secret")
    monkeypatch.setenv("XBRAY_REFRESH_TOKEN", "also-secret")

    with pytest.raises(RuntimeError, match="configuration_missing"):
        cli._snapshot()


def test_cli_snapshot_rejects_missing_configuration_and_wrong_schema(monkeypatch) -> None:
    from source_audit import cli

    monkeypatch.delenv("XBRAY_API_URL", raising=False)
    monkeypatch.delenv("XBRAY_REFRESH_TOKEN", raising=False)
    monkeypatch.setattr(cli, "SNAPSHOT_PATH", None)
    with pytest.raises(RuntimeError, match="configuration_missing"):
        cli._snapshot()
    monkeypatch.setattr(cli, "SNAPSHOT_PATH", None)

    class Response:
        @staticmethod
        def raise_for_status():
            return None

        @staticmethod
        def json():
            return {"schema_version": "wrong"}

    class Client:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def get(self, *_args, **_kwargs):
            return Response()

    monkeypatch.setenv("XBRAY_API_URL", "https://xbray-api.vercel.app")
    monkeypatch.setenv("XBRAY_REFRESH_TOKEN", "token")
    monkeypatch.setattr(cli.httpx, "Client", Client)
    with pytest.raises(TypeError, match="invalid_source_audit_snapshot"):
        cli._snapshot()


def test_cli_snapshot_file_validates_schema_and_reports_bad_json(tmp_path, monkeypatch) -> None:
    from source_audit import cli

    snapshot = tmp_path / "snapshot.json"
    monkeypatch.setattr(cli, "SNAPSHOT_PATH", snapshot)
    snapshot.write_text('{"schema_version":"source-audit-snapshot-v1","database":{}}', encoding="utf-8")
    assert cli._snapshot()["schema_version"] == "source-audit-snapshot-v1"
    snapshot.write_text("invalid", encoding="utf-8")
    with pytest.raises(ValueError):
        cli._snapshot()


def test_cli_healthy_audit_exits_zero(tmp_path, monkeypatch) -> None:
    from source_audit import cli

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "REPORT_JSON", tmp_path / "report.json")
    monkeypatch.setattr(cli, "REPORT_MARKDOWN", tmp_path / "report.md")
    monkeypatch.setattr(cli, "SNAPSHOT_PATH", tmp_path / "offline-snapshot.json")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr(cli, "_snapshot", lambda: {"database": {}})
    monkeypatch.setattr(cli, "run_audit", lambda _snapshot, **_kwargs: {
        "status": "healthy", "generated_at": "now", "database_snapshot_at": "then",
        "coverage": {"checked": 75, "complete": True}, "sources": {},
    })
    assert cli.main() == 0
    assert (tmp_path / "report.json").exists()


def test_cli_main_passes_both_read_only_environment_results_to_audit(tmp_path, monkeypatch) -> None:
    from source_audit import cli

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "REPORT_JSON", tmp_path / "report.json")
    monkeypatch.setattr(cli, "REPORT_MARKDOWN", tmp_path / "report.md")
    monkeypatch.setattr(cli, "SNAPSHOT_PATH", None)
    snapshot = {"schema_version": "source-audit-snapshot-v1", "database": {}, "captured_at": "2026-10-25T12:00:00"}
    monkeypatch.setattr(cli, "_snapshot", lambda: snapshot)
    probes = {
        "b3": {"github_actions": {"status": "valid"}, "application": {"status": "valid"}},
        "tesouro": {"github_actions": {}, "application": {}},
    }
    fixed_fallback = datetime(2026, 10, 26, 0, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(cli, "datetime", type("FixedDateTime", (), {"now": staticmethod(lambda _tz: fixed_fallback)}))
    observed_cutoffs: list[str] = []

    def collect_probes(cutoff):
        observed_cutoffs.append(cutoff)
        return probes

    monkeypatch.setattr(cli, "_dual_environment_probes", collect_probes)
    observed: dict[str, object] = {}

    def run(actual_snapshot, *, provider_environment_probes, source_cutoff_at):
        observed["snapshot"] = actual_snapshot
        observed["probes"] = provider_environment_probes
        observed["cutoff"] = source_cutoff_at
        return {
            "schema_version": "source-audit-report-v2", "status": "healthy", "generated_at": "now",
            "database_snapshot_at": "then", "coverage": {"checked": 1, "complete": True}, "sources": {},
        }

    monkeypatch.setattr(cli, "run_audit", run)
    assert cli.main() == 0
    assert observed == {
        "snapshot": snapshot, "probes": probes, "cutoff": fixed_fallback.isoformat(),
    }
    assert observed_cutoffs == [fixed_fallback.isoformat()]
    assert __import__("json").loads((tmp_path / "report.json").read_text())["status"] == "healthy"


def test_dual_b3_probe_corroborates_matching_environment_observations() -> None:
    checked_at = "2026-10-25T12:00:00+00:00"
    probe = {
        "provider": "b3", "status": "valid", "failure_class": None,
        "environment": "github_actions", "cutoff_at": checked_at,
        "source_checked_at": checked_at, "source_reference": "2026-10-23",
        "row_count": 1, "rows": [{
            "symbol": "DI1F27", "security_id": "BRTEST", "trade_date": "2026-10-23", "rate": "13.75",
        }],
    }
    results, summary = auditor._dual_probe_results(
        "b3", {"b3_identity": [{"symbol": "DI1F27", "security_id": "BRTEST", "maturity": "2027-01-01"}], "b3_di": []}, checked_at,
        {"github_actions": dict(probe), "application": {**probe, "environment": "application"}},
    )
    assert summary["status"] == "corroborated"
    assert results[0]["corroborated"] is True
    assert results[0]["status"] == "database_missing"


def test_dual_b3_probe_keeps_valid_observation_with_transport_warning() -> None:
    checked_at = "2026-10-25T12:00:00+00:00"
    valid = {
        "provider": "b3", "status": "valid", "environment": "github_actions", "cutoff_at": checked_at, "source_checked_at": checked_at,
        "source_reference": "2026-10-23", "rows": [{
            "symbol": "DI1F27", "security_id": "BRTEST", "trade_date": "2026-10-23", "rate": "13.75",
        }],
    }
    unavailable = {
        "provider": "b3", "environment": "application", "status": "source_unavailable", "failure_class": "transport",
        "error_code": "ReadTimeout",
    }
    results, summary = auditor._dual_probe_results(
        "b3", {"b3_identity": [{"symbol": "DI1F27", "security_id": "BRTEST", "maturity": "2027-01-01"}], "b3_di": []}, checked_at,
        {"github_actions": valid, "application": unavailable},
    )
    assert summary["status"] == "verified_with_transport_warning"
    assert results[0]["status"] == "database_missing"
    assert results[0]["verified_by"] == "github_actions"
    assert results[0]["transport_warning"] == "application"


def test_dual_b3_probe_does_not_choose_database_matching_disagreement() -> None:
    checked_at = "2026-10-25T12:00:00+00:00"

    def result(rate: str) -> dict[str, object]:
        return {
            "provider": "b3", "environment": "github_actions", "cutoff_at": checked_at,
            "status": "valid", "source_checked_at": checked_at,
            "source_reference": "2026-10-23", "rows": [{
                "symbol": "DI1F27", "security_id": "BRTEST", "trade_date": "2026-10-23", "rate": rate,
            }],
        }

    results, summary = auditor._dual_probe_results(
        "b3", {"b3_identity": [{"symbol": "DI1F27", "security_id": "BRTEST", "maturity": "2027-01-01"}], "b3_di": []}, checked_at,
        {"github_actions": result("13.75"), "application": {**result("13.76"), "environment": "application"}},
    )
    assert summary["status"] == "source_disagreement"
    assert results[0]["status"] == "source_disagreement"


def test_fixed_b3_probe_uses_independent_bounded_parser(monkeypatch) -> None:
    xml = (
        f'<Document xmlns="{auditor._B3_NS}"><PricRpt><TradDt><Dt>2026-10-23</Dt></TradDt>'
        '<SctyId><TckrSymb>DI1F27</TckrSymb></SctyId>'
        '<FinInstrmId><OthrId><Id>SEC-27</Id></OthrId></FinInstrmId>'
        '<FinInstrmAttrbts><AdjstdQtTax>13.75</AdjstdQtTax></FinInstrmAttrbts>'
        '</PricRpt></Document>'
    ).encode()
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr("curve.xml", xml)
    observed: dict[str, object] = {}

    def bounded_get(url, params, cap, **kwargs):
        observed.update(url=url, params=params, cap=cap, kwargs=kwargs)
        return archive.getvalue()

    monkeypatch.setattr(auditor, "_get", bounded_get)
    probe = auditor.collect_provider_probe(
        "b3", "2026-10-25T12:00:00Z", environment="github_actions",
    )
    assert probe["status"] == "valid"
    assert probe["cutoff_at"] == "2026-10-25T12:00:00Z"
    assert probe["source_reference"] == "2026-10-23"
    assert probe["rows"][0]["rate"] == "13.75"
    assert observed["url"] == "https://www.b3.com.br/pesquisapregao/download?filelist=SPRD261023.zip"
    assert observed["cap"] == auditor.MAX_BINARY_BYTES
    assert observed["kwargs"]["deadline"] == 60
    assert observed["kwargs"]["expected_hosts"] == frozenset({"www.b3.com.br"})


def test_dual_probe_rejects_cutoff_mismatch_and_classifies_contract_failure() -> None:
    checked_at = "2026-10-25T12:00:00+00:00"
    valid = {
        "provider": "b3", "environment": "github_actions", "status": "valid",
        "cutoff_at": "2026-10-24T12:00:00+00:00", "source_checked_at": checked_at,
        "source_reference": "2026-10-23", "rows": [{
            "symbol": "DI1F27", "security_id": "BRTEST", "trade_date": "2026-10-23", "rate": "13.75",
        }],
    }
    structural = {
        "provider": "b3", "environment": "application", "status": "invalid_source",
        "failure_class": "source_contract", "error_code": "invalid_probe_coverage",
    }
    results, summary = auditor._dual_probe_results(
        "b3", {"b3_identity": [], "b3_di": []}, checked_at,
        {"github_actions": valid, "application": structural},
    )
    assert summary["status"] == "source_contract_disagreement"
    assert results[0]["status"] == "source_contract_disagreement"


def test_source_audit_cutoff_uses_snapshot_and_one_fallback() -> None:
    fallback = datetime(2026, 11, 17, 0, 1, tzinfo=timezone.utc)
    assert auditor.source_audit_cutoff(
        {"captured_at": "2026-11-16T21:24:15.177000Z"}, fallback,
    ) == "2026-11-16T21:24:15.177000Z"
    assert auditor.source_audit_cutoff({}, fallback) == fallback.isoformat()
    assert auditor.source_audit_cutoff({"captured_at": "invalid"}, fallback) == fallback.isoformat()
    assert auditor.source_audit_cutoff(
        {"captured_at": "2026-11-16T21:24:15.177000"}, fallback,
    ) == fallback.isoformat()
    naive_fallback = datetime(2026, 11, 17, 0, 1, tzinfo=timezone.utc).replace(tzinfo=None)
    assert auditor.source_audit_cutoff({}, naive_fallback) == "2026-11-17T00:01:00+00:00"
    assert auditor.source_audit_cutoff(
        {"captured_at": "2026-11-16T18:24:15.177000-03:00"}, fallback,
    ) == "2026-11-16T18:24:15.177000-03:00"


def test_run_audit_validates_environment_probes_against_frozen_snapshot_cutoff(monkeypatch) -> None:
    frozen = "2026-11-16T21:24:15.177000Z"
    observed: list[str] = []
    for name in ("_probe_sgs", "_probe_focus", "_probe_sidra", "_probe_anbima"):
        monkeypatch.setattr(auditor, name, lambda *args: [])

    def dual(provider, database, cutoff_at, environments):
        observed.append(cutoff_at)
        return [], {"status": "corroborated"}

    monkeypatch.setattr(auditor, "_dual_probe_results", dual)
    auditor.run_audit(
        {"database": {}, "captured_at": frozen},
        clock=datetime(2026, 11, 17, 0, 1, tzinfo=timezone.utc),
        provider_environment_probes={"b3": {}, "tesouro": {}},
    )
    assert observed == [frozen, frozen]


def test_run_audit_rejects_naive_capture_and_validates_with_shared_utc_fallback(monkeypatch) -> None:
    fallback = datetime(2026, 11, 17, 0, 1, tzinfo=timezone.utc)
    cutoff = auditor.source_audit_cutoff({"captured_at": "2026-11-16T21:24:15.177000"}, fallback)
    for name in ("_probe_sgs", "_probe_focus", "_probe_sidra", "_probe_anbima"):
        monkeypatch.setattr(auditor, name, lambda *args: [])

    b3_probe = {
        "provider": "b3", "status": "valid", "environment": "github_actions",
        "cutoff_at": cutoff, "source_checked_at": "2026-11-17T00:01:05+00:00",
        "source_reference": "2026-11-16", "rows": [{
            "symbol": "DI1F27", "security_id": "BRTEST",
            "trade_date": "2026-11-16", "rate": "13.75",
        }],
    }
    application_probe = {**b3_probe, "environment": "application"}
    unavailable = {
        "provider": "tesouro", "status": "source_unavailable",
        "environment": "github_actions", "failure_class": "transport",
        "error_code": "test_unavailable",
    }
    report = auditor.run_audit(
        {"database": {}, "captured_at": "2026-11-16T21:24:15.177000"},
        clock=datetime(2026, 11, 17, 0, 1, 5, tzinfo=timezone.utc),
        source_cutoff_at=cutoff,
        provider_environment_probes={
            "b3": {"github_actions": b3_probe, "application": application_probe},
            "tesouro": {"github_actions": unavailable, "application": {
                **unavailable, "environment": "application",
            }},
        },
    )
    summaries = report["provenance"]["provider_environment_probes"]
    assert summaries["b3"]["status"] == "corroborated"
    assert summaries["b3"]["environments"]["github_actions"]["cutoff_at"] == cutoff


def test_dual_probe_with_no_valid_environments_is_unavailable() -> None:
    checked_at = "2026-10-25T12:00:00+00:00"
    unavailable = {
        "provider": "tesouro", "environment": "github_actions", "status": "source_unavailable",
        "failure_class": "transport", "error_code": "ReadTimeout",
    }
    results, summary = auditor._dual_probe_results(
        "tesouro", {}, checked_at,
        {"github_actions": unavailable, "application": {
            **unavailable, "environment": "application", "error_code": "HTTPStatusError",
        }},
    )
    assert summary["status"] == "source_unavailable"
    assert results[0]["status"] == "source_unavailable"


def test_treasury_audit_reads_persisted_csv_cohort(monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    from db.treasury_store import prepare_treasury_rows, validate_treasury_csv

    cutoff = "2026-12-08T00:56:54Z"
    reference = "2026-12-04"
    maturity = "01/01/2099"
    payload = (
        b"Tipo Titulo;Data Vencimento;Data Base;Taxa Compra Manha;Taxa Venda Manha;"
        b"PU Compra Manha;PU Venda Manha;PU Base Manha\n"
        b"Tesouro Prefixado;01/01/2099;04/12/2026;10,10;10,20;700,0;690,0;695,0\n"
        b"Tesouro Educa+;15/12/2041;04/12/2026;7,00;7,50;500,0;480,0;490,0\n"
    )
    parsed, _ = validate_treasury_csv(payload, capture_date=date(2026, 12, 8))
    stored = prepare_treasury_rows(parsed)
    persisted_payloads = [json.loads(raw) for _, _, raw in stored]
    database: auditor.SourceDatabase = {"treasury": [
        {"bond_code": code, "base_date": base, "data_json": data, "fetched_at": cutoff}
        for (code, base, _), data in zip(stored, persisted_payloads, strict=True)
    ]}
    monkeypatch.setattr(auditor, "_get", lambda *args, **kwargs: payload)
    source_row = {
        "kind": "Tesouro Prefixado", "maturity": maturity, "base_date": "04/12/2026",
        "buy_rate": "10,10", "sell_rate": "10,20", "buy_price": "700,0",
        "sell_price": "690,0", "base_price": "695,0",
    }
    probe = {
        "provider": "tesouro", "environment": "github_actions", "status": "valid",
        "cutoff_at": cutoff, "source_checked_at": cutoff, "source_reference": reference,
        "rows": [source_row], "payload_sha256": "a" * 64, "payload_bytes": len(payload), "row_count": 1,
    }
    results, summary = auditor._dual_probe_results(
        "tesouro", database, cutoff,
        {"github_actions": probe, "application": {**probe, "environment": "application"}},
    )

    assert summary["status"] == "corroborated"
    assert [row["status"] for row in results] == ["matched"] * 5
    assert [row["status"] for row in auditor._probe_treasury(database, cutoff)] == ["matched"] * 5
    assert all("name" not in item for item in persisted_payloads)


def test_treasury_dual_probe_fails_closed_on_missing_latest_active_db_identity() -> None:
    cutoff = "2026-10-25T12:00:00+00:00"
    latest = "2026-10-23"
    def db_row(name: str, maturity: str, base: str) -> dict[str, object]:
        identity = auditor._treasury_identity(name, maturity)
        assert identity is not None
        return {
            "bond_code": int(identity.split("|", 1)[0]),
            "base_date": base,
            "data_json": {"name": name, "maturityDate": maturity},
            "fetched_at": "2026-10-24T10:00:00Z",
        }

    type_a, type_b = "Tesouro Prefixado", "Tesouro IPCA+"
    maturity_a, maturity_b, expired = "01/01/2028", "15/05/2030", "01/01/2020"
    # Latest quote vintage has three unexpired identities. An older stale quote
    # and a matured identity must not enlarge the expected active universe.
    database = {"treasury": [
        db_row(type_a, maturity_a, latest),
        db_row(type_b, maturity_b, latest),
        db_row(type_a, "01/01/2029", latest),
        db_row(type_a, expired, latest),
        db_row("Tesouro Selic", "01/01/2031", "2026-10-22"),
    ]}

    def source_row(kind: str, maturity: str) -> dict[str, str]:
        return {
            "kind": kind, "maturity": maturity, "base_date": latest,
            "buy_rate": "10", "sell_rate": "10", "buy_price": "100", "sell_price": "101", "base_price": "99",
        }

    partial = {
        "provider": "tesouro", "environment": "github_actions", "status": "valid",
        "cutoff_at": cutoff, "source_checked_at": cutoff, "source_reference": latest,
        "rows": [source_row(type_a, maturity_a), source_row(type_b, maturity_b)],
    }
    complete = {
        **partial,
        "environment": "application",
        "rows": [source_row(type_a, maturity_a), source_row(type_b, maturity_b), source_row(type_a, "01/01/2029")],
    }

    results, summary = auditor._dual_probe_results(
        "tesouro", database, cutoff,
        {"github_actions": partial, "application": complete},
    )

    missing_identity = auditor._treasury_identity(type_a, "01/01/2029")
    assert missing_identity is not None
    assert summary["status"] == "source_contract_disagreement"
    assert results[0]["status"] == "source_contract_disagreement"
    assert summary["environments"]["github_actions"]["error_code"] == "missing_active_identity"
    assert summary["environments"]["github_actions"]["coverage_missing_identities"] == [missing_identity]
    assert summary["environments"]["application"]["status"] == "valid"


def test_treasury_dual_probe_accepts_complete_shared_active_set() -> None:
    cutoff = "2026-10-25T12:00:00+00:00"
    name, maturity, reference = "Tesouro Prefixado", "01/01/2028", "2026-10-23"
    identity = auditor._treasury_identity(name, maturity)
    assert identity is not None
    database = {"treasury": [{
        "bond_code": int(identity.split("|", 1)[0]), "base_date": reference,
        "data_json": {"name": name, "maturityDate": maturity, "buyRate": 10, "sellRate": 10,
                      "buyPrice": 100, "sellPrice": 101, "basePrice": 99},
    }]}
    row = {
        "kind": name, "maturity": maturity, "base_date": reference,
        "buy_rate": "10", "sell_rate": "10", "buy_price": "100", "sell_price": "101", "base_price": "99",
    }
    common = {
        "provider": "tesouro", "status": "valid", "cutoff_at": cutoff,
        "source_checked_at": cutoff, "source_reference": reference, "rows": [row],
    }
    results, summary = auditor._dual_probe_results(
        "tesouro", database, cutoff,
        {"github_actions": {**common, "environment": "github_actions"},
         "application": {**common, "environment": "application"}},
    )
    assert summary["status"] == "corroborated"
    assert results
    assert all(result["corroborated"] is True for result in results)


def test_treasury_complete_environment_survives_peer_transport_failure_with_warning() -> None:
    cutoff = "2026-10-25T12:00:00+00:00"
    reference = "2026-10-23"
    name, maturity = "Tesouro Prefixado", "01/01/2028"
    identity = auditor._treasury_identity(name, maturity)
    assert identity is not None
    database = {"treasury": [{
        "bond_code": int(identity.split("|", 1)[0]), "base_date": reference,
        "data_json": {"name": name, "maturityDate": maturity, "buyRate": 10, "sellRate": 10,
                      "buyPrice": 100, "sellPrice": 101, "basePrice": 99},
    }]}
    valid = {
        "provider": "tesouro", "environment": "github_actions", "status": "valid",
        "cutoff_at": cutoff, "source_checked_at": cutoff, "source_reference": reference,
        "rows": [{
            "kind": name, "maturity": maturity, "base_date": reference,
            "buy_rate": "10", "sell_rate": "10", "buy_price": "100", "sell_price": "101", "base_price": "99",
        }],
    }
    transport = {
        "provider": "tesouro", "environment": "application", "status": "source_unavailable",
        "failure_class": "transport", "error_code": "ReadTimeout",
    }
    results, summary = auditor._dual_probe_results(
        "tesouro", database, cutoff,
        {"github_actions": valid, "application": transport},
    )
    assert summary["status"] == "verified_with_transport_warning"
    assert results[0]["verified_by"] == "github_actions"
    assert results[0]["transport_warning"] == "application"


def test_treasury_expected_set_uses_newest_vintage_before_maturity_filter() -> None:
    cutoff = date(2026, 10, 25)
    old_name, old_maturity = "Tesouro Prefixado", "01/01/2029"
    matured_name, matured_maturity = "Tesouro Selic", "01/01/2020"

    def database_row(name: str, maturity: str, base: str) -> dict[str, object]:
        identity = auditor._treasury_identity(name, maturity)
        assert identity is not None
        return {
            "bond_code": int(identity.split("|", 1)[0]),
            "base_date": base,
            "data_json": {"name": name, "maturityDate": maturity},
        }

    database = {"treasury": [
            database_row(old_name, old_maturity, "2026-10-22"),
            database_row(matured_name, matured_maturity, "2026-10-23"),
        ]}
    latest_reference, expected, errors = auditor._treasury_expected_active(database, cutoff)
    assert latest_reference == date(2026, 10, 23)
    assert expected == set()
    assert errors == []

    new_name, new_maturity = "Tesouro IPCA+", "01/01/2031"
    source_row = {
        "kind": new_name, "maturity": new_maturity, "base_date": "2026-10-23",
        "buy_rate": "10", "sell_rate": "10", "buy_price": "100", "sell_price": "101", "base_price": "99",
    }
    common_probe = {
        "provider": "tesouro", "status": "valid", "cutoff_at": "2026-10-25T12:00:00+00:00",
        "source_checked_at": "2026-10-25T12:00:00+00:00", "source_reference": "2026-10-23",
        "rows": [source_row],
    }
    results, summary = auditor._dual_probe_results(
        "tesouro", database, "2026-10-25T12:00:00+00:00",
        {"github_actions": {**common_probe, "environment": "github_actions"},
         "application": {**common_probe, "environment": "application"}},
    )
    assert summary["status"] == "corroborated"
    assert {result["status"] for result in results} == {"database_missing"}


def test_treasury_expected_set_keeps_only_unexpired_rows_from_newest_vintage() -> None:
    cutoff = date(2026, 10, 25)
    expired_name, expired_maturity = "Tesouro Selic", "01/01/2020"
    current_name, current_maturity = "Tesouro Prefixado", "01/01/2029"

    def database_row(name: str, maturity: str, base: str) -> dict[str, object]:
        identity = auditor._treasury_identity(name, maturity)
        assert identity is not None
        return {
            "bond_code": int(identity.split("|", 1)[0]), "base_date": base,
            "data_json": {"name": name, "maturityDate": maturity},
        }

    reference, expected, errors = auditor._treasury_expected_active(
        {"treasury": [
            database_row("Tesouro IPCA+", "01/01/2030", "2026-10-22"),
            database_row(expired_name, expired_maturity, "2026-10-23"),
            database_row(current_name, current_maturity, "2026-10-23"),
        ]},
        cutoff,
    )
    assert reference == date(2026, 10, 23)
    assert expected == {auditor._treasury_identity(current_name, current_maturity)}
    assert errors == []


def test_treasury_probe_without_database_vintage_at_cutoff_is_incomplete() -> None:
    cutoff = "2026-10-25T12:00:00+00:00"
    name, maturity, reference = "Tesouro Prefixado", "01/01/2029", "2026-10-23"
    identity = auditor._treasury_identity(name, maturity)
    assert identity is not None
    future_database = {"treasury": [{
        "bond_code": int(identity.split("|", 1)[0]), "base_date": "2026-10-26",
        "data_json": {"name": name, "maturityDate": maturity},
    }]}
    valid_probe = {
        "provider": "tesouro", "status": "valid", "cutoff_at": cutoff,
        "source_checked_at": cutoff, "source_reference": reference,
        "rows": [{
            "kind": name, "maturity": maturity, "base_date": reference,
            "buy_rate": "10", "sell_rate": "10", "buy_price": "100", "sell_price": "101", "base_price": "99",
        }],
    }
    results, summary = auditor._dual_probe_results(
        "tesouro", future_database, cutoff,
        {"github_actions": {**valid_probe, "environment": "github_actions"},
         "application": {**valid_probe, "environment": "application"}},
    )
    assert summary["status"] == "source_contract_disagreement"
    assert results[0]["status"] == "source_contract_disagreement"
    for environment in ("github_actions", "application"):
        details = summary["environments"][environment]
        assert details["database_coverage_status"] == "baseline_unavailable"
        assert details["error_code"] == "database_active_universe_incomplete"
        assert "no_valid_treasury_quote_vintage_at_or_before_cutoff" in details["database_metadata_errors"]


def test_fixed_treasury_probe_filters_cutoff_and_requires_complete_numeric_rows(monkeypatch) -> None:
    payload = (
        b"Tipo Titulo;Data Vencimento;Data Base;Taxa Compra Manha;Taxa Venda Manha;"
        b"PU Compra Manha;PU Venda Manha;PU Base Manha\n"
        b"Tesouro Prefixado;01/01/2028;23/10/2026;12.1;12.2;700;701;699\n"
        b"Tesouro Prefixado;01/01/2029;26/10/2026;12.1;12.2;600;601;599\n"
    )
    observed: dict[str, object] = {}
    monkeypatch.setattr(auditor, "_get", lambda url, params, cap, **kwargs: observed.update(
        url=url, params=params, cap=cap, kwargs=kwargs,
    ) or payload)
    probe = auditor.collect_provider_probe("tesouro", "2026-10-25T12:00:00Z", environment="application")
    assert probe["status"] == "valid"
    assert probe["source_reference"] == "2026-10-23"
    assert probe["row_count"] == 1
    assert probe["rows"][0]["maturity"] == "01/01/2028"
    assert observed["kwargs"]["deadline"] == 90
    assert observed["kwargs"]["max_retry_wait_seconds"] == 30


def test_fixed_treasury_probe_reports_invalid_numeric_payload(monkeypatch) -> None:
    payload = (
        b"Tipo Titulo;Data Vencimento;Data Base;Taxa Compra Manha;Taxa Venda Manha;"
        b"PU Compra Manha;PU Venda Manha;PU Base Manha\n"
        b"Tesouro Prefixado;01/01/2028;23/10/2026;bad;12.2;700;701;699\n"
    )
    monkeypatch.setattr(auditor, "_get", lambda *_args, **_kwargs: payload)
    probe = auditor.collect_provider_probe("tesouro", "2026-10-25T12:00:00Z", environment="github_actions")
    assert probe["status"] == "invalid_source"
    assert probe["failure_class"] == "source_contract"
    assert probe["error_code"] == "ValueError"


def test_auditor_request_rejects_redirect_to_untrusted_host(monkeypatch) -> None:
    import httpx

    monkeypatch.setattr(
        auditor, "get_provider_response_bounded",
        lambda *_args, **_kwargs: httpx.Response(
            200, content=b"{}", request=httpx.Request("GET", "https://attacker.invalid/redirected"),
        ),
    )
    with pytest.raises(ValueError, match="provider_redirect_host_rejected"):
        auditor._get(
            "https://www.b3.com.br/fixed", None, 1024,
            expected_hosts=frozenset({"www.b3.com.br"}),
        )


def test_cli_application_probe_validates_fixed_host_and_response_cutoff(monkeypatch) -> None:
    from source_audit import cli

    checked_at = "2026-10-25T12:00:00+00:00"
    result = {
        "provider": "b3", "environment": "application", "status": "valid",
        "cutoff_at": checked_at, "source_checked_at": "2026-10-25T12:00:30+00:00",
        "source_reference": "2026-10-23", "rows": [],
    }
    observed: dict[str, object] = {}

    class Stream:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def raise_for_status(self):
            return None

        def iter_bytes(self, *, chunk_size):
            observed["chunk_size"] = chunk_size
            yield __import__("json").dumps(result).encode()

    class Client:
        def __init__(self, **kwargs):
            observed["client"] = kwargs

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def stream(self, method, url, *, headers):
            observed.update(method=method, url=url, headers=headers)
            return Stream()

    monkeypatch.setenv("XBRAY_API_URL", "https://xbray-api.vercel.app")
    monkeypatch.setenv("XBRAY_REFRESH_TOKEN", "private-test-token")
    monkeypatch.setattr(cli.httpx, "Client", Client)
    response = cli._application_probe("b3", checked_at)
    assert response == result
    assert observed["method"] == "GET"
    assert "provider=b3" in str(observed["url"])
    assert "private-test-token" not in str(observed["url"])
    assert observed["headers"]["Authorization"] == "Bearer private-test-token"
    assert observed["client"]["follow_redirects"] is False


def test_cli_dual_probes_serializes_b3_environments_by_thirty_seconds(monkeypatch) -> None:
    from source_audit import cli

    events: list[str] = []
    times = iter((100.0, 100.0))

    def collect(provider, checked_at, *, environment):
        events.append(f"{environment}:{provider}")
        return {"provider": provider, "environment": environment, "status": "source_unavailable"}

    monkeypatch.setattr(cli, "collect_provider_probe", collect)
    monkeypatch.setattr(cli, "_application_probe", lambda provider, _checked: events.append(f"application:{provider}") or {
        "provider": provider, "environment": "application", "status": "source_unavailable",
    })
    monkeypatch.setattr(cli.time, "monotonic", lambda: next(times))
    monkeypatch.setattr(cli.time, "sleep", lambda duration: events.append(f"sleep:{duration}"))
    result = cli._dual_environment_probes("2026-10-25T12:00:00Z")
    assert events == [
        "github_actions:b3", "github_actions:tesouro", "sleep:30.0",
        "application:b3", "application:tesouro",
    ]
    assert set(result) == {"b3", "tesouro"}


def test_weekly_workflow_has_separate_permissions_artifacts_and_issue_lifecycle() -> None:
    from pathlib import Path

    workflow = (Path(__file__).parents[2] / ".github/workflows/source-audit-weekly.yml").read_text()
    assert 'cron: "0 12 * * 1"' in workflow
    assert "workflow_dispatch:" in workflow
    assert "issues: write" in workflow and "contents: read" in workflow
    assert "retention-days: 90" in workflow
    assert "XBRAY_API_URL" in workflow and "XBRAY_REFRESH_TOKEN" in workflow
    assert "state_reason: 'completed'" in workflow
    assert "github.paginate(github.rest.issues.listForRepo" in workflow
    assert "if-no-files-found: warn" in workflow
    assert "/api/refresh" not in workflow


def test_audit_keeps_latest_cache_attempt_separate_from_network_extraction(monkeypatch) -> None:
    from source_audit import auditor

    for name in ("_probe_sgs", "_probe_focus", "_probe_sidra", "_probe_b3", "_probe_anbima", "_probe_treasury"):
        monkeypatch.setattr(auditor, name, lambda *_args: [])
    snapshot = {
        "database": {"source_extractions": [
            {"source": "focus", "indicator": "IPCA", "status": "cache_hit",
             "network_called": 0, "started_at": "2026-10-25T12:00:00Z",
             "source_data_date": "2026-10-16"},
            {"source": "focus", "indicator": "IPCA", "status": "success",
             "network_called": 1, "extracted_at": "2026-10-24T12:00:00Z",
             "source_data_date": "2026-10-16", "valid_count": 10},
        ], "audit_limits": []},
        "request_provenance": {"matches_expected_production_host": False},
    }

    report = auditor.run_audit(snapshot)
    diagnostic = report["provenance"]["source_extractions"]["focus:IPCA"]
    assert diagnostic["latest_attempt"]["status"] == "cache_hit"
    assert diagnostic["latest_network_extraction"]["status"] == "success"
    assert diagnostic["latest_network_extraction"]["valid_count"] == 10
