"""Report an x402 gateway's sales and counts to CrawlProof Stats (Conversions).

    from x402_gateway import Gateway
    from x402_gateway.reporting import Reporter

    report = Reporter("shop-python", secret=..., outbox="/var/lib/shop/x402-outbox.jsonl")
    gateway = Gateway(..., on_sale=report.on_sale, on_event=report.on_event)

Standard library only. A sale is written to the outbox file before the buyer gets its
pass, and sent from a background thread, so CrawlProof being down costs nothing but time.
Never sent: proofs, pass tokens, keys, wallets, addresses, e-mail or the user agent.
One process per outbox file.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from .core import Poster, _urllib_post

_TRAINING = re.compile(r"gptbot|claudebot|ccbot|meta-externalagent|bytespider|applebot-extended|google-extended|amazonbot|cohere|diffbot|ahrefs|semrush|mj12bot|dataforseo", re.I)
_RETRIEVAL = re.compile(r"oai-searchbot|chatgpt-user|perplexity|claude-user|claude-searchbot|duckassist|mistralai-user|meta-externalfetcher", re.I)
_SEARCH = re.compile(r"googlebot|bingbot|applebot|duckduckbot|yandexbot|baiduspider", re.I)
_AGENT = re.compile(r"^(curl|wget|python|node|bun|deno|go-http|axios|undici|okhttp|x402|coinpay)|mcp|agent\b|[a-z0-9-]+/[\d.]+ \(\+https?:", re.I)
_COUNTED = ("free_use", "pass_use", "proof", "verified", "failed", "unavailable", "pending")


def actor_class(user_agent: Optional[str]) -> str:
    """A label for the report. It decides nothing about access or price."""
    ua = user_agent or ""
    for name, rx in (("training", _TRAINING), ("retrieval", _RETRIEVAL), ("search", _SEARCH), ("agent", _AGENT)):
        if rx.search(ua):
            return name
    return "person" if "Mozilla/5.0" in ua else "ambiguous"


class Reporter:
    def __init__(self, gateway_id: str, secret: str, outbox: str, *, base_url: str = "https://crawlproof.com", sku: str = "crawl_pass",
                 flush_seconds: float = 30.0, post: Poster = _urllib_post, version: str = "python-0.2.0") -> None:
        self.gateway_id, self.secret, self.path, self.sku = gateway_id, secret, outbox, sku
        self.url = base_url.rstrip("/") + "/api/conversions/machine"
        self.version, self._post = version, post
        self._lock = threading.Lock()
        self._sending = threading.Lock()
        self._counts: Dict[Tuple[str, ...], Dict[str, Any]] = {}
        if flush_seconds > 0:
            threading.Thread(target=self._loop, args=(flush_seconds,), daemon=True).start()

    # -- hooks (given to Gateway) ------------------------------------------

    def on_sale(self, sale: Dict[str, Any]) -> None:
        if not sale.get("ref"):
            return
        self._add({
            "type": "sale", "at": _now(), "ref": str(sale["ref"])[:200], "source": sale.get("source") or "x402", "sku": self.sku,
            "actor": actor_class(sale.get("user_agent")), "network": sale.get("network"), "asset": sale.get("asset"), "atomicAmount": sale.get("atomic_amount"),
            "decimals": sale.get("decimals"), "units": sale.get("days", 1), "unit": "day", "quoteId": sale.get("quote_id"),
            "usdCents": int(sale["total_cents"]) if sale.get("currency", "USD") == "USD" else None,
        })

    def on_event(self, event: Dict[str, Any]) -> None:
        kind, actor = event.get("type"), actor_class(event.get("user_agent"))
        if kind == "recovered":
            self.on_sale(event["sale"])
        elif kind == "challenge":
            # CrawlProof counts the opportunity once per quote, so a retry is not a second one.
            self._add({"type": "challenge", "at": _now(), "quoteId": event.get("quote_id"), "actor": actor, "sku": self.sku})
        elif kind in _COUNTED:
            self._count(str(kind), actor, event.get("network") or "")
            if kind in ("free_use", "pass_use"):
                self._count("eligible", actor)

    # -- delivery ----------------------------------------------------------

    def flush(self) -> int:
        """Send what is waiting. How many events were accepted; never raises."""
        sent = 0
        with self._sending:
            with self._lock:
                counts, self._counts = list(self._counts.values()), {}
            for c in counts:
                self._add(c)
            try:
                while True:
                    lines = self._read()[:200]
                    if not lines:
                        return sent
                    # Named after its first line, so a retry or a restart sends the same batch id.
                    body = json.dumps({"schema": 1, "batchId": f"{lines[0]['k']}:{len(lines)}", "events": [x["e"] for x in lines]})
                    stamp = str(int(time.time()))
                    mac = hmac.new(self.secret.encode(), f"{stamp}.{self.gateway_id}.{body}".encode(), hashlib.sha256).hexdigest()
                    status, _ = self._post(self.url, {"content-type": "application/json", "x-conversions-merchant": self.gateway_id, "x-conversions-signature": f"t={stamp},v1={mac}"}, body)
                    if status != 200 and status != 400:
                        return sent
                    self._drop({x["k"] for x in lines})  # 400: it can never be taken, and must not block later sales
                    sent += len(lines) if status == 200 else 0
            except Exception:  # noqa: BLE001 - kept in the outbox for the next round
                return sent

    def _loop(self, every: float) -> None:
        while True:
            time.sleep(every)
            self.flush()

    def _count(self, metric: str, actor: str, network: str = "") -> None:
        at = _now()
        with self._lock:
            row = self._counts.setdefault((metric, actor, network, at[:10]), {"type": "count", "at": at, "metric": metric, "actor": actor, "sku": "", "network": network, "n": 0})
            row["n"] += 1

    def _add(self, event: Dict[str, Any]) -> None:
        event = {k: v for k, v in {**event, "gatewayVersion": self.version}.items() if v is not None}
        line = json.dumps({"k": uuid.uuid4().hex, "e": event}) + "\n"
        with self._lock:
            fd = os.open(self.path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
            try:
                os.write(fd, line.encode())
                os.fsync(fd)
            finally:
                os.close(fd)

    def _lines(self) -> List[Dict[str, Any]]:
        """Every whole line. Call with the lock held."""
        out = []
        try:
            with open(self.path, encoding="utf-8") as f:
                text = f.read()
        except FileNotFoundError:
            return []
        for line in text.split("\n"):
            try:
                out.append(json.loads(line))
            except ValueError:
                pass  # empty, or cut short by a crash
        return out

    def _read(self) -> List[Dict[str, Any]]:
        with self._lock:
            return self._lines()

    def _drop(self, keys: set) -> None:
        with self._lock:
            rest = [x for x in self._lines() if x["k"] not in keys]
            tmp = f"{self.path}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.writelines(json.dumps(x) + "\n" for x in rest)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
