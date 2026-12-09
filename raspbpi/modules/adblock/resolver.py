"""Query pipeline: local records -> blocking -> cache -> upstream."""

from __future__ import annotations

import ipaddress
import logging
import secrets
import struct
import time
from collections import Counter, OrderedDict, deque
from itertools import chain
from typing import Any

from dnslib import AAAA, EDNS0, PTR, QTYPE, RCODE, RR, A, DNSRecord

from .filters import ALLOWED, Filter, Verdict
from .upstream import UpstreamError, UpstreamPool

log = logging.getLogger("raspbpi.adblock")

EDNS_PAYLOAD = 1232


def qtype_name(qtype: int) -> str:
    return QTYPE.get(qtype, f"TYPE{qtype}")


# ------------------------------------------------------------------ cache
class DNSCache:
    """LRU cache of upstream responses honouring (clamped) TTLs."""

    def __init__(self, max_size: int = 10000, min_ttl: int = 0, max_ttl: int = 86400, negative_ttl: int = 60):
        self.max_size = max_size
        self.min_ttl = min_ttl
        self.max_ttl = max_ttl
        self.negative_ttl = negative_ttl
        self._data: OrderedDict[tuple[Any, ...], tuple[bytes, float, float]] = OrderedDict()
        self.hits = 0
        self.misses = 0

    def __len__(self) -> int:
        return len(self._data)

    def clear(self) -> None:
        self._data.clear()

    def ttl_for(self, record: DNSRecord) -> int | None:
        rcode = record.header.rcode
        if record.header.tc or rcode not in (RCODE.NOERROR, RCODE.NXDOMAIN):
            return None
        if rcode == RCODE.NOERROR and record.rr:
            ttl = min(rr.ttl for rr in record.rr)
        else:
            ttl = self.negative_ttl
            for rr in record.auth:
                if rr.rtype == QTYPE.SOA:
                    ttl = min(rr.ttl, rr.rdata.times[-1], self.negative_ttl * 10)
                    break
        return max(self.min_ttl, min(self.max_ttl, ttl))

    def put(self, key: tuple[Any, ...], raw: bytes) -> None:
        if self.max_size <= 0:
            return
        try:
            ttl = self.ttl_for(DNSRecord.parse(raw))
        except Exception:  # noqa: BLE001 - unparsable: just don't cache
            return
        if not ttl:
            return
        now = time.monotonic()
        self._data[key] = (raw, now, now + ttl)
        self._data.move_to_end(key)
        while len(self._data) > self.max_size:
            self._data.popitem(last=False)

    def get(self, key: tuple[Any, ...], request: DNSRecord) -> bytes | None:
        entry = self._data.get(key)
        if entry is None:
            self.misses += 1
            return None
        raw, stored, expires = entry
        now = time.monotonic()
        if now >= expires:
            del self._data[key]
            self.misses += 1
            return None
        try:
            record = DNSRecord.parse(raw)
            elapsed = int(now - stored)
            record.header.id = request.header.id
            record.header.rd = request.header.rd
            record.questions = request.questions  # echo the client's exact spelling
            for rr in chain(record.rr, record.auth, record.ar):
                if rr.rtype != QTYPE.OPT:
                    rr.ttl = max(0, rr.ttl - elapsed)
            packed = record.pack()
        except Exception:  # noqa: BLE001
            del self._data[key]
            self.misses += 1
            return None
        self._data.move_to_end(key)
        self.hits += 1
        return packed


