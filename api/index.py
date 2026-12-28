"""Vercel Python Serverless entrypoint for OutreachOS (native FastAPI + exact path restoration)."""

from __future__ import annotations

import sys
from pathlib import Path
from urllib.parse import parse_qsl, urlencode

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from web_app import app  # noqa: E402


class VercelPathRestoreMiddleware:
    """Restore original URL path when Vercel rewrites '/(.*)' -> '/api/index?__vpath=/$1'."""

    def __init__(self, inner_app):
        self.inner_app = inner_app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            raw_qs = (scope.get("query_string") or b"").decode("latin-1")
            if "__vpath=" in raw_qs:
                pairs = parse_qsl(raw_qs, keep_blank_values=True)
                restored_path = None
                remaining = []
                for k, v in pairs:
                    if k == "__vpath" and restored_path is None:
                        restored_path = v if v.startswith("/") else f"/{v}"
                    else:
                        remaining.append((k, v))
                if restored_path is not None:
                    scope = dict(scope)
                    scope["path"] = restored_path
                    scope["raw_path"] = restored_path.encode("utf-8")
                    scope["query_string"] = urlencode(remaining).encode("latin-1")
        await self.inner_app(scope, receive, send)


if not getattr(app, "_vercel_path_restore_attached", False):
    app.add_middleware(VercelPathRestoreMiddleware)
    app._vercel_path_restore_attached = True
