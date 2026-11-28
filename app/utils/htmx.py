"""HTMX response helpers (toasts, redirects, modal events)."""
from __future__ import annotations

import json

from fastapi import Response


def hx_trigger(response: Response, events: dict) -> Response:
    existing = response.headers.get("HX-Trigger")
    data = json.loads(existing) if existing else {}
    data.update(events)
    response.headers["HX-Trigger"] = json.dumps(data)
    return response


def toast_response(
    message: str,
    level: str = "success",
    *,
    close_modal: bool = True,
    events: list[str] | None = None,
    status_code: int = 204,  # 204 = HTMX performs no swap, only processes HX-Trigger
    redirect: str | None = None,
) -> Response:
    resp = Response(status_code=status_code)
    payload: dict = {"showToast": {"message": message, "type": level}}
    if close_modal:
        payload["closeModal"] = True
    for ev in events or []:
        payload[ev] = True
    hx_trigger(resp, payload)
    if redirect:
        resp.headers["HX-Redirect"] = redirect
    return resp


def int_or_none(value: str | None) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except ValueError:
        return None
