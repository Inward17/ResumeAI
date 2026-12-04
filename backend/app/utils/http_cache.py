"""ETag responses for endpoints the frontend polls."""
import hashlib
import json

from fastapi import Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse


def etag_json(request: Request, content) -> Response:
    """JSON with a weak ETag; an empty 304 when the client already has this exact body.

    `private, no-cache` lets the browser keep the body and revalidate every time: fetch()
    sends If-None-Match by itself and hands the cached body to the page on a 304.
    """
    body = jsonable_encoder(content)
    etag = 'W/"%s"' % hashlib.sha1(json.dumps(body, sort_keys=True).encode()).hexdigest()[:20]
    headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
    if etag in [t.strip() for t in request.headers.get("if-none-match", "").split(",")]:
        return Response(status_code=304, headers=headers)
    return JSONResponse(body, headers=headers)
