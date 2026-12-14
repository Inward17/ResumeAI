"""
Fast JSON responses for large payloads.

FastAPI runs ``jsonable_encoder`` over every plain dict a route returns. For a list of
thousands of candidate rows that walk costs ~10x more than ``json.dumps`` itself
(0.30 s vs 0.03 s for 3,400 rows), and it runs on the event loop. ``json_response``
encodes with ``json.dumps`` and converts only the values it can't handle, using the
same rules as ``jsonable_encoder``, so the JSON body is identical.
"""
import json
from datetime import date, datetime

from fastapi.encoders import jsonable_encoder
from fastapi.responses import Response


def _default(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return jsonable_encoder(value)  # anything rarer (ObjectId, sets, enums, models): FastAPI's own rules


def json_response(content, status_code: int = 200, headers: dict | None = None) -> Response:
    # Same settings as starlette's JSONResponse
    body = json.dumps(content, default=_default, ensure_ascii=False, allow_nan=False,
                      indent=None, separators=(",", ":"))
    return Response(body.encode("utf-8"), status_code=status_code, headers=headers, media_type="application/json")