# ------------------------------------------------------------------ stats
class Stats:
    def __init__(self, log_size: int = 1000, track_domains: bool = True):
        self.track_domains = track_domains
        self.started = time.time()
        self.counts: Counter[str] = Counter()
        self.top_queried: Counter[str] = Counter()
        self.top_blocked: Counter[str] = Counter()
        self.clients: Counter[str] = Counter()
        self.qtypes: Counter[str] = Counter()
        self.hourly: OrderedDict[int, list[int]] = OrderedDict()
        self.log: deque[dict[str, Any]] = deque(maxlen=max(0, log_size))
        self._since_trim = 0

    def record(
        self,
        client: str,
        qname: str,
        qtype: str,
        status: str,
        elapsed_ms: float,
        rule: str | None = None,
        upstream: str | None = None,
    ) -> None:
        now = time.time()
        blocked = status == "blocked"
        self.counts["total"] += 1
        self.counts[status] += 1
        self.qtypes[qtype] += 1
        self.clients[client] += 1
        hour = int(now // 3600)
        bucket = self.hourly.get(hour)
        if bucket is None:
            bucket = self.hourly[hour] = [0, 0]
            while len(self.hourly) > 24:
                self.hourly.popitem(last=False)
        bucket[0] += 1
        bucket[1] += blocked
        if self.track_domains:
            (self.top_blocked if blocked else self.top_queried)[qname] += 1
            self._since_trim += 1
            if self._since_trim >= 5000:
                self._since_trim = 0
                for counter in (self.top_queried, self.top_blocked):
                    if len(counter) > 20000:
                        kept = counter.most_common(10000)
                        counter.clear()
                        counter.update(dict(kept))
            if self.log.maxlen:
                self.log.append(
                    {
                        "time": round(now, 3),
                        "client": client,
                        "name": qname,
                        "type": qtype,
                        "status": status,
                        "ms": round(elapsed_ms, 1),
                        "rule": rule,
                        "upstream": upstream,
                    }
                )

    def snapshot(self, top: int = 10) -> dict[str, Any]:
        total = self.counts["total"]
        blocked = self.counts["blocked"]
        now_hour = int(time.time() // 3600)
        hourly = []
        for h in range(now_hour - 23, now_hour + 1):
            t, b = self.hourly.get(h, (0, 0))
            hourly.append({"hour": h * 3600, "total": t, "blocked": b})
        return {
            "since": self.started,
            "total": total,
            "blocked": blocked,
            "blocked_percent": round(100 * blocked / total, 1) if total else 0.0,
            "by_status": dict(self.counts),
            "query_types": dict(self.qtypes.most_common(top)),
            "top_blocked": self.top_blocked.most_common(top),
            "top_queried": self.top_queried.most_common(top),
            "top_clients": self.clients.most_common(top),
            "hourly": hourly,
        }

    def recent(self, limit: int = 100, status: str | None = None, search: str | None = None) -> list[dict[str, Any]]:
        out = []
        for entry in reversed(self.log):
            if status and entry["status"] != status:
                continue
            if search and search not in entry["name"] and search != entry["client"]:
                continue
            out.append(entry)
            if len(out) >= limit:
                break
        return out


# --------------------------------------------------------------- resolver
def _formerr(data: bytes) -> bytes | None:
    if len(data) < 12:
        return None
    flags1 = 0x80 | (data[2] & 0x79)  # QR + original opcode/RD
    flags2 = 0x80 | RCODE.FORMERR  # RA
    return data[:2] + bytes([flags1, flags2]) + b"\x00" * 8


class Resolver:
    def __init__(
        self,
        *,
        pool: UpstreamPool,
        cache: DNSCache,
        stats: Stats,
        blocking_mode: str = "null",
        block_ttl: int = 60,
        block_ipv4: str = "0.0.0.0",
        block_ipv6: str = "::",
        local_records: dict[str, Any] | None = None,
        local_ttl: int = 300,
        conditional: dict[str, UpstreamPool] | None = None,
    ):
        if blocking_mode not in ("null", "nxdomain", "refused"):
            raise ValueError("blocking_mode must be one of: null, nxdomain, refused")
        self.pool = pool
        self.cache = cache
        self.stats = stats
        self.blocking_mode = blocking_mode
        self.block_ttl = block_ttl
        self.block_ipv4 = str(ipaddress.IPv4Address(block_ipv4))
        self.block_ipv6 = str(ipaddress.IPv6Address(block_ipv6))
        self.local_ttl = local_ttl
        self.conditional = {k.lower().strip("."): v for k, v in (conditional or {}).items()}
        self.filter = Filter()
        self.paused_until = 0.0
        self.local_v4: dict[str, list[str]] = {}
        self.local_v6: dict[str, list[str]] = {}
        self.local_ptr: dict[str, str] = {}
        self._load_local(local_records or {})

    def _load_local(self, records: dict[str, Any]) -> None:
        for name, value in records.items():
            key = str(name).lower().strip(".")
            values = value if isinstance(value, list) else [value]
            for v in values:
                ip = ipaddress.ip_address(str(v).strip())
                bucket = self.local_v4 if ip.version == 4 else self.local_v6
                bucket.setdefault(key, []).append(str(ip))
                self.local_ptr.setdefault(ip.reverse_pointer, key)

    @property
    def paused(self) -> bool:
        return time.time() < self.paused_until

    def check(self, name: str) -> Verdict:
        if self.paused:
            return ALLOWED
        return self.filter.check(name)

    async def handle(self, data: bytes, client: str, proto: str) -> bytes | None:
        started = time.monotonic()
        try:
            request = DNSRecord.parse(data)
        except Exception:  # noqa: BLE001
            return _formerr(data)
        if request.header.qr:
            return None  # a response, not a query: ignore
        if request.header.opcode != 0 or len(request.questions) != 1:
            reply = request.reply()
            reply.header.rcode = RCODE.NOTIMP if request.header.opcode != 0 else RCODE.FORMERR
            return reply.pack()

        question = request.questions[0]
        qname = str(question.qname).rstrip(".").lower()
        qtype = question.qtype
        edns, do_bit, max_udp = False, False, 512
        for rr in request.ar:
            if rr.rtype == QTYPE.OPT:
                edns = True
                do_bit = bool(rr.ttl & 0x8000)
                max_udp = max(512, min(int(rr.rclass), 4096))

        status, rule, upstream_name = "forwarded", None, None
        try:
            local = self._local_answer(request, qname, qtype, edns)
            if local is not None:
                response, status = local, "local"
            else:
                verdict = self.check(qname) if qname else ALLOWED
                if verdict.blocked:
                    response = self._blocked_answer(request, qtype, edns)
                    status, rule = "blocked", verdict.rule
                else:
                    key = (qname, qtype, question.qclass, edns, do_bit)
                    cached = self.cache.get(key, request)
                    if cached is not None:
                        response, status = cached, "cached"
                    else:
                        response, upstream_name = await self._forward(data, qname)
                        self.cache.put(key, response)
        except UpstreamError as exc:
            log.debug("SERVFAIL for %s: %s", qname, exc)
            reply = request.reply()
            reply.header.rcode = RCODE.SERVFAIL
            response, status = reply.pack(), "failed"
        except Exception:  # noqa: BLE001
            log.exception("Error resolving %s", qname)
            reply = request.reply()
            reply.header.rcode = RCODE.SERVFAIL
            response, status = reply.pack(), "failed"

        if proto == "udp" and len(response) > max_udp:
            truncated = request.reply()
            truncated.header.tc = 1
            response = truncated.pack()

        self.stats.record(
            client,
            qname or ".",
            qtype_name(qtype),
            status,
            (time.monotonic() - started) * 1000,
            rule,
            upstream_name,
        )
        return response

    async def _forward(self, data: bytes, qname: str) -> tuple[bytes, str]:
        pool = self.pool
        if self.conditional:
            for suffix, cpool in self.conditional.items():
                if qname == suffix or qname.endswith("." + suffix):
                    pool = cpool
                    break
        # fresh random ID towards upstream; restore the client's afterwards
        outgoing = struct.pack("!H", secrets.randbits(16)) + data[2:]
        response, upstream = await pool.query(outgoing)
        return data[:2] + response[2:], upstream.spec

    def _reply(self, request: DNSRecord, edns: bool, aa: int) -> DNSRecord:
        reply = request.reply(ra=1, aa=aa)
        reply.ar = []
        if edns:
            reply.add_ar(EDNS0(udp_len=EDNS_PAYLOAD))
        return reply

    def _blocked_answer(self, request: DNSRecord, qtype: int, edns: bool) -> bytes:
        reply = self._reply(request, edns, aa=0)
        qname = request.questions[0].qname
        if self.blocking_mode == "nxdomain":
            reply.header.rcode = RCODE.NXDOMAIN
        elif self.blocking_mode == "refused":
            reply.header.rcode = RCODE.REFUSED
        elif qtype == QTYPE.A:
            reply.add_answer(RR(qname, QTYPE.A, rdata=A(self.block_ipv4), ttl=self.block_ttl))
        elif qtype == QTYPE.AAAA:
            reply.add_answer(RR(qname, QTYPE.AAAA, rdata=AAAA(self.block_ipv6), ttl=self.block_ttl))
        # any other type: NOERROR with no data
        return reply.pack()

    def _local_answer(self, request: DNSRecord, qname: str, qtype: int, edns: bool) -> bytes | None:
        qn = request.questions[0].qname
        if qtype == QTYPE.PTR and qname in self.local_ptr:
            reply = self._reply(request, edns, aa=1)
            reply.add_answer(RR(qn, QTYPE.PTR, rdata=PTR(self.local_ptr[qname] + "."), ttl=self.local_ttl))
            return reply.pack()
        if qname not in self.local_v4 and qname not in self.local_v6:
            return None
        reply = self._reply(request, edns, aa=1)
        if qtype in (QTYPE.A, QTYPE.ANY):
            for ip in self.local_v4.get(qname, ()):
                reply.add_answer(RR(qn, QTYPE.A, rdata=A(ip), ttl=self.local_ttl))
        if qtype in (QTYPE.AAAA, QTYPE.ANY):
            for ip in self.local_v6.get(qname, ()):
                reply.add_answer(RR(qn, QTYPE.AAAA, rdata=AAAA(ip), ttl=self.local_ttl))
        return reply.pack()
