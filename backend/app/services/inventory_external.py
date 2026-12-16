"""Client for the external inventory-api mock/service."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx

from backend.app.config import (
    resolve_inventory_api_base_url,
    resolve_inventory_api_long_timeout_seconds,
    resolve_inventory_csv_transfer_url,
    resolve_inventory_csv_upload_url,
)

logger = logging.getLogger(__name__)

_DEFAULT_TIMEOUT = 60.0


def _long_timeout(timeout_seconds: float | None) -> float:
    """Explicit timeout, else the configurable bulk extract/load timeout."""
    if timeout_seconds is not None and timeout_seconds > 0:
        return timeout_seconds
    return resolve_inventory_api_long_timeout_seconds()


class InventoryExternalApiError(Exception):
    """Raised when an external inventory-api call fails."""


class InventoryExternalUploadError(InventoryExternalApiError):
    """Raised when the external inventory CSV upload fails."""


def _normalize_base_url(base_url: str | None) -> str:
    raw = (base_url or "").strip()
    if raw:
        return raw.rstrip("/")
    return resolve_inventory_api_base_url()


def _join_url(base_url: str, path: str) -> str:
    base = base_url if base_url.endswith("/") else f"{base_url}/"
    return urljoin(base, path.lstrip("/"))


async def call_inventory_api(
    *,
    method: str,
    path: str,
    base_url: str | None = None,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    files: dict[str, Any] | None = None,
    timeout_seconds: float = _DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Call a remote inventory-api endpoint and return a debug-friendly payload."""
    url = _join_url(_normalize_base_url(base_url), path)
    upper = (method or "GET").upper()
    try:
        async with httpx.AsyncClient(timeout=timeout_seconds) as client:
            response = await client.request(
                upper,
                url,
                params=params,
                json=json_body,
                files=files,
            )
    except httpx.TimeoutException as exc:
        raise InventoryExternalApiError(f"인벤토리 API 요청이 시간 초과되었습니다: {url}") from exc
    except httpx.RequestError as exc:
        raise InventoryExternalApiError(f"인벤토리 API 연결에 실패했습니다: {exc}") from exc

    body_text = response.text or ""
    parsed: Any
    try:
        parsed = response.json()
    except ValueError:
        parsed = body_text

    result: dict[str, Any] = {
        "ok": response.status_code < 400,
        "status_code": response.status_code,
        "url": str(response.request.url),
        "method": upper,
        "body": parsed,
        "raw_body": body_text,
    }
    if response.status_code >= 400:
        detail = body_text.strip()
        if len(detail) > 400:
            detail = detail[:400] + "…"
        result["error"] = (
            f"HTTP {response.status_code}" + (f": {detail}" if detail else "")
        )
    return result


async def upload_csv_to_external_inventory_api(
    content: bytes,
    *,
    filename: str,
    upload_url: str | None = None,
    base_url: str | None = None,
    timeout_seconds: float | None = None,
) -> dict[str, object]:
    """POST multipart ``file`` to external ``/uploadCSV``.

    Expected success payload example::

        {"filename": "t.csv", "stored_path": "/data/csv/t.csv", "size_bytes": 18}
    """
    timeout_seconds = _long_timeout(timeout_seconds)
    name = Path((filename or "upload.csv").strip()).name or "upload.csv"
    if not name.lower().endswith(".csv"):
        name = f"{name}.csv"

    if upload_url:
        url = upload_url.strip()
    elif base_url:
        url = f"{_normalize_base_url(base_url)}/uploadCSV"
    else:
        url = resolve_inventory_csv_upload_url()
    if not url:
        raise InventoryExternalUploadError("인벤토리 CSV 업로드 URL이 설정되지 않았습니다.")

    try:
        async with httpx.AsyncClient(timeout=timeout_seconds) as client:
            response = await client.post(
                url,
                files={"file": (name, content, "text/csv")},
            )
    except httpx.TimeoutException as exc:
        raise InventoryExternalUploadError("외부 인벤토리 CSV 업로드가 시간 초과되었습니다.") from exc
    except httpx.RequestError as exc:
        raise InventoryExternalUploadError(
            f"외부 인벤토리 CSV 업로드 연결에 실패했습니다: {exc}"
        ) from exc

    if response.status_code >= 400:
        detail = (response.text or "").strip()
        if len(detail) > 300:
            detail = detail[:300] + "…"
        raise InventoryExternalUploadError(
            f"외부 인벤토리 CSV 업로드 실패 (HTTP {response.status_code})"
            + (f": {detail}" if detail else "")
        )

    try:
        payload = response.json()
    except ValueError as exc:
        raise InventoryExternalUploadError(
            "외부 인벤토리 CSV 업로드 응답이 JSON이 아닙니다."
        ) from exc

    if not isinstance(payload, dict):
        raise InventoryExternalUploadError("외부 인벤토리 CSV 업로드 응답 형식이 올바르지 않습니다.")

    remote_name = Path(str(payload.get("filename") or name)).name
    if not remote_name:
        raise InventoryExternalUploadError("외부 업로드 응답에 filename이 없습니다.")
    payload["filename"] = remote_name
    logger.info(
        "inventory csv uploaded to external api filename=%s size=%s url=%s",
        remote_name,
        payload.get("size_bytes"),
        url,
    )
    return payload


