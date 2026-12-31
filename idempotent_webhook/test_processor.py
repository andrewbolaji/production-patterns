import json
import pathlib
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

from idempotent_webhook.processor import RejectedWebhook, create_tables, handle, sign

SECRET = "test-secret"
NOW = 1_798_675_200
BODY = json.dumps({"id": "evt_1", "amount_cents": 27500}).encode()


def header(body=BODY, secret=SECRET, timestamp=NOW):
    return f"t={timestamp},v1={sign(secret, timestamp, body)}"


def add_to_ledger(conn, event):
    conn.execute("INSERT INTO ledger VALUES (?)", (event["amount_cents"],))


class WebhookTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = str(pathlib.Path(folder.name) / "test.db")
        with closing(sqlite3.connect(self.db)) as conn:
            create_tables(conn)
            conn.execute("CREATE TABLE ledger (amount_cents INTEGER NOT NULL)")

    def ledger(self):
        with closing(sqlite3.connect(self.db)) as conn:
            return [row[0] for row in conn.execute("SELECT amount_cents FROM ledger")]

    def deliver(self, header, body=BODY, apply=add_to_ledger):
        return handle(self.db, SECRET, header, body, apply, now=float(NOW))

    def ten_at_once(self):
        # Each call opens its own connection, so only the database can stop a repeat.
        together = threading.Barrier(10)

        def slow_charge(conn, event):
            time.sleep(0.05)  # keeps the race open, so code that looks first is caught every time
            add_to_ledger(conn, event)

        def worker(_):
            together.wait()
            return self.deliver(header(), apply=slow_charge)

        with ThreadPoolExecutor(10) as pool:
            return list(pool.map(worker, range(10)))

    def test_ten_deliveries_at_once_charge_once(self):
        self.assertEqual(self.ten_at_once().count(True), 1)
        self.assertEqual(self.ledger(), [27500])

    def test_a_crash_after_the_charge_leaves_nothing_and_the_retry_works(self):
        def crash(conn, event):
            add_to_ledger(conn, event)
            raise ConnectionError("worker died")

        with self.assertRaises(ConnectionError):
            self.deliver(header(), apply=crash)
        self.assertEqual(self.ledger(), [])

        self.assertTrue(self.deliver(header()))
        self.assertEqual(self.ledger(), [27500])

    def test_either_secret_works_during_a_rotation(self):
        both = f"t={NOW},v1={sign('old-secret', NOW, BODY)},v1={sign(SECRET, NOW, BODY)}"
        self.assertTrue(self.deliver(both))

    def test_rejected_deliveries_write_nothing(self):
        no_id = b'{"amount_cents": 1}'
        cases = {
            "changed body": (header(), BODY.replace(b"27500", b"1")),
            "wrong secret": (header(secret="other"), BODY),
            "replayed after the window": (header(timestamp=NOW - 301), BODY),
            "dated in the future": (header(timestamp=NOW + 301), BODY),
            "no header": ("", BODY),
            "signature is not hex": (f"t={NOW},v1=\u00e9", BODY),
            "event without an id": (header(no_id), no_id),
            "body is a list": (header(b"[]"), b"[]"),
            "id is a number": (header(b'{"id": 1}'), b'{"id": 1}'),
            "time changed after signing": (header(timestamp=NOW - 301).replace(str(NOW - 301), str(NOW)), BODY),
            "absurd timestamp": ("t=" + "9" * 310 + ",v1=aa", BODY),
            "undecodable header byte": (f"t={NOW},v1=\udce9", BODY),
        }
        for name, (head, body) in cases.items():
            with self.subTest(name), self.assertRaises(RejectedWebhook):
                self.deliver(head, body)
        self.assertEqual(self.ledger(), [])
        self.assertTrue(self.deliver(header()))  # none of them used up the event id


if __name__ == "__main__":
    unittest.main()
