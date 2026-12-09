"""Blocklist parsing and domain matching.

Understood list formats (mixed freely, one rule per line):

* hosts files:      ``0.0.0.0 ads.example.com`` / ``127.0.0.1 a.com b.com``
* plain domains:    ``ads.example.com`` / ``*.ads.example.com``
* Adblock DNS:      ``||ads.example.com^`` and exceptions ``@@||good.example.com^``

Every entry matches the domain itself *and all of its subdomains*.
Browser-only rules (cosmetic ``##``, URL paths, most ``$modifiers``) are skipped.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Iterable
from dataclasses import dataclass

_LABEL = r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?"
_DOMAIN_RE = re.compile(rf"^{_LABEL}(?:\.{_LABEL})*$")
_INLINE_COMMENT = re.compile(r"\s+#.*$")
_IGNORED = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "local",
        "broadcasthost",
        "ip6-localhost",
        "ip6-loopback",
        "ip6-localnet",
        "ip6-mcastprefix",
        "ip6-allnodes",
        "ip6-allrouters",
        "ip6-allhosts",
        "0.0.0.0",
    }
)
_COMMON_SINKS = frozenset({"0.0.0.0", "127.0.0.1", "::", "::1", "::0", "0"})
_SAFE_MODIFIERS = frozenset({"important", "all"})
_COSMETIC = ("##", "#@#", "#?#", "#$#", "#%#")


def normalize_domain(value: str) -> str | None:
    """Lower-case, strip wildcards/dots and validate. Returns None if invalid."""
    d = value.strip().lower().rstrip(".")
    if d.startswith("*."):
        d = d[2:]
    elif d.startswith("."):
        d = d[1:]
    if not d:
        return None
    if not d.isascii():
        try:
            d = d.encode("idna").decode("ascii")
        except UnicodeError:
            return None
    if len(d) > 253 or d in _IGNORED or not _DOMAIN_RE.match(d):
        return None
    return d


def _is_ip(token: str) -> bool:
    if token in _COMMON_SINKS:
        return True
    if not token or not (token[0].isdigit() or ":" in token):
        return False
    try:
        ipaddress.ip_address(token)
    except ValueError:
        return False
    return True


def _parse_adblock(rule: str) -> str | None:
    rule, _, modifiers = rule.partition("$")
    if modifiers and not {m.strip() for m in modifiers.split(",")} <= _SAFE_MODIFIERS:
        return None
    if rule.endswith("^|"):
        rule = rule[:-2]
    elif rule.endswith("^"):
        rule = rule[:-1]
    return normalize_domain(rule)


def parse_list(text: str) -> tuple[set[str], set[str]]:
    """Parse a blocklist. Returns ``(blocked, exceptions)`` domain sets."""
    blocked: set[str] = set()
    allowed: set[str] = set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line[0] in "#![":
            continue
        if "#" in line:
            if any(marker in line for marker in _COSMETIC):
                continue
            line = _INLINE_COMMENT.sub("", line)
            if not line:
                continue
        target = blocked
        if line.startswith("@@"):
            target = allowed
            line = line[2:]
        if line.startswith("||"):
            domain = _parse_adblock(line[2:])
            if domain:
                target.add(domain)
            continue
        if line[0] in "|/":  # URL anchors and /regex/ rules: not DNS-level
            continue
        parts = line.split()
        if len(parts) >= 2 and _is_ip(parts[0]):
            for part in parts[1:]:
                domain = normalize_domain(part)
                if domain:
                    blocked.add(domain)
        elif len(parts) == 1:
            token = parts[0]
            if token.endswith("^"):
                token = token[:-1]
            domain = normalize_domain(token)
            if domain:
                target.add(domain)
    return blocked, allowed


class DomainSet:
    """A set of domains where each entry also covers its subdomains."""

    __slots__ = ("_domains",)

    def __init__(self, domains: Iterable[str] = ()):
        self._domains = domains if isinstance(domains, (set, frozenset)) else set(domains)

    def __len__(self) -> int:
        return len(self._domains)

    def __contains__(self, item: object) -> bool:
        return item in self._domains

    def __iter__(self):  # type: ignore[no-untyped-def]
        return iter(self._domains)

    def match(self, name: str) -> str | None:
        """Return the entry covering ``name`` (itself or a parent), if any."""
        domains = self._domains
        if not domains:
            return None
        if name in domains:
            return name
        i = name.find(".")
        while i != -1:
            parent = name[i + 1 :]
            if parent in domains:
                return parent
            i = name.find(".", i + 1)
        return None


@dataclass(frozen=True)
class Verdict:
    blocked: bool
    rule: str | None = None
    source: str | None = None  # allowlist, regex-allow, denylist, regex, exception, blocklist


ALLOWED = Verdict(False)


def compile_regexes(patterns: Iterable[str]) -> list[re.Pattern[str]]:
    compiled = []
    for pattern in patterns:
        try:
            compiled.append(re.compile(pattern, re.IGNORECASE))
        except re.error as exc:
            raise ValueError(f"invalid regex {pattern!r}: {exc}") from None
    return compiled


class Filter:
    """Decides whether a name is blocked.

    Precedence: your allowlist > your denylist (incl. regex) > list exceptions
    (``@@`` rules) > downloaded blocklists.
    """

    def __init__(
        self,
        *,
        blocklist: DomainSet | None = None,
        exceptions: DomainSet | None = None,
        allow: Iterable[str] = (),
        deny: Iterable[str] = (),
        regex_allow: Iterable[str] = (),
        regex_deny: Iterable[str] = (),
    ):
        self.blocklist = blocklist or DomainSet()
        self.exceptions = exceptions or DomainSet()
        self.allow = DomainSet(d for d in map(normalize_domain, allow) if d)
        self.deny = DomainSet(d for d in map(normalize_domain, deny) if d)
        self.regex_allow = compile_regexes(regex_allow)
        self.regex_deny = compile_regexes(regex_deny)

    def check(self, name: str) -> Verdict:
        if rule := self.allow.match(name):
            return Verdict(False, rule, "allowlist")
        for rx in self.regex_allow:
            if rx.search(name):
                return Verdict(False, rx.pattern, "regex-allow")
        if rule := self.deny.match(name):
            return Verdict(True, rule, "denylist")
        for rx in self.regex_deny:
            if rx.search(name):
                return Verdict(True, rx.pattern, "regex")
        if rule := self.exceptions.match(name):
            return Verdict(False, rule, "exception")
        if rule := self.blocklist.match(name):
            return Verdict(True, rule, "blocklist")
        return ALLOWED