async def transfer_csv_to_external_table(
    *,
    filename: str,
    tablename: str,
    display_name: str | None = None,
    description: str | None = None,
    created_by: int | None = None,
    transfer_url: str | None = None,
    base_url: str | None = None,
    timeout_seconds: float | None = None,
) -> dict[str, object]:
    """POST ``{filename, tablename, ...}`` to external ``/transferCSV2Table``."""
    timeout_seconds = _long_timeout(timeout_seconds)
    name = Path((filename or "").strip()).name
    if not name:
        raise InventoryExternalUploadError("transferCSV2Table 에 필요한 filename이 없습니다.")
    table = (tablename or "").strip()
    if not table:
        raise InventoryExternalUploadError("transferCSV2Table 에 필요한 tablename이 없습니다.")
    if len(table) > 50:
        raise InventoryExternalUploadError("tablename은 50자를 넘을 수 없습니다.")

    if transfer_url:
        url = transfer_url.strip()
    elif base_url:
        url = f"{_normalize_base_url(base_url)}/transferCSV2Table"
    else:
        url = resolve_inventory_csv_transfer_url()
    if not url:
        raise InventoryExternalUploadError("인벤토리 CSV 전환 URL이 설정되지 않았습니다.")

    body: dict[str, object] = {"filename": name, "tablename": table}
    if display_name is not None:
        body["display_name"] = display_name[:100]
    if description is not None:
        body["description"] = description[:200]
    if created_by is not None:
        body["created_by"] = int(created_by)

    try:
        async with httpx.AsyncClient(timeout=timeout_seconds) as client:
            response = await client.post(url, json=body)
    except httpx.TimeoutException as exc:
        raise InventoryExternalUploadError("외부 CSV→테이블 전환이 시간 초과되었습니다.") from exc
    except httpx.RequestError as exc:
        raise InventoryExternalUploadError(
            f"외부 CSV→테이블 전환 연결에 실패했습니다: {exc}"
        ) from exc

    if response.status_code >= 400:
        detail = (response.text or "").strip()
        if len(detail) > 300:
            detail = detail[:300] + "…"
        raise InventoryExternalUploadError(
            f"외부 CSV→테이블 전환 실패 (HTTP {response.status_code})"
            + (f": {detail}" if detail else "")
        )

    try:
        payload = response.json()
    except ValueError:
        payload = {"raw": response.text}

    if not isinstance(payload, dict):
        payload = {"result": payload}

    logger.info(
        "inventory csv transferred to table filename=%s tablename=%s url=%s",
        name,
        table,
        url,
    )
    return payload


def _raise_if_api_error(result: dict[str, Any], *, action: str) -> Any:
    if not result.get("ok"):
        detail = str(result.get("error") or result.get("raw_body") or "알 수 없는 오류")
        raise InventoryExternalApiError(f"{action} 실패: {detail}")
    return result.get("body")


