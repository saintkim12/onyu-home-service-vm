import hashlib
import hmac
import json
import socket
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from upiece_watch import webhook
from upiece_watch.webhook import DeliveryError

SECRET = "unit-test-secret-value"
BODY = json.dumps(
    {"event": "list_changed", "delivery_id": "abc", "week": "12월 5째 주", "items": []},
    ensure_ascii=False,
    separators=(",", ":"),
)


class _Receiver:
    def __init__(self, status=200, reply=b'{"status":"ok"}', location=None):
        self.status = status
        self.reply = reply
        self.location = location
        self.requests = []
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                receiver.requests.append((self.path, self.headers, raw))
                self.send_response(receiver.status)
                if receiver.location:
                    self.send_header("Location", receiver.location)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(receiver.reply)))
                self.end_headers()
                self.wfile.write(receiver.reply)

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/hook"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


class SendTest(unittest.TestCase):
    def test_exact_body_bytes_and_default_signature(self):
        with _Receiver() as rx:
            webhook.send(BODY, rx.url, SECRET, "x-signature-256", "sha256=")
        path, headers, raw = rx.requests[0]
        self.assertEqual(path, "/hook")
        self.assertEqual(raw, BODY.encode("utf-8"))
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertTrue(headers["User-Agent"].startswith("upiece-watch/"))
        expected = "sha256=" + hmac.new(SECRET.encode("utf-8"), raw, hashlib.sha256).hexdigest()
        self.assertEqual(headers["x-signature-256"], expected)

    def test_custom_header_and_empty_prefix(self):
        with _Receiver() as rx:
            webhook.send(BODY, rx.url, SECRET, "X-Sig", "")
        _, headers, raw = rx.requests[0]
        self.assertEqual(headers["X-Sig"], hmac.new(SECRET.encode("utf-8"), raw, hashlib.sha256).hexdigest())

    def test_2xx_answers_count_as_delivered(self):
        for status, reply in ((200, b'{"status":"dedup"}'), (204, b"")):
            with self.subTest(status=status), _Receiver(status, reply) as rx:
                webhook.send(BODY, rx.url, SECRET, "x-signature-256", "sha256=")

    def test_non_2xx_statuses_are_not_delivered(self):
        for status in (401, 403, 404, 429, 500, 502, 503, 504):
            with self.subTest(status=status), _Receiver(status, b"") as rx:
                with self.assertRaises(DeliveryError) as ctx:
                    webhook.send(BODY, rx.url, SECRET, "x-signature-256", "sha256=")
                self.assertEqual(ctx.exception.status, status)

    def test_redirect_is_not_followed(self):
        with _Receiver(302, b"", location="/elsewhere") as rx:
            with self.assertRaises(DeliveryError) as ctx:
                webhook.send(BODY, rx.url, SECRET, "x-signature-256", "sha256=")
        self.assertEqual(ctx.exception.status, 302)
        self.assertEqual([path for path, _, _ in rx.requests], ["/hook"])

    def test_unreachable_has_no_status_and_leaks_neither_url_nor_secret(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            url = f"http://127.0.0.1:{probe.getsockname()[1]}/hook"
        with self.assertRaises(DeliveryError) as ctx:
            webhook.send(BODY, url, SECRET, "x-signature-256", "sha256=")
        self.assertIsNone(ctx.exception.status)
        self.assertNotIn(url, str(ctx.exception))
        self.assertNotIn(SECRET, str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
