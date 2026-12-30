"""One signed POST of a stored change body. Redirects are never followed."""

import hashlib
import hmac
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .listing import USER_AGENT

TIMEOUT = 40


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = build_opener(_NoRedirect)


class DeliveryError(Exception):
    """Not delivered. status is the HTTP status, or None when no answer came back."""

    def __init__(self, status, detail):
        super().__init__(detail)
        self.status = status


def send(body_text, url, secret, signature_header, signature_prefix):
    body = body_text.encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    try:
        request = Request(
            url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
                signature_header: signature_prefix + digest,
            },
        )
        with _OPENER.open(request, timeout=TIMEOUT) as response:
            status = response.status
    except HTTPError as exc:
        raise DeliveryError(exc.code, f"HTTP {exc.code}") from None
    except URLError as exc:
        raise DeliveryError(None, f"URLError: {exc.reason}") from None
    except Exception as exc:
        raise DeliveryError(None, type(exc).__name__) from None
    if not 200 <= status < 300:
        raise DeliveryError(status, f"HTTP {status}")
