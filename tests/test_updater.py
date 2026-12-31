"""執行：python3 -m unittest tests.test_updater"""

import errno
import json
import os
import tempfile
import unittest
import urllib.error
import urllib.request
from unittest import mock

import updater
from web.server import start
from web.snapshot import Snapshot

V4 = "203.0.113.5"
V6 = "2606:4700:4700::1111"


def rec(id, name, kind, content, ttl=60, proxied=False):
    return {
        "id": id,
        "name": name,
        "type": kind,
        "content": content,
        "ttl": ttl,
        "proxied": proxied,
    }


class FakeZone(updater.Cloudflare):
    """記下寫入動作，不連網路。"""

    def __init__(self, domain="example.com", names=(), records=(), broken=(), **options):
        super().__init__(
            "token", "zone", domain, list(names), 60, options.pop("dry_run", False), **options
        )
        self.records = list(records)
        self.broken = broken
        self.calls = []

    def list_records(self):
        self.calls.append(("LIST", None))
        return list(self.records)

    def _call(self, path, method="GET", payload=None):
        if payload and payload["name"] in self.broken:
            raise RuntimeError("Cloudflare 500")
        self.calls.append((method, payload and payload["name"]))
        return {}


def new_state():
    return {"applied": {}, "checked_at": 0.0}


class ParsingTest(unittest.TestCase):
    def test_public_ipv4(self):
        for value in ("112.118.9.35", " 220.246.129.116\n"):
            self.assertTrue(updater.is_public_ipv4(value), value)
        for value in ("10.0.0.1", "100.64.1.1", "127.0.0.1", "224.0.0.1", "240.0.0.1", "0.0.0.0", V6, "x"):
            self.assertFalse(updater.is_public_ipv4(value), value)

    def test_public_ipv6(self):
        for value in (V6, " 2001:4860:4860::8888\n", "2400:cb00::1"):
            self.assertTrue(updater.is_public_ipv6(value), value)
        for value in (
            "fe80::1", "fd12:3456:789a::1", "::", "::1", "2001::1", "2001:db8::1", "2001:20::1",
            "2002:c000:201::", "3fff::1", "64:ff9b::1", "fec0::1", "ff02::1", "::ffff:8.8.8.8",
            "1.2.3.4", "not-an-ip",
        ):
            self.assertFalse(updater.is_public_ipv6(value), value)

    def test_same_ip(self):
        self.assertTrue(updater.same_ip("2001:db8::1", "2001:0db8:0000::0001"))
        self.assertFalse(updater.same_ip("2001:db8::1", "2001:db8::2"))
        self.assertFalse(updater.same_ip(None, V4))

    def test_unreachable(self):
        fatal = OSError(errno.ENETUNREACH, "network is unreachable")
        for error in (
            fatal,
            urllib.error.URLError(fatal),
            OSError(errno.EAFNOSUPPORT, "address family not supported"),
            OSError(errno.EADDRNOTAVAIL, "can't assign requested address"),
        ):
            self.assertTrue(updater.unreachable(error), error)
        for error in (OSError(errno.EHOSTUNREACH, "no route to host"), TimeoutError("timed out")):
            self.assertFalse(updater.unreachable(error), error)

    def test_record_types(self):
        self.assertEqual(updater.record_types(""), ["A", "AAAA"])
        self.assertEqual(updater.record_types("a"), ["A"])
        self.assertEqual(updater.record_types("aaaa"), ["AAAA"])
        self.assertEqual(updater.record_types("AAAA， A,a"), ["A", "AAAA"])
        for raw in ("CNAME", ","):
            with self.assertRaises(SystemExit):
                updater.record_types(raw)

    def test_names_and_zones(self):
        two = ["example.com", "example.net"]
        self.assertEqual(updater.domains("Example.com.，example.net,example.com"), two)
        self.assertEqual(updater.record_names("", two), {d: [d] for d in two})
        self.assertEqual(
            updater.record_names("@, vpn ,example.com", ["example.com"]),
            {"example.com": ["example.com", "vpn.example.com"]},
        )
        self.assertEqual(
            updater.record_names("@\nnas", two), {d: [d, f"nas.{d}"] for d in two}
        )
        self.assertEqual(
            updater.record_names("@,vpn.example.com", two),
            {"example.com": ["example.com", "vpn.example.com"], "example.net": ["example.net"]},
        )
        self.assertEqual(updater.zone_ids("", 2), ["", ""])
        self.assertEqual(updater.zone_ids("a,b", 2), ["a", "b"])
        for call in (
            lambda: updater.domains(" , "),
            lambda: updater.record_names("other.net", ["example.com"]),
            lambda: updater.record_names("vpn.example.com", two),
            lambda: updater.record_names(",", two),
            lambda: updater.zone_ids("only-one", 2),
        ):
            with self.assertRaises(SystemExit):
                call()

    def test_notifications(self):
        self.assertEqual(updater.apprise_urls("discord://a/b tgram://c/d"), ["discord://a/b", "tgram://c/d"])
        self.assertEqual(
            updater.apprise_urls("https://apprise.example.com/notify/cloudflare"),
            ["apprises://apprise.example.com/cloudflare"],
        )
        self.assertEqual(updater.apprise_urls(""), [])
        title, body = updater.notice_text(
            V4,
            V6,
            [
                {"name": "a.example.com", "type": "A", "before": "9.9.9.9", "after": V4},
                {"name": "a.example.com", "type": "AAAA", "before": None, "after": V6},
            ],
        )
        self.assertEqual(title, "IP changed")
        self.assertEqual(
            body.splitlines(),
            [
                f"Current public IPv4: {V4}",
                f"Current public IPv6: {V6}",
                f"a.example.com A: 9.9.9.9 → {V4}",
                f"a.example.com AAAA: (new record) → {V6}",
            ],
        )


