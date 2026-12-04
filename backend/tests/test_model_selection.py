"""Model selection on both analysis endpoints.

Runs without Postgres (the session is replaced with a no-op) and without patient data
(rows are built from the columns each model was trained on).
"""

import io

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app.db import get_session
from app.main import app
from app.services import predictor
from app.services.file_parser import EXCLUDED_COLUMNS, parse_procedure_file
from app.schemas import PerformanceMetrics

SELECTABLE_MODELS = ["logistic", "random_forest", "xgboost", "k_nearest"]
# Models trained on combined columns, so they also accept raw files (combined server-side).
COMBINED_MODELS = [name for name in SELECTABLE_MODELS if not predictor.MODEL_MAP[name]["raw_input"]]

MANUAL_REQUEST = {
    "schemaVersion": "catheter-regions-v2",
    "groupingVersion": "left-named-column-v1",
    "units": {"temperature": "C", "pressure": "g"},
    "catheters": [
        {"id": "550e8400-e29b-41d4-a716-446655440000", "regionId": "la", "temperature": 37, "pressure": 12}
    ],
}


class NoopSession:
    def add(self, _):
        pass

    def commit(self):
        pass

    def rollback(self):
        pass


@pytest.fixture
def client():
    app.dependency_overrides[get_session] = NoopSession
    yield TestClient(app)
    app.dependency_overrides.clear()


def _csv(frame: pd.DataFrame) -> bytes:
    buffer = io.StringIO()
    frame.to_csv(buffer, index=False)
    return buffer.getvalue().encode()


def _raw_row() -> pd.DataFrame:
    """A raw data.csv-style row: each named column the logistic model was trained on,
    followed by two v-columns, as in the CARTO export. Flags are set only on v-columns,
    so the named columns are 1 only if combining works."""
    columns, v_columns = [], []
    for name in predictor.MODEL_MAP["logistic"]["features"]:
        if name in EXCLUDED_COLUMNS:  # Dropped on upload, and never followed by v-columns.
            continue
        columns.append(name)
        for _ in range(2):
            v_columns.append(f"v{len(columns) + len(v_columns) + 1}")
            columns.append(v_columns[-1])
    row = pd.DataFrame([[0] * len(columns)], columns=columns)
    row.loc[0, v_columns[:400:10]] = 1
    return row


def _combined_by_hand(raw: pd.DataFrame) -> pd.DataFrame:
    """Independent of predictor: a named column is 1 if any v-column after it is 1."""
    combined, current = {}, None
    for column in raw.columns:
        if column[0] != "v":
            current = column
            combined[current] = int(raw.at[0, column] != 0)
        elif raw.at[0, column] != 0:
            combined[current] = 1
    return pd.DataFrame([combined])


def _upload(client, content: bytes, model_name: str | None):
    data = {} if model_name is None else {"model_name": model_name}
    return client.post("/api/analyses/file", files={"file": ("procedure.csv", content)}, data=data)


def test_file_analysis_returns_measured_metrics_for_selected_artifact(client, monkeypatch):
    info = {
        **predictor.MODEL_MAP["logistic"],
        "version": "logistic_evaluated_v2",
        "performance_metrics": PerformanceMetrics(accuracy=0.8, auroc=0.85),
    }
    monkeypatch.setitem(predictor.MODEL_MAP, "logistic", info)

    response = _upload(client, _csv(_raw_row()), "logistic")

    assert response.status_code == 200
    assert response.json()["modelVersion"] == "logistic_evaluated_v2"
    assert response.json()["performanceMetrics"] == {"accuracy": 0.8, "auroc": 0.85}


@pytest.mark.parametrize("model_name", [None, *SELECTABLE_MODELS])
def test_manual_is_refused_and_not_saved(model_name):
    saved = []

    class CapturingSession(NoopSession):
        def add(self, analysis):
            saved.append(analysis)

    app.dependency_overrides[get_session] = CapturingSession
    body = MANUAL_REQUEST if model_name is None else {**MANUAL_REQUEST, "model_name": model_name}
    try:
        response = TestClient(app).post("/api/analyses/manual", json=body)
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 501
    assert "Upload a procedure file" in response.json()["detail"]
    assert saved == []