def _stringify_cell(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return str(value)


def _normalize_row(row: object, columns: list[str]) -> dict[str, str]:
    if isinstance(row, dict):
        return {col: _stringify_cell(row.get(col)) for col in columns}
    if isinstance(row, (list, tuple)):
        return {
            col: _stringify_cell(row[index] if index < len(row) else "")
            for index, col in enumerate(columns)
        }
    return {col: "" for col in columns}


async def get_external_inventory_schema(
    inventory: str,
    *,
    base_url: str | None = None,
    timeout_seconds: float = _DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """GET ``/getInventorySchema?inventory=...``."""
    name = (inventory or "").strip()
    if not name:
        raise InventoryExternalApiError("inventory(테이블) 이름이 필요합니다.")
    result = await call_inventory_api(
        method="GET",
        path="/getInventorySchema",
        base_url=base_url,
        params={"inventory": name},
        timeout_seconds=timeout_seconds,
    )
    body = _raise_if_api_error(result, action="인벤토리 스키마 조회")
    if not isinstance(body, dict):
        raise InventoryExternalApiError("인벤토리 스키마 응답 형식이 올바르지 않습니다.")
    return body


async def get_external_inventory_count(
    table: str,
    *,
    base_url: str | None = None,
    timeout_seconds: float = _DEFAULT_TIMEOUT,
) -> int:
    """GET ``/getCount?table=...`` → row count."""
    name = (table or "").strip()
    if not name:
        raise InventoryExternalApiError("table 이름이 필요합니다.")
    result = await call_inventory_api(
        method="GET",
        path="/getCount",
        base_url=base_url,
        params={"table": name},
        timeout_seconds=timeout_seconds,
    )
    body = _raise_if_api_error(result, action="인벤토리 건수 조회")
    if isinstance(body, dict):
        for key in ("count", "total", "total_rows", "row_count"):
            if key in body:
                try:
                    return max(0, int(body[key]))
                except (TypeError, ValueError) as exc:
                    raise InventoryExternalApiError(
                        f"인벤토리 건수 응답이 올바르지 않습니다: {body.get(key)!r}"
                    ) from exc
    if isinstance(body, (int, float)):
        return max(0, int(body))
    raise InventoryExternalApiError("인벤토리 건수 응답에서 count를 찾지 못했습니다.")


async def get_external_inventory_records(
    table: str,
    *,
    startrow: int,
    endrow: int,
    base_url: str | None = None,
    timeout_seconds: float = _DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """GET ``/getRecordsWithRows`` (startrow/endrow are 1-based inclusive)."""
    name = (table or "").strip()
    if not name:
        raise InventoryExternalApiError("table 이름이 필요합니다.")
    start = int(startrow)
    end = int(endrow)
    if start < 1:
        raise InventoryExternalApiError("startrow는 1 이상이어야 합니다.")
    if end < start:
        raise InventoryExternalApiError("endrow는 startrow 이상이어야 합니다.")
    result = await call_inventory_api(
        method="GET",
        path="/getRecordsWithRows",
        base_url=base_url,
        params={"table": name, "startrow": start, "endrow": end},
        timeout_seconds=timeout_seconds,
    )
    body = _raise_if_api_error(result, action="인벤토리 행 조회")
    if not isinstance(body, dict):
        raise InventoryExternalApiError("인벤토리 행 조회 응답 형식이 올바르지 않습니다.")
    return body


async def preview_external_inventory_table(
    table: str,
    *,
    startrow: int = 1,
    endrow: int = 50,
    base_url: str | None = None,
    timeout_seconds: float = _DEFAULT_TIMEOUT,
) -> dict[str, object]:
    """Build a spreadsheet-friendly preview from remote schema/count/rows APIs."""
    name = (table or "").strip()
    if not name:
        raise InventoryExternalApiError("table 이름이 필요합니다.")
    start = max(1, int(startrow or 1))
    end = max(start, int(endrow or start))

    total_rows = await get_external_inventory_count(
        name, base_url=base_url, timeout_seconds=timeout_seconds
    )
    if total_rows == 0 or start > total_rows:
        schema = await get_external_inventory_schema(
            name, base_url=base_url, timeout_seconds=timeout_seconds
        )
        columns = _columns_from_schema(schema)
        return {
            "table_name": name,
            "columns": columns,
            "labels": columns,
            "rows": [],
            "startrow": start,
            "endrow": end,
            "total_rows": total_rows,
            "has_more": False,
        }

    capped_end = min(end, total_rows)
    records = await get_external_inventory_records(
        name,
        startrow=start,
        endrow=capped_end,
        base_url=base_url,
        timeout_seconds=timeout_seconds,
    )
    columns = _columns_from_records(records)
    if not columns:
        schema = await get_external_inventory_schema(
            name, base_url=base_url, timeout_seconds=timeout_seconds
        )
        columns = _columns_from_schema(schema)

    raw_rows = records.get("rows")
    if not isinstance(raw_rows, list):
        raw_rows = []
    rows = [_normalize_row(row, columns) for row in raw_rows]
    return {
        "table_name": name,
        "columns": columns,
        "labels": columns,
        "rows": rows,
        "startrow": start,
        "endrow": capped_end,
        "total_rows": total_rows,
        "has_more": capped_end < total_rows,
    }


def _columns_from_schema(schema: dict[str, Any]) -> list[str]:
    raw = schema.get("columns")
    if not isinstance(raw, list):
        return []
    columns: list[str] = []
    for item in raw:
        if isinstance(item, dict):
            name = str(item.get("name") or item.get("column") or "").strip()
        else:
            name = str(item or "").strip()
        if name and name not in columns:
            columns.append(name)
    return columns


def _columns_from_records(records: dict[str, Any]) -> list[str]:
    raw = records.get("columns")
    if isinstance(raw, list) and raw:
        columns: list[str] = []
        for item in raw:
            name = str(item or "").strip()
            if name and name not in columns:
                columns.append(name)
        return columns
    rows = records.get("rows")
    if isinstance(rows, list) and rows and isinstance(rows[0], dict):
        return [str(key) for key in rows[0].keys()]
    return []


async def list_external_inventories(
    *,
    base_url: str | None = None,
    timeout_seconds: float = _DEFAULT_TIMEOUT,
) -> list[dict[str, Any]]:
    result = await call_inventory_api(
        method="GET",
        path="/getInventoryList",
        base_url=base_url,
        timeout_seconds=timeout_seconds,
    )
    body = _raise_if_api_error(result, action="인벤토리 목록 조회")
    if isinstance(body, dict):
        for key in ("inventories", "items", "data"):
            if key not in body:
                continue
            rows = body.get(key)
            if isinstance(rows, list):
                return [row for row in rows if isinstance(row, dict)]
    if isinstance(body, list):
        return [row for row in body if isinstance(row, dict)]
    raise InventoryExternalApiError("인벤토리 목록 응답 형식이 올바르지 않습니다.")


ORIGIN_API_AUTH_BEARER = 1
ORIGIN_API_AUTH_HEADER = 2
ORIGIN_API_AUTH_TOKEN = 3
ORIGIN_API_AUTH_SNOW_TOKEN = 4
ORIGIN_API_AUTH_TYPES = frozenset(
    {
        ORIGIN_API_AUTH_BEARER,
        ORIGIN_API_AUTH_HEADER,
        ORIGIN_API_AUTH_TOKEN,
        ORIGIN_API_AUTH_SNOW_TOKEN,
    }
)
ORIGIN_API_AUTH_TOKEN_TYPES = frozenset(
    {ORIGIN_API_AUTH_TOKEN, ORIGIN_API_AUTH_SNOW_TOKEN}
)


def normalize_origin_api_auth_type(auth_type: int | None) -> int:
    resolved = ORIGIN_API_AUTH_BEARER if auth_type is None else int(auth_type)
    if resolved not in ORIGIN_API_AUTH_TYPES:
        raise InventoryExternalApiError("invalid_api_auth")
    return resolved


def is_origin_token_auth(auth_type: int | None) -> bool:
    try:
        return normalize_origin_api_auth_type(auth_type) in ORIGIN_API_AUTH_TOKEN_TYPES
    except InventoryExternalApiError:
        return False


def normalize_origin_api_method(method: str | None, *, default: str = "GET") -> str:
    text = (method or "").strip().upper() or default
    if text not in {"GET", "POST"}:
        raise InventoryExternalApiError("invalid_api_method")
    return text


def validate_origin_api_key_format(
    auth_type: int | None,
    api_key: str | None,
    *,
    token_api: str | None = None,
    snow_token_api: str | None = None,
) -> tuple[int, str | None]:
    """Validate bearer(1) / header(2) / token(3) / snow dual-token(4)."""
    resolved = normalize_origin_api_auth_type(auth_type)
    if resolved == ORIGIN_API_AUTH_TOKEN:
        if not (token_api or "").strip():
            raise InventoryExternalApiError("invalid_api_auth")
        return resolved, None
    if resolved == ORIGIN_API_AUTH_SNOW_TOKEN:
        if not (token_api or "").strip() or not (snow_token_api or "").strip():
            raise InventoryExternalApiError("invalid_api_auth")
        return resolved, None
    key = (api_key or "").strip()
    if not key:
        return resolved, None
    if resolved == ORIGIN_API_AUTH_HEADER:
        if ":" not in key:
            raise InventoryExternalApiError("invalid_api_auth")
        header_name, header_value = key.split(":", 1)
        if not header_name.strip() or not header_value.strip():
            raise InventoryExternalApiError("invalid_api_auth")
    return resolved, key


def _append_token_api_fields(
    body: dict[str, object],
    *,
    token_api: str | None,
    token_api_method: str | None,
    token_api_params: str | None,
    token_api_headers: str | None,
    snow_token_api: str | None = None,
    snow_token_api_method: str | None = None,
    snow_token_api_params: str | None = None,
    snow_token_api_headers: str | None = None,
    include_snow: bool = False,
    catalog_prefix: bool = False,
) -> None:
    """Attach APIM (+ optional snow) token fields for runtime or catalog bodies."""
    token_key = "origin_token_api" if catalog_prefix else "token_api"
    token_method_key = "origin_token_api_method" if catalog_prefix else "token_api_method"
    token_params_key = "origin_token_api_params" if catalog_prefix else "token_api_params"
    token_headers_key = "origin_token_api_headers" if catalog_prefix else "token_api_headers"
    body[token_key] = str(token_api or "").strip()
    body[token_method_key] = normalize_origin_api_method(
        token_api_method, default="POST"
    )
    token_params = (token_api_params or "").strip()
    if token_params:
        body[token_params_key] = token_params
    token_headers = (token_api_headers or "").strip()
    if token_headers:
        body[token_headers_key] = token_headers
    if not include_snow:
        return
    snow_key = "origin_snow_token_api" if catalog_prefix else "snow_token_api"
    snow_method_key = (
        "origin_snow_token_api_method" if catalog_prefix else "snow_token_api_method"
    )
    snow_params_key = (
        "origin_snow_token_api_params" if catalog_prefix else "snow_token_api_params"
    )
    snow_headers_key = (
        "origin_snow_token_api_headers" if catalog_prefix else "snow_token_api_headers"
    )
    body[snow_key] = str(snow_token_api or "").strip()
    body[snow_method_key] = normalize_origin_api_method(
        snow_token_api_method, default="POST"
    )
    snow_params = (snow_token_api_params or "").strip()
    if snow_params:
        body[snow_params_key] = snow_params
    snow_headers = (snow_token_api_headers or "").strip()
    if snow_headers:
        body[snow_headers_key] = snow_headers


def _inventory_api_client_error(result: dict[str, Any], *, default: str) -> InventoryExternalApiError:
    status = int(result.get("status_code") or 0)
    body = result.get("body")
    detail = ""
    if isinstance(body, dict):
        raw = body.get("detail") or body.get("error") or body.get("message")
        if isinstance(raw, dict):
            raw = raw.get("error") or raw.get("message") or raw
        detail = str(raw or "").strip()
    if not detail:
        detail = str(result.get("error") or result.get("raw_body") or default).strip()
    lowered = detail.lower()
    if "invalid_api_auth" in lowered:
        return InventoryExternalApiError("invalid_api_auth")
    if "invalid_api_url" in lowered:
        return InventoryExternalApiError("invalid_api_url")
    if "invalid_api_method" in lowered:
        return InventoryExternalApiError("invalid_api_method")
    if "invalid_api_params" in lowered:
        return InventoryExternalApiError("invalid_api_params")
    if "invalid_api_headers" in lowered:
        return InventoryExternalApiError("invalid_api_headers")
    if "invalid_json" in lowered:
        return InventoryExternalApiError("invalid_json")
    if "snow_token_failed" in lowered:
        return InventoryExternalApiError("snow_token_failed")
    if "apim_token_failed" in lowered:
        return InventoryExternalApiError("apim_token_failed")
    if "token_failed" in lowered:
        return InventoryExternalApiError("token_failed")
    if "retrieve_failed" in lowered:
        return InventoryExternalApiError("retrieve_failed")
    if status == 400 and not detail:
        return InventoryExternalApiError(default)
    return InventoryExternalApiError(detail or default)


async def add_external_inventory(
    *,
    table_name: str,
    origin_csv: str | None = None,
    display_name: str | None = None,
    description: str | None = None,
    created_by: int | None = None,
    origin_type: int | None = None,
    origin_api_url: str | None = None,
    origin_api_url_method: str | None = None,
    origin_api_url_params: str | None = None,
    origin_api_url_headers: str | None = None,
    origin_api_key: str | None = None,
    origin_api_auth_type: int | None = None,
    origin_token_api: str | None = None,
    origin_token_api_method: str | None = None,
    origin_token_api_params: str | None = None,
    origin_token_api_headers: str | None = None,
    origin_snow_token_api: str | None = None,
    origin_snow_token_api_method: str | None = None,
    origin_snow_token_api_params: str | None = None,
    origin_snow_token_api_headers: str | None = None,
    is_scheduled: bool | None = None,
    api_crawling_cron: str | None = None,
    base_url: str | None = None,
    timeout_seconds: float = _DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    body: dict[str, object] = {
        "table_name": table_name,
    }
    resolved_type = int(origin_type) if origin_type is not None else 1
    body["origin_type"] = resolved_type
    if resolved_type == 1:
        body["origin_csv"] = (origin_csv or "").strip()
    else:
        auth_type, key = validate_origin_api_key_format(
            origin_api_auth_type,
            origin_api_key,
            token_api=origin_token_api,
            snow_token_api=origin_snow_token_api,
        )
        if origin_csv is not None and str(origin_csv).strip():
            body["origin_csv"] = str(origin_csv).strip()
        if origin_api_url is not None:
            body["origin_api_url"] = str(origin_api_url).strip()
        body["origin_api_auth_type"] = auth_type
        body["origin_api_url_method"] = normalize_origin_api_method(
            origin_api_url_method, default="GET"
        )
        if origin_api_url_params is not None:
            body["origin_api_url_params"] = str(origin_api_url_params).strip()
        if origin_api_url_headers is not None:
            body["origin_api_url_headers"] = str(origin_api_url_headers).strip()
        if auth_type in ORIGIN_API_AUTH_TOKEN_TYPES:
            _append_token_api_fields(
                body,
                token_api=origin_token_api,
                token_api_method=origin_token_api_method,
                token_api_params=origin_token_api_params,
                token_api_headers=origin_token_api_headers,
                snow_token_api=origin_snow_token_api,
                snow_token_api_method=origin_snow_token_api_method,
                snow_token_api_params=origin_snow_token_api_params,
                snow_token_api_headers=origin_snow_token_api_headers,
                include_snow=auth_type == ORIGIN_API_AUTH_SNOW_TOKEN,
                catalog_prefix=True,
            )
            body["origin_api_key"] = ""
        else:
            # Always send key for bearer/header so omitting/empty clears the stored secret.
            body["origin_api_key"] = key or ""
        if is_scheduled is not None:
            body["is_scheduled"] = bool(is_scheduled)
        if api_crawling_cron is not None:
            body["api_crawling_cron"] = str(api_crawling_cron).strip()
    if display_name is not None:
        body["display_name"] = display_name
    if description is not None:
        body["description"] = description
    if created_by is not None:
        body["created_by"] = int(created_by)
    result = await call_inventory_api(
        method="POST",
        path="/addInventory",
        base_url=base_url,
        json_body=body,
        timeout_seconds=timeout_seconds,
    )
    if not result.get("ok"):
        raise _inventory_api_client_error(result, default="인벤토리 등록 실패")
    payload = result.get("body")
    return payload if isinstance(payload, dict) else {"result": payload}


async def test_token_issue_via_inventory_api(
    *,
    token_api: str,
    token_api_method: str | None = None,
    token_api_params: str | None = None,
    token_api_headers: str | None = None,
    base_url: str | None = None,
    timeout_seconds: float = _DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Delegate token-only probe to remote inventory-api ``POST /testTokenIssue``."""
    url = (token_api or "").strip()
    if not url.lower().startswith(("http://", "https://")):
        raise InventoryExternalApiError("invalid_api_url")
    body: dict[str, object] = {
        "token_api": url,
        "token_api_method": normalize_origin_api_method(
            token_api_method, default="POST"
        ),
    }
    if token_api_params is not None and str(token_api_params).strip():
        body["token_api_params"] = str(token_api_params).strip()
    if token_api_headers is not None and str(token_api_headers).strip():
        body["token_api_headers"] = str(token_api_headers).strip()
    result = await call_inventory_api(
        method="POST",
        path="/testTokenIssue",
        base_url=base_url,
        json_body=body,
        timeout_seconds=timeout_seconds,
    )
    status = int(result.get("status_code") or 0)
    if status == 400 or status == 422:
        raise _inventory_api_client_error(result, default="invalid_api_url")
    if status >= 500:
        raise _inventory_api_client_error(
            result,
            default=str(result.get("error") or "inventory-api testTokenIssue 호출 실패"),
        )
    payload = result.get("body")
    if isinstance(payload, dict):
        return payload
    raise InventoryExternalApiError("testTokenIssue 응답 형식이 올바르지 않습니다.")


async def test_origin_api_via_inventory_api(
    *,
    api_url: str,
    api_key: str | None = None,
    auth_type: int | None = None,
    api_method: str | None = None,
    api_params: str | None = None,
    api_headers: str | None = None,
    token_api: str | None = None,
    token_api_method: str | None = None,
    token_api_params: str | None = None,
    token_api_headers: str | None = None,
    snow_token_api: str | None = None,
    snow_token_api_method: str | None = None,
    snow_token_api_params: str | None = None,
    snow_token_api_headers: str | None = None,
    base_url: str | None = None,
    timeout_seconds: float = _DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Delegate origin API probe to remote inventory-api ``POST /testAPI``."""
    url = (api_url or "").strip()
    if not url.lower().startswith(("http://", "https://")):
        raise InventoryExternalApiError("invalid_api_url")
    resolved_auth, token = validate_origin_api_key_format(
        auth_type,
        api_key,
        token_api=token_api,
        snow_token_api=snow_token_api,
    )
    body: dict[str, object] = {
        "url": url,
        "auth_type": resolved_auth,
        "method": normalize_origin_api_method(api_method, default="GET"),
    }
    if api_params is not None and str(api_params).strip():
        body["params"] = str(api_params).strip()
    if api_headers is not None and str(api_headers).strip():
        body["headers"] = str(api_headers).strip()
    if resolved_auth in ORIGIN_API_AUTH_TOKEN_TYPES:
        _append_token_api_fields(
            body,
            token_api=token_api,
            token_api_method=token_api_method,
            token_api_params=token_api_params,
            token_api_headers=token_api_headers,
            snow_token_api=snow_token_api,
            snow_token_api_method=snow_token_api_method,
            snow_token_api_params=snow_token_api_params,
            snow_token_api_headers=snow_token_api_headers,
            include_snow=resolved_auth == ORIGIN_API_AUTH_SNOW_TOKEN,
        )
    elif token:
        body["token"] = token
    result = await call_inventory_api(
        method="POST",
        path="/testAPI",
        base_url=base_url,
        json_body=body,
        timeout_seconds=timeout_seconds,
    )
    status = int(result.get("status_code") or 0)
    if status == 400 or status == 422:
        raise _inventory_api_client_error(result, default="invalid_api_url")
    if status >= 500:
        raise _inventory_api_client_error(
            result, default=str(result.get("error") or "inventory-api testAPI 호출 실패")
        )
    payload = result.get("body")
    if isinstance(payload, dict):
        return payload
    raise InventoryExternalApiError("testAPI 응답 형식이 올바르지 않습니다.")


async def retrieve_origin_api_via_inventory_api(
    *,
    api_url: str,
    api_key: str | None = None,
    auth_type: int | None = None,
    api_method: str | None = None,
    api_params: str | None = None,
    api_headers: str | None = None,
    token_api: str | None = None,
    token_api_method: str | None = None,
    token_api_params: str | None = None,
    token_api_headers: str | None = None,
    snow_token_api: str | None = None,
    snow_token_api_method: str | None = None,
    snow_token_api_params: str | None = None,
    snow_token_api_headers: str | None = None,
    base_url: str | None = None,
    timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """Delegate fetch to inventory-api ``POST /retrieve`` (returns response_json)."""
    timeout_seconds = _long_timeout(timeout_seconds)
    url = (api_url or "").strip()
    if not url.lower().startswith(("http://", "https://")):
        raise InventoryExternalApiError("invalid_api_url")
    resolved_auth, token = validate_origin_api_key_format(
        auth_type,
        api_key,
        token_api=token_api,
        snow_token_api=snow_token_api,
    )
    body: dict[str, object] = {
        "api_url": url,
        "auth_type": resolved_auth,
        "api_method": normalize_origin_api_method(api_method, default="GET"),
    }
    if api_params is not None and str(api_params).strip():
        body["api_params"] = str(api_params).strip()
    if api_headers is not None and str(api_headers).strip():
        body["api_headers"] = str(api_headers).strip()
    if resolved_auth in ORIGIN_API_AUTH_TOKEN_TYPES:
        _append_token_api_fields(
            body,
            token_api=token_api,
            token_api_method=token_api_method,
            token_api_params=token_api_params,
            token_api_headers=token_api_headers,
            snow_token_api=snow_token_api,
            snow_token_api_method=snow_token_api_method,
            snow_token_api_params=snow_token_api_params,
            snow_token_api_headers=snow_token_api_headers,
            include_snow=resolved_auth == ORIGIN_API_AUTH_SNOW_TOKEN,
        )
    elif token:
        body["api_key"] = token
    result = await call_inventory_api(
        method="POST",
        path="/retrieve",
        base_url=base_url,
        json_body=body,
        timeout_seconds=timeout_seconds,
    )
    status = int(result.get("status_code") or 0)
    if status == 400 or status == 422:
        raise _inventory_api_client_error(result, default="invalid_api_url")
    if status == 502 or not result.get("ok"):
        raise _inventory_api_client_error(result, default="retrieve_failed")
    payload = result.get("body")
    if not isinstance(payload, dict):
        raise InventoryExternalApiError("retrieve 응답 형식이 올바르지 않습니다.")
    if "response_json" not in payload:
        raise InventoryExternalApiError("invalid_json")
    return payload


async def transfer_json_to_external_table(
    *,
    response_json: Any,
    tablename: str,
    base_url: str | None = None,
    timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """POST ``/transferJSON2Table`` to stage/replace a data table from JSON."""
    timeout_seconds = _long_timeout(timeout_seconds)
    table = (tablename or "").strip()
    if not table:
        raise InventoryExternalUploadError("transferJSON2Table 에 필요한 tablename이 없습니다.")
    if len(table) > 50:
        raise InventoryExternalUploadError("tablename은 50자를 넘을 수 없습니다.")
    result = await call_inventory_api(
        method="POST",
        path="/transferJSON2Table",
        base_url=base_url,
        json_body={"response_json": response_json, "tablename": table},
        timeout_seconds=timeout_seconds,
    )
    if not result.get("ok"):
        raise InventoryExternalUploadError(
            str(result.get("error") or "JSON→테이블 전환 실패")
        )
    payload = result.get("body")
    return payload if isinstance(payload, dict) else {"result": payload}


async def remove_external_inventory(
    table: str,
    *,
    base_url: str | None = None,
    timeout_seconds: float = _DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    result = await call_inventory_api(
        method="POST",
        path="/removeInventory",
        base_url=base_url,
        params={"table": table},
        timeout_seconds=timeout_seconds,
    )
    payload = _raise_if_api_error(result, action="인벤토리 삭제")
    return payload if isinstance(payload, dict) else {"result": payload}


async def remove_external_temp_table(
    tablename: str,
    *,
    base_url: str | None = None,
    timeout_seconds: float = _DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    result = await call_inventory_api(
        method="POST",
        path="/removeTempTable",
        base_url=base_url,
        params={"tablename": tablename},
        timeout_seconds=timeout_seconds,
    )
    payload = _raise_if_api_error(result, action="임시 테이블 삭제")
    return payload if isinstance(payload, dict) else {"result": payload}


async def list_external_inventory_apis(
    tablename: str,
    *,
    base_url: str | None = None,
    timeout_seconds: float = _DEFAULT_TIMEOUT,
) -> list[dict[str, Any]]:
    result = await call_inventory_api(
        method="GET",
        path="/getInventoryAPIList",
        base_url=base_url,
        params={"tablename": tablename},
        timeout_seconds=timeout_seconds,
    )
    body = _raise_if_api_error(result, action="인벤토리 API 목록 조회")
    if isinstance(body, dict):
        for key in ("apis", "items", "data"):
            if key not in body:
                continue
            rows = body.get(key)
            if isinstance(rows, list):
                return [row for row in rows if isinstance(row, dict)]
        # Some payloads may nest under a single inventory object.
        nested = body.get("inventory")
        if isinstance(nested, dict) and isinstance(nested.get("apis"), list):
            return [row for row in nested["apis"] if isinstance(row, dict)]
    if isinstance(body, list):
        return [row for row in body if isinstance(row, dict)]
    raise InventoryExternalApiError("인벤토리 API 목록 응답 형식이 올바르지 않습니다.")


async def add_external_inventory_api(
    payload: dict[str, Any],
    *,
    base_url: str | None = None,
    timeout_seconds: float = _DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    result = await call_inventory_api(
        method="POST",
        path="/addInventoryAPI",
        base_url=base_url,
        json_body=payload,
        timeout_seconds=timeout_seconds,
    )
    body = _raise_if_api_error(result, action="인벤토리 API 생성")
    return body if isinstance(body, dict) else {"result": body}


async def update_external_inventory_api(
    payload: dict[str, Any],
    *,
    base_url: str | None = None,
    timeout_seconds: float = _DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    result = await call_inventory_api(
        method="POST",
        path="/updateInventoryAPI",
        base_url=base_url,
        json_body=payload,
        timeout_seconds=timeout_seconds,
    )
    body = _raise_if_api_error(result, action="인벤토리 API 수정")
    return body if isinstance(body, dict) else {"result": body}


async def remove_external_inventory_api(
    *,
    tablename: str,
    api_name: str,
    base_url: str | None = None,
    timeout_seconds: float = _DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    result = await call_inventory_api(
        method="POST",
        path="/removeInventoryAPI",
        base_url=base_url,
        params={"tablename": tablename, "api_name": api_name},
        timeout_seconds=timeout_seconds,
    )
    body = _raise_if_api_error(result, action="인벤토리 API 삭제")
    return body if isinstance(body, dict) else {"result": body}


async def reload_external_inventory_api(
    tablename: str,
    *,
    base_url: str | None = None,
    timeout_seconds: float = _DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    result = await call_inventory_api(
        method="POST",
        path="/reloadAPI",
        base_url=base_url,
        params={"tablename": tablename},
        timeout_seconds=timeout_seconds,
    )
    body = _raise_if_api_error(result, action="인벤토리 API reload")
    return body if isinstance(body, dict) else {"result": body}


async def execute_external_inventory_api(
    *,
    table_name: str,
    api_name: str,
    params: dict[str, Any] | None = None,
    base_url: str | None = None,
    timeout_seconds: float = _DEFAULT_TIMEOUT,
) -> Any:
    result = await call_inventory_api(
        method="GET",
        path=f"/inv/{table_name}/{api_name}",
        base_url=base_url,
        params=params,
        timeout_seconds=timeout_seconds,
    )
    return _raise_if_api_error(result, action="인벤토리 API 실행")
