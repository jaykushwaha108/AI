from __future__ import annotations

import hmac
from fastapi import Request
from fastapi.responses import JSONResponse

from .config import API_TOKEN


def extract_token(headers, query_params) -> str:
    auth = headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    x_tok = headers.get("x-api-token", "").strip()
    if x_tok:
        return x_tok
    return (query_params.get("token") or "").strip()


def is_token_valid(token: str) -> bool:
    if not API_TOKEN:
        return True
    return bool(token) and hmac.compare_digest(token, API_TOKEN)


async def api_auth_middleware(request: Request, call_next):
    if API_TOKEN and request.url.path.startswith("/api/"):
        tok = extract_token(request.headers, request.query_params)
        if not is_token_valid(tok):
            return JSONResponse(
                status_code=401,
                content={"error": "Unauthorized: invalid or missing API token."},
            )
    return await call_next(request)