def test_manual_with_unavailable_model_returns_503(client, monkeypatch):
    monkeypatch.delitem(predictor.MODEL_MAP, "xgboost")
    response = client.post("/api/analyses/manual", json={**MANUAL_REQUEST, "model_name": "xgboost"})
    assert response.status_code == 503


@pytest.mark.parametrize("model_name", SELECTABLE_MODELS)
def test_file_uses_selected_model(client, model_name):
    response = _upload(client, _csv(_raw_row()), model_name)
    assert response.status_code == 200
    body = response.json()
    # Retrained artifacts carry their own timestamped version.
    assert body["modelVersion"] == predictor.MODEL_MAP[model_name]["version"]
    assert 0 <= body["probability"] <= 1


def test_file_defaults_to_logistic(client):
    response = _upload(client, _csv(_raw_row()), None)
    assert response.status_code == 200
    assert response.json()["modelVersion"] == predictor.MODEL_MAP["logistic"]["version"]


@pytest.mark.parametrize("endpoint", ["manual", "file"])
def test_unknown_model_is_rejected(client, endpoint):
    if endpoint == "manual":
        response = client.post("/api/analyses/manual", json={**MANUAL_REQUEST, "model_name": "svm"})
    else:
        response = _upload(client, _csv(_raw_row()), "svm")
    assert response.status_code == 422


def test_combine_raw_columns_matches_clean_data_rule():
    raw = pd.DataFrame([[0, 0, 1, 0, 0, 0]], columns=["la_car", "v1", "v2", "ra_car", "v3", "veins_car"])
    combined = predictor._combine_raw_columns(raw)
    # "veins_car" starts with "v", so clean_data.py folds it into "ra_car" too.
    assert combined.to_dict("records") == [{"la_car": 1, "ra_car": 0}]


@pytest.mark.parametrize("model_name", COMBINED_MODELS)
def test_raw_and_combined_files_predict_the_same(client, model_name):
    raw = _raw_row()
    combined = _combined_by_hand(raw)
    assert combined.to_numpy().sum() > 0
    from_raw = _upload(client, _csv(raw), model_name).json()["probability"]
    from_combined = _upload(client, _csv(combined), model_name).json()["probability"]
    assert from_raw == pytest.approx(from_combined)


def test_raw_only_model_rejects_combined_file(client, monkeypatch):
    # No shipped model is raw-only now, so mark one as raw-only to keep the rule covered.
    monkeypatch.setitem(predictor.MODEL_MAP, "k_nearest", {**predictor.MODEL_MAP["k_nearest"], "raw_input": True})
    combined = _combined_by_hand(_raw_row())
    response = _upload(client, _csv(combined), "k_nearest")
    assert response.status_code == 422
    assert "raw data.csv columns" in response.json()["detail"]


def test_unavailable_model_returns_503(client, monkeypatch):
    monkeypatch.delitem(predictor.MODEL_MAP, "xgboost")
    response = _upload(client, _csv(_raw_row()), "xgboost")
    assert response.status_code == 503
    assert response.json()["detail"] == "The xgboost model is not available on this server."


def test_model_failure_returns_json_500(client, monkeypatch):
    monkeypatch.setitem(predictor.MODEL_MAP, "xgboost", {**predictor.MODEL_MAP["xgboost"], "model": None})
    response = _upload(client, _csv(_raw_row()), "xgboost")
    assert response.status_code == 500
    assert response.json()["detail"] == "The xgboost model could not process this input."


def test_model_catalog_lists_every_model(client):
    response = client.get("/api/models")
    assert response.status_code == 200
    body = response.json()
    assert body["defaultModel"] == "logistic"
    assert [model["id"] for model in body["models"]] == ["logistic", "random_forest", "xgboost", "k_nearest"]
    assert all(model["available"] for model in body["models"])
    formats = {model["id"]: model["inputFormats"] for model in body["models"]}
    for name in SELECTABLE_MODELS:
        expected = ["raw"] if predictor.MODEL_MAP[name]["raw_input"] else ["raw", "combined"]
        assert formats[name] == expected
    assert formats["logistic"] == ["raw", "combined"]


