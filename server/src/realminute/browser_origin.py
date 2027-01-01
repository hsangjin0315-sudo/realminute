import ssl
from http.server import BaseHTTPRequestHandler


def browser_origin_allowed(handler: BaseHTTPRequestHandler) -> bool:
    headers = handler.headers
    if headers.get("Sec-Fetch-Site") in ("cross-site", "same-site"):
        return False
    origin = headers.get("Origin")
    if origin is None:
        return True
    host = headers.get("Host", "").lower()
    if not host:
        return False
    scheme = headers.get("X-Forwarded-Proto")
    if scheme is None:
        scheme = "https" if isinstance(getattr(handler, "connection", None), ssl.SSLSocket) else "http"
    if scheme not in ("https", "http"):
        return False
    default_port = ":443" if scheme == "https" else ":80"
    return origin.lower() == f"{scheme}://{host.removesuffix(default_port)}"
