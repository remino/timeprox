import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import Mock

import httpx
import requests

from wayback_httpx import HTTPXTransportAdapter


class HTTPXTransportAdapterTests(unittest.TestCase):
    def test_http1_server_works_when_http2_is_not_available(self):
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                body = b"fallback ok"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("X-Test", "transport")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        server_thread = threading.Thread(target=server.serve_forever)
        server_thread.start()
        adapter = HTTPXTransportAdapter(trust_env=False)
        url = f"http://127.0.0.1:{server.server_port}/resource"
        session = requests.Session()
        adapter.mount(session)
        try:
            response = session.get(url, timeout=2)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, b"fallback ok")
            self.assertEqual(response.headers["X-Test"], "transport")
            self.assertEqual(response.http_version, "HTTP/1.1")
            response.close()

            session.close()
            self.assertFalse(adapter.client.is_closed)

            next_session = requests.Session()
            adapter.mount(next_session)
            next_response = next_session.get(url, timeout=2)
            self.assertEqual(next_response.status_code, 200)
            next_response.close()
            next_session.close()
        finally:
            adapter.shutdown()
            server.shutdown()
            server.server_close()
            server_thread.join()

    def test_httpx_timeout_is_translated_to_requests_timeout(self):
        client = Mock()
        client.build_request.return_value = object()
        client.send.side_effect = httpx.ConnectTimeout("timed out")
        adapter = HTTPXTransportAdapter(client=client)
        prepared = requests.Request("GET", "https://web.archive.org/").prepare()

        with self.assertRaises(requests.Timeout):
            adapter.send(prepared, timeout=3)

    def test_httpx_transport_error_is_translated_to_requests_connection_error(self):
        client = Mock()
        client.build_request.return_value = object()
        client.send.side_effect = httpx.ConnectError("connection refused")
        adapter = HTTPXTransportAdapter(client=client)
        prepared = requests.Request("GET", "https://web.archive.org/").prepare()

        with self.assertRaises(requests.ConnectionError):
            adapter.send(prepared, timeout=3)

    def test_request_session_close_does_not_close_shared_pool(self):
        client = Mock()
        adapter = HTTPXTransportAdapter(client=client)
        adapter.close()
        client.close.assert_not_called()

        adapter.shutdown()
        client.close.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
