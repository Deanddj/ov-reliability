"""HTTP: reporting a result to healthchecks.io and fetching the website."""

import http.client
import urllib.request

USER_AGENT = "ov-reliability monitor"


class HttpError(Exception):
    pass


class Pinger:
    def __init__(self, base_url: str, key: str, timeout: float) -> None:
        self._base_url = base_url
        self._key = key
        self._timeout = timeout

    def report(self, check: str, reason: str | None) -> None:
        suffix = "" if reason is None else "/fail"
        _request(
            f"{self._base_url}/{self._key}/{check}{suffix}",
            (reason or "ok").encode("utf-8"),
            self._timeout,
        )


def fetch(url: str, timeout: float) -> bytes:
    return _request(url, None, timeout)


def _request(url: str, data: bytes | None, timeout: float) -> bytes:
    request = urllib.request.Request(url, data=data, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body: bytes = response.read()
            return body
    # The message must not name the URL: a ping URL contains the key.
    except http.client.HTTPException as exc:
        raise HttpError(type(exc).__name__) from None
    except OSError as exc:
        raise HttpError(f"{type(exc).__name__}: {exc}") from None