@mock.patch("updater.log", lambda _message: None)
class RecordTest(unittest.TestCase):
    name = "nas.example.com"

    def ensure(self, records, ip, kind, **options):
        zone = FakeZone(**options)
        return zone.ensure_record(records, self.name, ip, kind), [method for method, _ in zone.calls]

    def test_replaces_cname(self):
        records = [rec("1", self.name, "CNAME", "target.example")]
        change, calls = self.ensure(records, V4, "A")
        self.assertEqual(change, {"name": self.name, "type": "A", "before": "target.example", "after": V4})
        self.assertEqual(calls, ["DELETE", "POST"])
        self.assertEqual(records, [])

    def test_keeps_the_record_that_already_matches(self):
        cases = {
            "不同寫法視為同一位址": [rec("7", self.name, "AAAA", "2606:4700:4700:0:0:0:0:1111")],
            "刪除其餘": [rec("6", self.name, "AAAA", "2001:db8::9"), rec("7", self.name, "AAAA", V6)],
            "位址優先於 TTL": [
                rec("6", self.name, "AAAA", "2001:db8::9"),
                rec("7", self.name, "AAAA", V6, ttl=1, proxied=True),
            ],
        }
        for label, records in cases.items():
            with self.subTest(label):
                change, _ = self.ensure(records, V6, "AAAA")
                self.assertIsNone(change)
                self.assertEqual([record["id"] for record in records], ["7"])

    def test_updates_address_without_touching_other_type(self):
        records = [rec("2", self.name, "A", V4), rec("3", self.name, "AAAA", "2001:db8::1")]
        change, calls = self.ensure(records, V6, "AAAA")
        self.assertEqual((change["before"], change["after"]), ("2001:db8::1", V6))
        self.assertEqual(calls, ["PATCH"])
        self.assertEqual(len(records), 2)

    def test_turns_proxy_on_without_reporting_a_move(self):
        change, calls = self.ensure([rec("1", self.name, "A", V4)], V4, "A", proxied=True)
        self.assertIsNone(change)
        self.assertEqual(calls, ["PATCH"])

    def test_proxied_record_with_automatic_ttl_is_left_alone(self):
        # Cloudflare 對橙雲紀錄一律回傳 ttl 1。
        records = [rec("1", self.name, "A", V4, ttl=1, proxied=True)]
        self.assertEqual(self.ensure(records, V4, "A", proxied=True), (None, []))

    def test_dry_run_never_writes(self):
        records = [rec("1", self.name, "CNAME", "x.example"), rec("2", self.name, "A", "9.9.9.9")]
        self.assertEqual(self.ensure(records, V4, "A", dry_run=True)[1], [])


