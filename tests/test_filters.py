from raspbpi.modules.adblock.filters import DomainSet, Filter, normalize_domain, parse_list

SAMPLE = """
# StevenBlack style hosts
127.0.0.1 localhost
0.0.0.0 0.0.0.0
0.0.0.0 ads.example.com   # inline comment
0.0.0.0 tracker.one tracker.two
::1 ip6-localhost
:: v6sink.example.net

! Adblock style
[Adblock Plus 2.0]
||doubleclick.net^
||important.example^$important
||thirdparty.example^$third-party
@@||good.doubleclick.net^
example.org##.banner
||example.com/path^
/regex-rule/
|https://url.anchor/

plain.example
*.wild.example
BAD_domain-.com
Upper.Case.Example.
"""


def test_parse_formats():
    blocked, allowed = parse_list(SAMPLE)
    assert {"ads.example.com", "tracker.one", "tracker.two", "v6sink.example.net"} <= blocked
    assert {"doubleclick.net", "important.example", "plain.example", "wild.example", "upper.case.example"} <= blocked
    assert allowed == {"good.doubleclick.net"}
    for skipped in ("localhost", "0.0.0.0", "ip6-localhost", "thirdparty.example", "example.org", "example.com"):
        assert skipped not in blocked


def test_normalize():
    assert normalize_domain("*.Ads.Example.COM.") == "ads.example.com"
    assert normalize_domain("bücher.de") == "xn--bcher-kva.de"
    assert normalize_domain("bad..domain") is None
    assert normalize_domain("-bad.com") is None
    assert normalize_domain("") is None
    assert normalize_domain("a" * 64 + ".com") is None


def test_domainset_matches_subdomains():
    ds = DomainSet({"example.com", "ads.net"})
    assert ds.match("example.com") == "example.com"
    assert ds.match("a.b.example.com") == "example.com"
    assert ds.match("notexample.com") is None
    assert ds.match("ads.net.evil.org") is None


def test_filter_precedence():
    f = Filter(
        blocklist=DomainSet({"tracker.com", "ads.example.com"}),
        exceptions=DomainSet({"ok.tracker.com"}),
        allow=["ads.example.com"],
        deny=["evil.com", "ok.tracker.com"],
        regex_deny=[r"^ad\d+\."],
    )
    assert f.check("x.tracker.com").blocked and f.check("x.tracker.com").source == "blocklist"
    assert f.check("ads.example.com").source == "allowlist"
    assert not f.check("ads.example.com").blocked
    # your denylist beats list exceptions
    assert f.check("ok.tracker.com").blocked and f.check("ok.tracker.com").source == "denylist"
    assert f.check("ad123.cdn.org").source == "regex"
    assert not f.check("example.org").blocked
