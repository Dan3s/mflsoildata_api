"""Viewers can browse, map and chart the data they may see, but cannot take it out of the
platform: every export endpoint answers 403 to them. The guard runs before any database
access, so these tests need no data."""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from dependencies.auth import CurrentUser, get_current_user, require_download
from main import app

EXPORTS = [
    ("/download/export", {"format": "csv"}),
    ("/dashboard/export", {}),
    ("/map/export", {}),
    ("/visualization/export", {"chart_type": "timeseries", "project_id": 1}),
]


def _user(*roles):
    return CurrentUser(sub="t", email="t@example.org", username="tester", roles=list(roles))


@pytest.fixture
def as_role():
    def make(*roles):
        app.dependency_overrides[get_current_user] = lambda: _user(*roles)
        return TestClient(app)

    yield make
    app.dependency_overrides.clear()


@pytest.mark.parametrize("path,params", EXPORTS)
def test_a_viewer_cannot_export(as_role, path, params):
    response = as_role("viewer").get(path, params=params)
    assert response.status_code == 403


@pytest.mark.parametrize("path,params", EXPORTS)
def test_a_person_without_roles_cannot_export(as_role, path, params):
    assert as_role().get(path, params=params).status_code == 403


@pytest.mark.parametrize("role", ["editor", "database_editor", "admin"])
def test_editors_and_above_pass_the_download_guard(role):
    user = _user(role)
    assert require_download(user) is user


def test_the_guard_rejects_viewers():
    with pytest.raises(HTTPException) as err:
        require_download(_user("viewer"))
    assert err.value.status_code == 403


def test_the_filter_endpoints_stay_open_to_viewers():
    """The catalogue and the explorer read /download/facets; only the file is restricted."""
    paths = {route.path for route in app.routes}
    assert "/download/facets" in paths and "/download/estimate" in paths
    for route in app.routes:
        if route.path in ("/download/facets", "/download/estimate"):
            assert all(dep.call is not require_download for dep in route.dependant.dependencies)
