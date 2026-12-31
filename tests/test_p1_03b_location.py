"""
Isolated security & reliability regression tests for P1-03B-01
(PSGC Location Proxy Hardening).

Mocks all upstream requests to psgc.cloud and uses an isolated temporary SQLite DB.
"""

import os
import shutil
import tempfile
from unittest.mock import MagicMock, patch

import pytest
import requests
from fastapi.testclient import TestClient
from sqlalchemy import text

# Configure isolated test environment BEFORE importing backend modules
_TEST_TMP_DIR = tempfile.mkdtemp(prefix="resqmate_p1_03b_loc_test_")
_TEST_DB_PATH = os.path.join(_TEST_TMP_DIR, "test_resqmate_p1_03b_loc.db")
os.environ["DATABASE_URL"] = f"sqlite:///{_TEST_DB_PATH}"
os.environ["JWT_SECRET"] = "p1-03b-location-isolated-test-jwt-secret-at-least-32-bytes"

from backend.database import Base, engine  # noqa: E402
from backend.main import app  # noqa: E402
from backend.routes.location import PSGC_TIMEOUT  # noqa: E402
from backend.routes.users import pwd_context  # noqa: E402

assert str(engine.url).startswith("sqlite:///") and _TEST_TMP_DIR in str(engine.url), (
    f"Refusing to run tests against non-isolated database: {engine.url}"
)


@pytest.fixture(scope="session", autouse=True)
def cleanup_temp_dir():
    yield
    engine.dispose()
    shutil.rmtree(_TEST_TMP_DIR, ignore_errors=True)


