"""The generated OpenAPI document is complete and documents the error envelope."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.routing import APIRoute

from app.api import deps
from app.main import OPENAPI_TAGS, app

_METHODS = {"get", "post", "put", "patch", "delete"}


@pytest.fixture(scope="module")
def schema() -> dict[str, Any]:
    app.openapi_schema = None  # build fresh, not a cached copy
    return app.openapi()


def _operations(schema: dict[str, Any]):
    for path, item in schema["paths"].items():
        for method, op in item.items():
            if method in _METHODS:
                yield path, method, op


def _uses(dependant, target) -> bool:
    return any(d.call is target or _uses(d, target) for d in dependant.dependencies)


def test_every_operation_has_summary_and_tag(schema) -> None:
    ops = list(_operations(schema))
    assert len(ops) > 90
    for path, method, op in ops:
        assert op.get("summary"), f"{method.upper()} {path} has no summary"
        assert op.get("tags"), f"{method.upper()} {path} has no tag"


def test_summaries_are_unique(schema) -> None:
    summaries = [op["summary"] for _, _, op in _operations(schema)]
    assert len(summaries) == len(set(summaries))


def test_tags_are_declared(schema) -> None:
    declared = {t["name"] for t in OPENAPI_TAGS}
    used = {tag for _, _, op in _operations(schema) for tag in op["tags"]}
    assert used == declared
    assert [t["name"] for t in schema["tags"]] == [t["name"] for t in OPENAPI_TAGS]


def test_error_envelope_schema_is_used(schema) -> None:
    envelope = schema["components"]["schemas"]["ErrorEnvelope"]
    assert set(envelope["properties"]) == {"success", "data", "meta", "error"}
    for path, method, op in _operations(schema):
        for code, response in op["responses"].items():
            if code.startswith(("4", "5")):
                ref = response["content"]["application/json"]["schema"]["$ref"]
                assert ref.endswith("/ErrorEnvelope"), f"{method} {path} {code}"


def test_validation_errors_use_envelope_not_fastapi_default(schema) -> None:
    assert "HTTPValidationError" not in schema["components"]["schemas"]


def test_authenticated_routes_document_401_and_403(schema) -> None:
    checked = 0
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        if not _uses(route.dependant, deps.get_current_user):
            continue
        for method in route.methods:
            op = schema["paths"][route.path_format][method.lower()]
            assert {"401", "403"} <= set(op["responses"]), f"{method} {route.path}"
            checked += 1
    assert checked > 70


def test_path_param_routes_document_404(schema) -> None:
    for path, method, op in _operations(schema):
        if "{" in path:
            assert "404" in op["responses"], f"{method.upper()} {path}"


@pytest.mark.parametrize(
    ("path", "method"),
    [("/api/v1/documents/presign-upload", "post"), ("/api/v1/documents", "post")],
)
def test_document_upload_routes_document_413_and_415(schema, path: str, method: str) -> None:
    """The MIME allowlist (415) and size limit (413) are reachable on both routes."""
    responses = schema["paths"][path][method]["responses"]
    assert {"413", "415"} <= set(responses)
    assert "UNSUPPORTED_MEDIA_TYPE" in responses["415"]["description"]
    ref = responses["415"]["content"]["application/json"]["schema"]["$ref"]
    assert ref.endswith("/ErrorEnvelope")
