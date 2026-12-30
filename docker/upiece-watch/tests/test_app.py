import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest

from upiece_watch import app, listing
from upiece_watch.listing import CheckError
from upiece_watch.store import StateError
from upiece_watch.webhook import DeliveryError, send

HERE = os.path.dirname(__file__)
SECRET = "unit-test-secret-value"
URL = "https://relay.example.invalid/hook/unit-test-token"
HOST = "relay.example.invalid"
WEEK = "12월 5째 주"
A = ("1001", "곡 가", ["3"])
B = ("1002", "곡 나", ["2"])
C = ("1003", "곡 다", ["3"])
D = ("1004", "곡 라", ["6"])
E = ("1005", "곡 마", ["4"])
NAV = (
    "<div class='page-nav'><ul><li><a class=\"num on\" "
    "href=\"https://www.upiece.co.kr/msheet/listfree?&page=1\">1</a></li></ul></div>"
)


def read_fixture(name):
    with open(os.path.join(HERE, "fixtures", name), encoding="utf-8") as f:
        return f.read()


def row(song_id, title, parts):
    spans = "".join(
        f'<span class="indicator-part{" on" if str(n) in parts else ""} " data-no="{n}"></span>'
        for n in (1, 2, 3, 4, 6, 8)
    )
    return (
        '<div class="row-float line-bottom list-row">'
        f'<a href="/cmall/item/{song_id}" class="a_title txtlimiter">{title}</a>'
        f'<a href="/cmall/item/{song_id}" class="a_album txtlimiter">테스트 앨범</a>'
        f'<a href="/cmall/item/{song_id}" class="a_artist txtlimiter">테스트 가수</a>'
        f'<button data-id="{song_id}" class="hov-part f-color-point1">보유 파트보기</button>'
        f'<div class="part-info-{song_id}">{spans}</div>'
        "</div>\n"
    )


def page(week, rows):
    heading = f"<h2><span>{week}</span> 50원 악보</h2>" if week else "<h2>일주일 한정특가 ★ 50원 악보!</h2>"
    return "<html><body>" + heading + '<div class="list-body">' + "".join(row(*r) for r in rows) + "</div>" + NAV + "</body></html>"


def config(dir_path, **overrides):
    values = dict(
        source_url=listing.SOURCE_URL,
        webhook_url=URL,
        webhook_secret=SECRET,
        signature_header="x-signature-256",
        signature_prefix="sha256=",
        check_interval=480 * 60,
        check_retry=60 * 60,
        delivery_retry=45 * 60,
        state_path=os.path.join(dir_path, "state.json"),
        heartbeat_path=os.path.join(dir_path, "health.json"),
    )
    values.update(overrides)
    return app.Config(**values)


class Source:
    def __init__(self, html):
        self.html = html
        self.error = None

    def __call__(self, url):
        if self.error is not None:
            raise self.error
        return self.html


