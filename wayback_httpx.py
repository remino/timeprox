"""HTTPX transport adapter for the Requests-based Wayback client."""

from datetime import timedelta

import httpx
import requests
from requests.adapters import BaseAdapter
from requests.structures import CaseInsensitiveDict
from requests.utils import get_encoding_from_headers


class HTTPXTransportAdapter(BaseAdapter):
    """Adapt Requests prepared requests to one shared HTTPX connection pool.

    The shared client is owned by the application. Requests sessions may close
    this adapter when their WaybackClient contexts exit, so ``close`` leaves
    the shared pool alive; the application closes it once with ``shutdown``.
    """

    def __init__(self, client=None, max_connections=6, trust_env=True):
        self.client = client or httpx.Client(
            http2=True,
            timeout=None,
            trust_env=trust_env,
            limits=httpx.Limits(
                max_connections=max_connections,
                max_keepalive_connections=max_connections,
            ),
        )

    def send(
        self,
        request,
        stream=False,
        timeout=None,
        verify=True,
        cert=None,
        proxies=None,
    ):
        """Send a prepared Requests request and return a Requests response."""
        request_timeout = _httpx_timeout(timeout)
        httpx_request = self.client.build_request(
            request.method,
            request.url,
            headers=request.headers,
            content=request.body,
            timeout=request_timeout,
        )
        try:
            # The Wayback library handles redirects itself to distinguish
            # archived redirects from Wayback replay redirects.
            upstream = self.client.send(
                httpx_request,
                stream=False,
                follow_redirects=False,
            )
        except httpx.TimeoutException as error:
            raise requests.Timeout(str(error), request=request) from error
        except httpx.RequestError as error:
            raise requests.ConnectionError(str(error), request=request) from error

        response = requests.Response()
        response.status_code = upstream.status_code
        response.headers = CaseInsensitiveDict(upstream.headers)
        response.encoding = get_encoding_from_headers(response.headers)
        response.url = str(upstream.url)
        response.reason = upstream.reason_phrase
        response.request = request
        response.connection = self
        response.raw = upstream
        response._content = upstream.content
        response._content_consumed = True
        response.elapsed = upstream.elapsed or timedelta(0)
        response.http_version = upstream.http_version
        return response

    def close(self):
        """Keep the shared HTTPX pool open when a request session closes."""

    def mount(self, session):
        """Mount this shared adapter on a per-request Wayback session."""
        for prefix in ("https://", "http://"):
            previous = session.get_adapter(prefix)
            if previous is not self:
                previous.close()
            session.mount(prefix, self)

    def shutdown(self):
        """Close the shared client at application shutdown."""
        self.client.close()


def _httpx_timeout(timeout):
    """Convert Requests' scalar or connect/read timeout into HTTPX form."""
    if isinstance(timeout, tuple):
        connect, read = timeout
        return httpx.Timeout(connect=connect, read=read, write=read, pool=connect)
    return timeout