@mock.patch("updater.log", lambda _message: None)
class SyncTest(unittest.TestCase):
    def setUp(self):
        self.addresses = {"A": V4, "AAAA": None}
        self.notices = []

        def lookup(_family, kind, _func):
            return self.addresses[kind]

        for target, value in (
            ("updater.lookup_family", lookup),
            ("updater.send_notice", lambda _urls, _title, body: self.notices.append(body)),
        ):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_once(self, zones, state, status=None, dry_run=False):
        updater.sync_once(zones, ["x://y"], dry_run, ["A", "AAAA"], state, 3600, status)

    def test_skips_cloudflare_when_only_ipv6_is_missing(self):
        zone, state = FakeZone(names=["example.com"]), new_state()
        self.run_once([zone], state)
        zone.calls.clear()
        self.run_once([zone], state)
        self.assertEqual(zone.calls, [])
        self.addresses["AAAA"] = V6
        self.run_once([zone], state)
        self.assertIn(("LIST", None), zone.calls)

    def test_failed_zone_does_not_block_or_silence_the_others(self):
        good = FakeZone("example.com", ["a.example.com"])
        bad = FakeZone("example.net", ["b.example.net", "c.example.net"], broken=["c.example.net"])
        last = FakeZone("example.org", ["d.example.org"])
        status = mock.Mock()
        state = new_state()
        with self.assertRaisesRegex(RuntimeError, "example.net"):
            self.run_once([good, bad, last], state, status)
        self.assertEqual(len(self.notices), 1)
        for name in ("a.example.com", "b.example.net", "d.example.org"):
            self.assertIn(name, self.notices[0])
        self.assertNotIn("c.example.net", self.notices[0])
        self.assertEqual(len(status.record.call_args.args[1]), 3)
        self.assertEqual(state, new_state())

    def test_rechecks_after_partial_failure_even_if_address_returns(self):
        zone, state = FakeZone(names=["example.com"]), new_state()
        self.run_once([zone], state)
        self.addresses["A"] = "203.0.113.6"
        zone.broken = ["example.com"]
        with self.assertRaises(RuntimeError):
            self.run_once([zone], state)
        self.addresses["A"], zone.broken = V4, []
        zone.calls.clear()
        self.run_once([zone], state)
        self.assertIn(("LIST", None), zone.calls)

    def test_unwritable_status_file_does_not_block_the_notice(self):
        status = mock.Mock()
        status.record.side_effect = PermissionError("denied")
        self.run_once([FakeZone(names=["example.com"])], new_state(), status)
        self.assertEqual(len(self.notices), 1)

    def test_no_address_at_all_is_an_error(self):
        self.addresses["A"] = None
        zone = FakeZone(names=["example.com"])
        with self.assertRaisesRegex(RuntimeError, "IPv4 或 IPv6"):
            self.run_once([zone], new_state())
        self.assertEqual(zone.calls, [])

    def test_dry_run_sends_nothing_and_never_skips(self):
        zone, state = FakeZone(names=["example.com"], dry_run=True), new_state()
        self.run_once([zone], state, dry_run=True)
        self.run_once([zone], state, dry_run=True)
        self.assertEqual(zone.calls, [("LIST", None)] * 2)
        self.assertEqual(self.notices, [])


class StatusTest(unittest.TestCase):
    change = {"name": "example.com", "type": "A", "before": None, "after": V4}

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = os.path.join(folder.name, "data", "status.json")
        env = mock.patch.dict(os.environ, {"WEB_DATA": self.file, "APP_VERSION": "9.9.9-test"})
        env.start()
        self.addCleanup(env.stop)

    def snapshot(self, dry_run=False):
        zones = [{"domain": "example.com", "names": ["example.com"]}]
        return Snapshot(zones, ["A", "AAAA"], False, dry_run, 30)

    def test_history_survives_restart_and_is_capped(self):
        first = self.snapshot()
        self.assertFalse(first.data["watching"])
        first.record({"A": V4, "AAAA": None}, [self.change] * 150)
        self.assertEqual(first.data["addresses"], {"A": V4})
        again = self.snapshot()
        self.assertEqual(len(again.data["history"]), 100)
        self.assertFalse(again.data["watching"])

    def test_file_is_only_written_when_something_changed(self):
        self.snapshot().record({"A": V4}, [])
        self.snapshot(dry_run=True).record({"A": V4}, [self.change])
        self.assertFalse(os.path.exists(self.file))

    def test_damaged_file_is_ignored(self):
        os.makedirs(os.path.dirname(self.file))
        for content in ("{", "[]", '{"history": 3}', "{}"):
            with open(self.file, "w", encoding="utf-8") as handle:
                handle.write(content)
            self.assertEqual(self.snapshot().data["history"], [])

    def test_failure_is_shown_until_the_next_success(self):
        status = self.snapshot()
        status.record({"A": V4}, [])
        checked = status.data["updated_at"]
        status.fail()
        self.assertTrue(status.data["failed"])
        self.assertEqual(status.data["updated_at"], checked)
        status.record({"A": V4}, [])
        self.assertFalse(status.data["failed"])

    def test_server(self):
        status = self.snapshot()
        server = start(0, lambda: status.data)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(f"{base}/api/status?x=1", timeout=5) as response:
            self.assertEqual(json.load(response), {**status.data, "version": "9.9.9-test"})
        with urllib.request.urlopen(base, timeout=5) as response:
            self.assertIn(b"<!DOCTYPE html>", response.read())
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(f"{base}/../updater.py", timeout=5)
        self.assertEqual(caught.exception.code, 404)
        caught.exception.close()


if __name__ == "__main__":
    unittest.main()