def test_model_catalog_lists_raw_only_model_as_raw(client, monkeypatch):
    monkeypatch.setitem(predictor.MODEL_MAP, "k_nearest", {**predictor.MODEL_MAP["k_nearest"], "raw_input": True})
    k_nearest = next(m for m in client.get("/api/models").json()["models"] if m["id"] == "k_nearest")
    assert k_nearest["inputFormats"] == ["raw"]


def test_model_catalog_marks_unloaded_model_unavailable(client, monkeypatch):
    monkeypatch.delitem(predictor.MODEL_MAP, "xgboost")
    xgboost = next(m for m in client.get("/api/models").json()["models"] if m["id"] == "xgboost")
    assert xgboost == {"id": "xgboost", "label": "XGBoost", "available": False, "inputFormats": []}


def test_catalog_ids_are_exactly_the_accepted_model_names():
    from typing import get_args

    from app.schemas import ModelName

    assert list(predictor.MODEL_SPECS) == list(get_args(ModelName))


def _multi_row_csv() -> tuple[bytes, pd.DataFrame]:
    """Three raw rows with different flags, plus a blank line the parser must skip."""
    rows = pd.concat([_raw_row()] * 3, ignore_index=True)
    rows.iloc[1, :] = 0
    rows.iloc[2, :60] = 1
    text = _csv(rows).decode()
    header, *lines = text.splitlines()
    return "\n".join([header, lines[0], "", lines[1], lines[2]]).encode(), rows


def test_multi_row_file_requires_a_row(client):
    content, _ = _multi_row_csv()
    response = _upload(client, content, "logistic")
    assert response.status_code == 422
    assert "contains 3 rows" in response.json()["detail"]


@pytest.mark.parametrize("row_index", [0, 1, 2])
def test_row_index_selects_that_row(client, row_index):
    content, rows = _multi_row_csv()
    data = {"model_name": "random_forest", "row_index": str(row_index)}
    chosen = client.post("/api/analyses/file", files={"file": ("p.csv", content)}, data=data)
    alone = _upload(client, _csv(rows.iloc[[row_index]]), "random_forest")
    assert chosen.status_code == 200
    assert chosen.json()["probability"] == pytest.approx(alone.json()["probability"])


@pytest.mark.parametrize("row_index", ["3", "-1", "x"])
def test_invalid_row_index_is_rejected(client, row_index):
    content, _ = _multi_row_csv()
    data = {"model_name": "logistic", "row_index": row_index}
    response = client.post("/api/analyses/file", files={"file": ("p.csv", content)}, data=data)
    assert response.status_code == 422


def test_saved_source_name_includes_row(monkeypatch):
    saved = []

    class CapturingSession(NoopSession):
        def add(self, analysis):
            saved.append(analysis)

    app.dependency_overrides[get_session] = CapturingSession
    try:
        content, _ = _multi_row_csv()
        response = TestClient(app).post(
            "/api/analyses/file", files={"file": ("p.csv", content)}, data={"row_index": "1"}
        )
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 200
    assert saved[0].source_name == "p.csv (row 2)"


def test_upload_keeps_redo_but_drops_id_and_recur():
    content = b"id,la_ecg_export,v3,recur,redo\n7,0,1,1,1\n"
    row, _ = parse_procedure_file("p.csv", content)
    assert list(row.columns) == ["la_ecg_export", "v3", "redo"]


def test_redo_reaches_the_model(client, monkeypatch):
    seen = []
    original = predictor._prepare_features

    def capture(row, features):
        prepared = original(row, features)
        seen.append(prepared)
        return prepared

    monkeypatch.setattr(predictor, "_prepare_features", capture)
    row = _combined_by_hand(_raw_row())
    row["redo"] = 1
    assert _upload(client, _csv(row), "logistic").status_code == 200
    assert "redo" in predictor.MODEL_MAP["logistic"]["features"]
    assert seen[0].at[0, "redo"] == 1
