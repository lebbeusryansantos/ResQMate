import logging
import re
from typing import Any

import requests
from fastapi import APIRouter, Depends, HTTPException

from backend.security import get_current_user

logger = logging.getLogger(__name__)

PSGC_BASE_URL = "https://psgc.cloud/api/v2"
PSGC_TIMEOUT = (3, 10)
PSGC_CODE_PATTERN = re.compile(r"^[0-9]{9,10}$")
NCR_REGION_CODE = "1300000000"

router = APIRouter(
    prefix="/locations",
    tags=["Locations"]
)


def _validate_psgc_code(code: str, field_name: str) -> str:
    """Validate that a PSGC location code consists strictly of 9 or 10 ASCII digits."""
    if not isinstance(code, str) or not PSGC_CODE_PATTERN.fullmatch(code):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid {field_name} format."
        )
    return code


def _validate_psgc_payload(payload: Any) -> Any:
    """Validate that the upstream PSGC payload is a list or {'data': list} of {code, name} objects."""
    if isinstance(payload, list):
        entries = payload
    elif isinstance(payload, dict) and isinstance(payload.get("data"), list):
        entries = payload["data"]
    else:
        raise HTTPException(
            status_code=502,
            detail="Invalid response from location service."
        )

    for entry in entries:
        if not isinstance(entry, dict):
            raise HTTPException(
                status_code=502,
                detail="Invalid response from location service."
            )
        code = entry.get("code")
        name = entry.get("name")
        if (
            not isinstance(code, str)
            or not code.strip()
            or not isinstance(name, str)
            or not name.strip()
        ):
            raise HTTPException(
                status_code=502,
                detail="Invalid response from location service."
            )

    return payload


def _fetch_psgc(endpoint_path: str) -> Any:
    """Fetch and validate a PSGC Cloud API v2 endpoint using a fixed trusted base URL and timeout."""
    url = f"{PSGC_BASE_URL}/{endpoint_path.lstrip('/')}"
    try:
        response = requests.get(url, timeout=PSGC_TIMEOUT)
        response.raise_for_status()
    except requests.Timeout:
        logger.warning("PSGC request timed out for path=%s", endpoint_path)
        raise HTTPException(
            status_code=504,
            detail="Location service timed out."
        )
    except requests.RequestException as exc:
        logger.warning("PSGC upstream request failed for path=%s: %s", endpoint_path, type(exc).__name__)
        raise HTTPException(
            status_code=502,
            detail="Failed to fetch location data from upstream service."
        )

    try:
        payload = response.json()
    except ValueError:
        logger.warning("PSGC returned invalid JSON for path=%s", endpoint_path)
        raise HTTPException(
            status_code=502,
            detail="Invalid response from location service."
        )

    return _validate_psgc_payload(payload)


@router.get("/regions")
def get_regions(user: dict = Depends(get_current_user)):
    return _fetch_psgc("regions")


@router.get("/regions/{region_code}/provinces")
def get_provinces(region_code: str, user: dict = Depends(get_current_user)):
    validated_code = _validate_psgc_code(region_code, "region code")

    # NCR special case
    if validated_code == NCR_REGION_CODE:
        return [
            {
                "code": NCR_REGION_CODE,
                "name": "Metro Manila"
            }
        ]

    return _fetch_psgc(f"regions/{validated_code}/provinces")


@router.get("/regions/{region_code}/cities-municipalities")
def get_ncr_cities(region_code: str, user: dict = Depends(get_current_user)):
    validated_code = _validate_psgc_code(region_code, "region code")
    return _fetch_psgc(f"regions/{validated_code}/cities-municipalities")


@router.get("/provinces/{province_code}/cities")
def get_cities(province_code: str, user: dict = Depends(get_current_user)):
    validated_code = _validate_psgc_code(province_code, "province code")

    # NCR special case
    if validated_code == NCR_REGION_CODE:
        return _fetch_psgc(f"regions/{NCR_REGION_CODE}/cities-municipalities")

    return _fetch_psgc(f"provinces/{validated_code}/cities-municipalities")


@router.get("/cities/{city_code}/barangays")
def get_barangays(city_code: str, user: dict = Depends(get_current_user)):
    validated_code = _validate_psgc_code(city_code, "city code")
    return _fetch_psgc(f"cities-municipalities/{validated_code}/barangays")