@pytest.fixture(autouse=True)
def reset_database():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    yield


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def _auth_headers(client: TestClient) -> dict:
    email = "locuser@example.com"
    password = "UserPassword123!"
    hashed = pwd_context.hash(password)
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO users (first_name, last_name, email, password, role, phone_number, dob)
                VALUES ('Loc', 'User', :email, :password, 'community_user', '09170000101', '1995-01-01')
                """
            ),
            {"email": email, "password": hashed},
        )
    res = client.post("/users/login", json={"email": email, "password": password})
    assert res.status_code == 200
    return {"Authorization": f"Bearer {res.json()['token']}"}


def _mock_response(payload=None, *, status_code: int = 200, json_error: bool = False):
    resp = MagicMock()
    resp.status_code = status_code
    if status_code >= 400:
        http_err = requests.HTTPError(f"{status_code} Upstream Failure")
        resp.raise_for_status.side_effect = http_err
    else:
        resp.raise_for_status.return_value = None
    if json_error:
        resp.json.side_effect = ValueError("No JSON object could be decoded")
    else:
        resp.json.return_value = payload
    return resp


def test_all_location_endpoints_require_authentication(client):
    endpoints = [
        "/locations/regions",
        "/locations/regions/0400000000/provinces",
        "/locations/regions/1300000000/cities-municipalities",
        "/locations/provinces/0402100000/cities",
        "/locations/cities/0402103000/barangays",
    ]
    with patch("backend.routes.location.requests.get") as mock_get:
        for path in endpoints:
            res = client.get(path)
            assert res.status_code == 401
        mock_get.assert_not_called()


def test_valid_endpoints_and_timeouts_for_list_and_data_object_responses(client):
    headers = _auth_headers(client)

    list_payload = [{"code": "0400000000", "name": "CALABARZON"}]
    dict_payload = {"data": [{"code": "0402100000", "name": "Cavite"}]}

    cases = [
        ("/locations/regions", "https://psgc.cloud/api/v2/regions", list_payload),
        (
            "/locations/regions/0400000000/provinces",
            "https://psgc.cloud/api/v2/regions/0400000000/provinces",
            dict_payload,
        ),
        (
            "/locations/regions/1300000000/cities-municipalities",
            "https://psgc.cloud/api/v2/regions/1300000000/cities-municipalities",
            list_payload,
        ),
        (
            "/locations/provinces/0402100000/cities",
            "https://psgc.cloud/api/v2/provinces/0402100000/cities-municipalities",
            dict_payload,
        ),
        (
            "/locations/cities/0402103000/barangays",
            "https://psgc.cloud/api/v2/cities-municipalities/0402103000/barangays",
            list_payload,
        ),
        # Also accept valid 9-digit legacy PSGC codes
        (
            "/locations/cities/137404000/barangays",
            "https://psgc.cloud/api/v2/cities-municipalities/137404000/barangays",
            {"data": [{"code": "137404001", "name": "Alicia"}]},
        ),
    ]

    for route_path, expected_url, payload in cases:
        with patch("backend.routes.location.requests.get", return_value=_mock_response(payload)) as mock_get:
            res = client.get(route_path, headers=headers)
        assert res.status_code == 200
        assert res.json() == payload
        mock_get.assert_called_once_with(expected_url, timeout=PSGC_TIMEOUT)
        assert PSGC_TIMEOUT == (3, 10)


def test_ncr_special_cases_preserved(client):
    headers = _auth_headers(client)

    # NCR provinces returns Metro Manila directly without calling upstream
    with patch("backend.routes.location.requests.get") as mock_get:
        prov_res = client.get("/locations/regions/1300000000/provinces", headers=headers)
    assert prov_res.status_code == 200
    assert prov_res.json() == [{"code": "1300000000", "name": "Metro Manila"}]
    mock_get.assert_not_called()

    # NCR province cities proxies to regions/1300000000/cities-municipalities with timeout
    ncr_cities = {"data": [{"code": "1380600000", "name": "City of Manila"}]}
    with patch("backend.routes.location.requests.get", return_value=_mock_response(ncr_cities)) as mock_get:
        city_res = client.get("/locations/provinces/1300000000/cities", headers=headers)
    assert city_res.status_code == 200
    assert city_res.json() == ncr_cities
    mock_get.assert_called_once_with(
        "https://psgc.cloud/api/v2/regions/1300000000/cities-municipalities",
        timeout=PSGC_TIMEOUT,
    )


@pytest.mark.parametrize(
    "bad_code",
    [
        "12345678",              # 8 digits (too short)
        "12345678901",           # 11 digits (too long)
        "130000000a",            # non-digit letter
        "1300000000 ",           # trailing space
        " 1300000000",           # leading space
        "..regions",             # dot-dot prefix reaching handler
        "1300000000%3Ffoo=bar",  # encoded query injection
        "1300000000%23frag",     # encoded fragment injection
        "abc",
        "٠١٢٣٤٥٦٧٨٩",            # non-ASCII Unicode digits
    ],
)
def test_invalid_codes_rejected_with_400_without_upstream_call(client, bad_code):
    headers = _auth_headers(client)
    paths = [
        f"/locations/regions/{bad_code}/provinces",
        f"/locations/regions/{bad_code}/cities-municipalities",
        f"/locations/provinces/{bad_code}/cities",
        f"/locations/cities/{bad_code}/barangays",
    ]
    with patch("backend.routes.location.requests.get") as mock_get:
        for path in paths:
            res = client.get(path, headers=headers)
            assert res.status_code == 400, f"Expected 400 for {path}, got {res.status_code}: {res.text}"
        mock_get.assert_not_called()


def test_path_traversal_strings_blocked_at_route_and_validator(client):
    from fastapi import HTTPException
    from backend.routes.location import _validate_psgc_code

    headers = _auth_headers(client)
    # Direct validator rejects raw traversal/query/slash payloads with 400
    for payload in ("..", "../regions", "1300000000/../regions", "1300000000?a=1", "1300000000#x"):
        with pytest.raises(HTTPException) as exc_info:
            _validate_psgc_code(payload, "region code")
        assert exc_info.value.status_code == 400

    # HTTP-level traversal attempts never trigger an upstream PSGC call
    with patch("backend.routes.location.requests.get") as mock_get:
        for path in (
            "/locations/regions/../provinces",
            "/locations/regions/1300000000%2F..%2Fregions/provinces",
        ):
            res = client.get(path, headers=headers)
            assert res.status_code in (400, 404)
        mock_get.assert_not_called()


def test_upstream_timeout_returns_sanitized_504(client):
    headers = _auth_headers(client)
    with patch(
        "backend.routes.location.requests.get",
        side_effect=requests.Timeout("internal socket read timed out at 10.0.0.1"),
    ):
        res = client.get("/locations/regions", headers=headers)
    assert res.status_code == 504
    assert res.json()["detail"] == "Location service timed out."
    assert "10.0.0.1" not in res.text


def test_upstream_http_error_and_connection_error_return_sanitized_502(client):
    headers = _auth_headers(client)

    with patch("backend.routes.location.requests.get", return_value=_mock_response(status_code=503)):
        http_res = client.get("/locations/regions", headers=headers)
    assert http_res.status_code == 502
    assert http_res.json()["detail"] == "Failed to fetch location data from upstream service."

    with patch(
        "backend.routes.location.requests.get",
        side_effect=requests.ConnectionError("DNS resolution failed for internal proxy"),
    ):
        conn_res = client.get("/locations/cities/0402103000/barangays", headers=headers)
    assert conn_res.status_code == 502
    assert conn_res.json()["detail"] == "Failed to fetch location data from upstream service."
    assert "DNS" not in conn_res.text


@pytest.mark.parametrize(
    "bad_payload,json_error",
    [
        (None, True),                                         # Invalid JSON
        ({"error": "upstream html"}, False),                  # Dict without 'data' list
        ({"data": "not-a-list"}, False),                      # 'data' is not a list
        ("plain-string", False),                              # String payload
        ([123, 456], False),                                  # Non-dict entries
        ([{"code": "0400000000"}], False),                    # Missing 'name'
        ([{"name": "CALABARZON"}], False),                    # Missing 'code'
        ([{"code": "", "name": "CALABARZON"}], False),        # Empty 'code'
        ([{"code": "0400000000", "name": "   "}], False),     # Whitespace 'name'
        ({"data": [{"code": 400000000, "name": "Bad"}]}, False),  # Non-string 'code'
    ],
)
def test_invalid_json_and_unexpected_payload_structures_return_502(client, bad_payload, json_error):
    headers = _auth_headers(client)
    with patch(
        "backend.routes.location.requests.get",
        return_value=_mock_response(bad_payload, json_error=json_error),
    ):
        res = client.get("/locations/regions", headers=headers)
    assert res.status_code == 502
    assert res.json()["detail"] == "Invalid response from location service."


@pytest.mark.parametrize("empty_payload", [[], {"data": []}])
def test_valid_empty_location_responses_return_200(client, empty_payload):
    headers = _auth_headers(client)
    with patch("backend.routes.location.requests.get", return_value=_mock_response(empty_payload)):
        res = client.get("/locations/cities/0402103000/barangays", headers=headers)
    assert res.status_code == 200
    assert res.json() == empty_payload


def test_upstream_404_is_sanitized_to_502(client):
    headers = _auth_headers(client)
    with patch("backend.routes.location.requests.get", return_value=_mock_response(status_code=404)):
        res = client.get("/locations/provinces/9999999999/cities", headers=headers)
    assert res.status_code == 502
    assert res.json()["detail"] == "Failed to fetch location data from upstream service."