class Sender:
    """Records every attempt's body text; each call pops one outcome (an exception means not delivered)."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = []
        self.on_call = None

    def __call__(self, body_text, url, secret, header, prefix):
        self.calls.append(body_text)
        if self.on_call is not None:
            self.on_call()
        outcome = self.outcomes.pop(0) if self.outcomes else None
        if isinstance(outcome, Exception):
            raise outcome


class WatcherTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="uw-app-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.cfg = config(self.dir)
        self.logs = io.StringIO()
        app.setup_logging(self.cfg, self.logs)
        self.source = Source(page(WEEK, [A, B, C]))
        self.sent = Sender()

    def watcher(self, cfg=None, send=None):
        return app.Watcher(cfg or self.cfg, fetch=self.source, send=send or self.sent)

    def started(self):
        w = self.watcher()
        w.load()
        w.run_check()
        return w

    def state_bytes(self):
        with open(self.cfg.state_path, "rb") as f:
            return f.read()

    def assert_no_secrets_logged(self):
        text = self.logs.getvalue()
        for secret in (URL, HOST, SECRET):
            self.assertNotIn(secret, text)

    def test_first_run_saves_songs_as_seen_and_sends_nothing(self):
        self.source.html = read_fixture("listsfree_trimmed.html")
        w = self.watcher()
        w.load()
        w.run_check()
        with open(self.cfg.state_path, encoding="utf-8") as f:
            state = json.load(f)
        self.assertEqual(state["week"], "12월 5째 주")
        self.assertEqual(len(state["songs"]), 15)
        self.assertEqual(state["pending"], [])
        self.assertEqual(self.sent.calls, [])
        self.assertIn("first run: week=12월 5째 주 songs=15 pages=1; saved as already seen, nothing sent", self.logs.getvalue())

    def test_failed_fetch_zero_songs_and_corrupt_state_keep_the_saved_state(self):
        w = self.started()
        before = self.state_bytes()
        self.source.error = CheckError("HTTP 500 from source")
        self.assertEqual(w.run_check(), self.cfg.check_retry)
        self.source.error = None
        self.source.html = "<html><body><h2>12월 5째 주</h2></body></html>"
        self.assertEqual(w.run_check(), self.cfg.check_retry)
        self.assertEqual(self.state_bytes(), before)
        self.assertIn("check failed: HTTP 500 from source; saved state unchanged", self.logs.getvalue())
        self.assertIn("check failed: page 1 has no songs; saved state unchanged", self.logs.getvalue())
        with open(self.cfg.state_path, "wb") as f:
            f.write(b'{"schema": 1, "week"')
        corrupt = self.state_bytes()
        with self.assertRaises(StateError):
            self.watcher().load()
        self.assertEqual(self.state_bytes(), corrupt)

    def test_change_is_saved_before_send_and_restart_resends_identical_bytes(self):
        w = self.started()
        self.source.html = page(WEEK, [A, B, C, D])
        saved_before_send = []

        def check_file():
            with open(self.cfg.state_path, encoding="utf-8") as f:
                pending = json.load(f)["pending"]
            saved_before_send.append(pending[0]["body"])

        self.sent.outcomes = [DeliveryError(503, "HTTP 503")]
        self.sent.on_call = check_file
        w.run_check()
        body = w.state["pending"][0]["body"]
        w.deliver_head()
        self.assertEqual(saved_before_send, [body])
        self.assertEqual(len(w.state["pending"]), 1)

        later = Sender()
        restarted = self.watcher(send=later)
        restarted.load()
        self.assertEqual(restarted.state["pending"][0]["body"], body)
        restarted.deliver_head()
        self.assertEqual(restarted.state["pending"], [])
        attempts = self.sent.calls + later.calls
        self.assertEqual([text.encode("utf-8") for text in attempts], [body.encode("utf-8")] * 2)
        payload = json.loads(body)
        self.assertEqual([item["id"] for item in payload["items"]], ["1004"])

    def test_503_403_and_redirect_stay_pending_with_their_log_line(self):
        w = self.started()
        self.source.html = page(WEEK, [A, B, C, D])
        w.run_check()
        cases = (
            (503, "webhook temporarily unavailable (HTTP 503)", " INFO "),
            (403, "webhook rejected delivery (HTTP 403); check WEBHOOK_URL and WEBHOOK_SECRET", " ERROR "),
            (302, "webhook answered HTTP 302; redirects are not followed", " ERROR "),
        )
        for status, phrase, level in cases:
            with self.subTest(status=status):
                self.logs.seek(0)
                self.logs.truncate(0)
                self.sent.outcomes = [DeliveryError(status, f"HTTP {status}")]
                w.deliver_head()
                lines = [line for line in self.logs.getvalue().splitlines() if phrase in line]
                self.assertEqual(len(lines), 1)
                self.assertIn(level, lines[0])
                self.assertIn("stays pending (1)", lines[0])
                self.assertEqual(len(w.state["pending"]), 1)
                self.assert_no_secrets_logged()

    def test_success_removes_pending_and_is_never_resent(self):
        w = self.started()
        self.source.html = page(WEEK, [A, B, C, D])
        w.run_check()
        w.deliver_head()
        self.assertEqual(w.state["pending"], [])
        restarted = self.watcher()
        restarted.load()
        self.assertEqual(restarted.state["pending"], [])
        self.assertEqual(len(self.sent.calls), 1)

    def test_queued_changes_go_out_in_order_and_none_is_lost(self):
        w = self.started()
        self.source.html = page(WEEK, [A, B, C, D])
        w.run_check()
        self.source.html = page(WEEK, [A, B, C, D, E])
        w.run_check()
        ids = [entry["delivery_id"] for entry in w.state["pending"]]
        self.sent.outcomes = [DeliveryError(503, "HTTP 503")]
        w.deliver_head()
        self.assertEqual(len(w.state["pending"]), 2)
        w.deliver_head()
        w.deliver_head()
        sent_ids = [json.loads(text)["delivery_id"] for text in self.sent.calls]
        self.assertEqual(sent_ids, [ids[0], ids[0], ids[1]])
        self.assertEqual(w.state["pending"], [])

    def test_removed_and_returned_song_gets_a_new_delivery(self):
        w = self.started()
        self.source.html = page(WEEK, [B, C])
        w.run_check()
        self.assertEqual(w.state["pending"], [])
        self.source.html = page(WEEK, [A, B, C])
        w.run_check()
        self.sent.outcomes = [DeliveryError(503, "HTTP 503")]
        w.deliver_head()
        self.source.html = page(WEEK, [B, C])
        w.run_check()
        self.source.html = page(WEEK, [A, B, C])
        w.run_check()
        first, second = w.state["pending"]
        self.assertNotEqual(first["delivery_id"], second["delivery_id"])
        self.assertNotEqual(first["body"], second["body"])

    def test_week_only_change_sends_nothing_and_updates_state(self):
        w = self.started()
        self.source.html = page("12월 6째 주", [A, B, C])
        w.run_check()
        self.assertEqual(w.state["week"], "12월 6째 주")
        self.assertEqual(w.state["pending"], [])
        self.assertEqual(self.sent.calls, [])
        self.assertIn("week heading changed: 12월 5째 주 -> 12월 6째 주", self.logs.getvalue())

    def test_removed_songs_send_nothing_and_update_state(self):
        w = self.started()
        self.source.html = page(WEEK, [A, B])
        w.run_check()
        self.assertEqual(sorted(w.state["songs"]), ["1001", "1002"])
        self.assertEqual(w.state["pending"], [])
        self.assertEqual(self.sent.calls, [])

    def test_missing_week_heading_sends_an_empty_week_with_the_songs(self):
        w = self.started()
        self.source.html = page(None, [A, B, C, D])
        w.run_check()
        payload = json.loads(w.state["pending"][0]["body"])
        self.assertEqual(payload["week"], "")
        self.assertEqual([item["id"] for item in payload["items"]], ["1004"])
        self.assertIn("week heading not found; using an empty week", self.logs.getvalue())

    def test_missing_url_stays_pending_and_is_logged(self):
        self._stays_pending_without("webhook_url", "", "WEBHOOK_URL missing")

    def test_missing_secret_stays_pending_and_is_logged(self):
        self._stays_pending_without("webhook_secret", "", "WEBHOOK_SECRET missing")

    def _stays_pending_without(self, field, value, phrase):
        w = self.started()
        self.source.html = page(WEEK, [A, B, C, D])
        w.run_check()
        before = self.state_bytes()
        cfg = config(self.dir, **{field: value})
        other = self.watcher(cfg=cfg)
        other.load()
        other.deliver_head()
        self.assertEqual(self.sent.calls, [])
        self.assertEqual(self.state_bytes(), before)
        self.assertIn(phrase, self.logs.getvalue())
        self.assert_no_secrets_logged()

    def test_redaction_covers_exception_text_and_traceback(self):
        try:
            raise RuntimeError(f"relay said {URL} with {SECRET} at {HOST}")
        except RuntimeError:
            app.LOG.exception("boom %s", URL)
        text = self.logs.getvalue()
        self.assertIn("<redacted>", text)
        self.assert_no_secrets_logged()


class HealthTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="uw-health-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = os.path.join(self.dir, "health.json")
        self.now = 1_800_000_000.0

    def check(self, beat):
        if beat is None:
            with contextlib.suppress(FileNotFoundError):
                os.remove(self.path)
        else:
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump(beat, f)
        with contextlib.redirect_stdout(io.StringIO()):
            return app.healthcheck(self.path, now=self.now)

    def test_unhealthy_only_after_a_day_without_a_successful_check(self):
        day = 24 * 3600
        self.assertEqual(self.check({"since": self.now - 25 * 3600, "last_ok": None}), 1)
        self.assertEqual(self.check({"since": self.now - 25 * 3600, "last_ok": self.now - 2 * 3600}), 0)
        self.assertEqual(self.check({"since": self.now - 3600, "last_ok": None}), 0)
        self.assertEqual(self.check({"since": self.now - 2 * day, "last_ok": self.now - day - 1}), 1)
        self.assertEqual(self.check(None), 1)


class ConfigTest(unittest.TestCase):
    def test_malformed_webhook_url_does_not_crash_or_leak(self):
        url = "https://[relay.example.invalid/hook"
        config = app.load_config({"WEBHOOK_URL": url, "WEBHOOK_SECRET": "s3cret"})
        out = io.StringIO()
        app.setup_logging(config, out)
        app.LOG.error("cannot use %s", url)
        self.assertNotIn("relay.example.invalid", out.getvalue())
        with self.assertRaises(DeliveryError) as raised:
            send("{}", url, "s3cret", config.signature_header, config.signature_prefix)
        self.assertNotIn("relay.example.invalid", str(raised.exception))

    def test_defaults(self):
        cfg = app.load_config({})
        self.assertEqual(cfg.signature_header, "x-signature-256")
        self.assertEqual(cfg.signature_prefix, "sha256=")
        self.assertEqual((cfg.check_interval, cfg.check_retry, cfg.delivery_retry), (28800, 3600, 2700))
        self.assertEqual(cfg.source_url, listing.SOURCE_URL)

    def test_invalid_values_are_refused(self):
        for env in ({"CHECK_INTERVAL_MINUTES": "0"}, {"DELIVERY_RETRY_MINUTES": "soon"}, {"WEBHOOK_SIGNATURE_HEADER": "bad header"}):
            with self.subTest(env=env), self.assertRaises(app.ConfigError):
                app.load_config(env)


if __name__ == "__main__":
    unittest.main()
