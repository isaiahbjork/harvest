"""Serve one night of the sample sites over HTTP, to look at them in a browser.

Browsers resolve *.localhost to this machine, so http://pellbrook.localhost:8001/ reaches the Pellbrook site.
"""

from __future__ import annotations

from datetime import date
from http import HTTPStatus
from wsgiref.simple_server import WSGIRequestHandler, make_server

import httpx

from .sites import HOSTS, SampleSites


class _Quiet(WSGIRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass


def serve_sites(night: date, port: int) -> None:
    sites = SampleSites(night)

    def app(environ, start_response):  # type: ignore[no-untyped-def]
        host = environ.get("HTTP_HOST", "").split(":")[0].replace(".localhost", ".test")
        if host not in HOSTS:
            links = "".join(
                f'<li><a href="http://{h.replace(".test", ".localhost")}:{port}/">{h}</a></li>' for h in HOSTS
            )
            start_response("200 OK", [("content-type", "text/html; charset=utf-8")])
            return [f"<h1>Sample sites, night of {night}</h1><ul>{links}</ul>".encode()]
        query = environ.get("QUERY_STRING")
        url = f"https://{host}{environ.get('PATH_INFO', '/')}" + (f"?{query}" if query else "")
        resp = sites(httpx.Request("GET", url))
        start_response(f"{resp.status_code} {HTTPStatus(resp.status_code).phrase}", list(resp.headers.items()))
        return [resp.content]

    with make_server("127.0.0.1", port, app, handler_class=_Quiet) as httpd:
        print(f"Sample sites for the night of {night}: http://localhost:{port}/  (Ctrl-C to stop)")
        httpd.serve_forever()
