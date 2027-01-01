import json
import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from x402_gateway import Gateway, Request  # noqa: E402
from x402_gateway.core import _from_base64, encode_header  # noqa: E402
from x402_gateway.reporting import Reporter, actor_class  # noqa: E402

BOT = "Mozilla/5.0 (compatible; GPTBot/1.2; +https://openai.com/gptbot)"
TO = "0x1111111111111111111111111111111111111111"
NOW = 1_800_000_000


class CoinPay:
    def __init__(self):
        self.seen, self.settled, self.lose, self.down = set(), [], 0, 0

    def __call__(self, url, headers, body):
        b = json.loads(body)
        nonce = b["payment"]["payload"]["authorization"]["nonce"]
        if url.endswith("/verify"):
            if self.down:
                self.down -= 1
                raise OSError("no route")
            if nonce in self.seen:
                return 400, json.dumps({"valid": False, "error": "Payment proof already used (replay)"})
            self.seen.add(nonce)
            return 200, json.dumps({"valid": True, "payment": {"from": "0xabc"}})
        if nonce in self.settled:
            return 409, json.dumps({"error": "Payment already settled"})
        self.settled.append(nonce)
        if self.lose:
            self.lose -= 1
            raise TimeoutError("reply lost")
        return 200, json.dumps({"settled": True, "txHash": "0xtx"})


def proof(nonce="0x01", value="1000000"):
    # The spec's shape: what was chosen is nested in `accepted`.
    return encode_header({"x402Version": 2, "accepted": {"scheme": "exact", "network": "eip155:8453"}, "payload": {"signature": "0x", "authorization": {"from": "0xabc", "to": TO, "value": value, "validAfter": "0", "validBefore": str(NOW + 300), "nonce": nonce}}})


class Sales(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.inbox, self.status = [], 200
        self.cp = CoinPay()
        self.report = self.reporter()
        self.gw = Gateway("https://shop.test", coinpay_api_key="k", pay_to=TO, post=self.cp, now=lambda: NOW, on_sale=self.report.on_sale, on_event=self.report.on_event)

    def reporter(self):
        def post(url, headers, body):
            if self.status == "down":
                raise OSError("down")
            if self.status == 200:
                self.inbox.append((headers, json.loads(body)))
            return self.status, "{}"

        return Reporter("g1", "s" * 32, os.path.join(self.dir.name, "box.jsonl"), flush_seconds=0, post=post)

    def get(self, path="/p", **headers):
        return self.gw.handle(Request(url=f"https://shop.test{path}", headers={"user-agent": BOT, **{k.replace("_", "-"): v for k, v in headers.items()}}))

    def events(self, kind):
        return [e for _, b in self.inbox for e in b["events"] if e["type"] == kind]

    def test_a_v2_client_reads_the_offer_pays_and_reads_on(self):
        r = self.get()
        offer = json.loads(_from_base64(r.headers["payment-required"]))
        self.assertEqual((r.status, offer["accepts"][0]["network"], offer["accepts"][0]["amount"]), (402, "eip155:8453", "1000000"))
        paid = self.get(payment_signature=proof())
        self.assertEqual(paid.status, 200)
        self.assertTrue(json.loads(_from_base64(paid.headers["payment-response"]))["success"])
        for _ in range(100):
            self.assertIsNone(self.get(x_crawl_pass=paid.headers["x-crawl-pass"]))
        self.report.flush()
        self.assertEqual(len(self.events("sale")), 1)
        self.assertEqual((self.events("sale")[0]["usdCents"], self.events("sale")[0]["actor"]), (100, "training"))
        self.assertEqual([e["n"] for e in self.events("count") if e["metric"] == "pass_use"], [100])
        text = json.dumps([b for _, b in self.inbox])
        for private in (paid.headers["x-crawl-pass"], "0xabc", "GPTBot", TO):
            self.assertNotIn(private, text)

    def test_a_lost_answer_is_not_quoted_again_and_is_reported_once_recovered(self):
        self.cp.lose = 1
        r = self.get(payment_signature=proof())
        self.assertEqual((r.status, json.loads(r.body)["status"]), (503, "settlement_pending"))
        self.assertNotIn("payment-required", r.headers)
        self.assertEqual(self.get(payment_signature=proof()).status, 200)
        self.assertEqual(len(self.cp.settled), 1)
        self.report.flush()
        self.assertEqual(len(self.events("sale")), 1)

    def test_an_outage_before_the_money_moved(self):
        self.cp.down = 1
        self.assertEqual(json.loads(self.get(payment_signature=proof()).body)["status"], "payment_not_checked")
        self.assertEqual(self.get(payment_signature=proof()).status, 200)

    def test_crawlproof_being_down_changes_nothing_and_survives_a_restart(self):
        self.status = "down"
        self.assertEqual(self.get(payment_signature=proof()).status, 200)
        self.assertEqual(self.report.flush(), 0)
        again = self.reporter()
        self.status = 500
        again.flush()
        self.status = 200
        self.assertGreater(again.flush(), 0)
        self.assertEqual(len(self.events("sale")), 1)
        self.assertEqual(again.flush(), 0)

    def test_sales_written_while_sending_are_kept(self):
        threads = [threading.Thread(target=lambda i=i: (self.report.on_sale({"ref": f"r{i}", "total_cents": 100}), self.report.flush())) for i in range(40)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.report.flush()
        self.assertEqual(sorted(e["ref"] for e in self.events("sale")), sorted(f"r{i}" for i in range(40)))

    def test_actor_labels(self):
        self.assertEqual([actor_class(x) for x in (BOT, "PerplexityBot/1.0", "Googlebot/2.1", "python-requests/2", "Mozilla/5.0 Firefox/150", None)], ["training", "retrieval", "search", "agent", "person", "ambiguous"])


if __name__ == "__main__":
    unittest.main()
