"""RDAP redirects: the APNIC national registries are followed, anything else is refused."""

from __future__ import annotations

import httpx
import pytest

from hub.reports.rdap import RdapDirectory, RdapError, host_allowed

ALLOWED = frozenset({"rdap.apnic.net", "rdap.afrinic.net", "rdap.db.ripe.net"})
DOC: dict[str, list[object]] = {"entities": []}


def directory(routes: dict[str, str]) -> RdapDirectory:
    def handler(request: httpx.Request) -> httpx.Response:
        target = routes.get(str(request.url))
        if target is None:
            return httpx.Response(200, json=DOC)
        return httpx.Response(301, headers={"location": target})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    return RdapDirectory(http=client, host_spacing_s=0)


async def test_krnic_redirect_is_followed() -> None:
    d = directory(
        {
            "https://rdap.apnic.net/ip/211.63.225.145": "https://krnic.rdap.apnic.net/ip/211.63.225.145"
        }
    )
    assert await d._get("https://rdap.apnic.net/ip/211.63.225.145", ALLOWED) == DOC


async def test_other_registry_redirects_still_work() -> None:
    d = directory({"https://rdap.apnic.net/ip/160.119.66.206": "https://rdap.afrinic.net/ip/x"})
    assert await d._get("https://rdap.apnic.net/ip/160.119.66.206", ALLOWED) == DOC
    d = directory({"https://rdap.apnic.net/ip/2.57.121.25": "https://rdap.db.ripe.net/ip/x"})
    assert await d._get("https://rdap.apnic.net/ip/2.57.121.25", ALLOWED) == DOC


@pytest.mark.parametrize(
    "target",
    [
        "https://evil.example/ip/1",
        "http://krnic.rdap.apnic.net/ip/1",  # not https
        "https://krnic.rdap.apnic.net.evil.example/ip/1",
        "https://a.b.rdap.apnic.net/ip/1",  # one label only
        "https://198.51.100.7/ip/1",  # IP literal (documentation range)
        "https://127.0.0.1/ip/1",
        "https://localhost/ip/1",
    ],
)
async def test_other_redirect_targets_are_refused(target: str) -> None:
    d = directory({"https://rdap.apnic.net/ip/1.1.1.1": target})
    with pytest.raises(RdapError, match="host_not_allowed"):
        await d._get("https://rdap.apnic.net/ip/1.1.1.1", ALLOWED)


async def test_hop_limit_still_applies_on_nir_hosts() -> None:
    a, b, c = (f"https://{h}.rdap.apnic.net/ip/1" for h in ("a", "b", "c"))
    d = directory({"https://rdap.apnic.net/ip/1": a, a: b, b: c, c: a})
    with pytest.raises(RdapError, match="too_many_redirects"):
        await d._get("https://rdap.apnic.net/ip/1", ALLOWED)


def test_nir_suffix_needs_apnic_in_the_bootstrap() -> None:
    assert host_allowed("jpnic.rdap.apnic.net", ALLOWED)
    assert not host_allowed("jpnic.rdap.apnic.net", frozenset({"rdap.afrinic.net"}))
