"""M32 protocol additions: verify wire shapes, hub key set and alternate signature, defaults."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from suckerpot_netproto import ERROR_STATUS, ProtoError, defaults, enums, models, sign
from suckerpot_netproto.feeds import minisign
from suckerpot_netproto.models import (
    VerifyResultsRequest,
    VerifyRevealsResponse,
    VerifyTasksResponse,
    parse_body,
    parse_response,
)

FEED_PUBLIC = minisign.generate_keypair().public.encoded
H = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
REPO = Path(__file__).resolve().parents[2]


def _results(*items: dict[str, Any]) -> bytes:
    return json.dumps({"protocol": "spn/1", "items": list(items)}).encode()


FETCHED = {
    "id": "v_0123456789ab",
    "outcome": "fetched",
    "sha256": H,
    "size": 48213,
    "file_type": "elf-arm",
    "family": "mirai",
}


# --- verify models ---


def test_error_code_not_verifier() -> None:
    assert ERROR_STATUS["not_verifier"] == 403
    assert ProtoError("not_verifier").status == 403


def test_reveals_answer() -> None:
    ok = json.dumps({"items": [{"kind": "url", "value_b": H}]}).encode()
    assert parse_response(VerifyRevealsResponse, ok).items[0].value_b == H
    for bad in (
        {"items": [{"kind": "domain", "value_b": H}]},
        {"items": [{"kind": "url", "value_b": "zz"}]},
        {"items": [{"kind": "url", "value_b": H, "x": 1}]},
        {"items": [{"kind": "url", "value_b": H}] * 201},
        {"items": [], "extra": 1},
    ):
        with pytest.raises(ProtoError):
            parse_response(VerifyRevealsResponse, json.dumps(bad).encode())


def test_tasks_answer() -> None:
    task = {
        "id": "v_0123456789ab",
        "url": "http://198.51.100.9/x.sh",
        "lease_until": "2026-11-03T18:00:00Z",
    }
    got = parse_response(VerifyTasksResponse, json.dumps({"tasks": [task]}).encode())
    assert got.tasks[0].url == "http://198.51.100.9/x.sh"
    bad_tasks: list[Any] = [
        [{**task, "id": "v_XYZ"}],
        [{**task, "lease_until": "tomorrow"}],
        [{**task, "url": ""}],
        [{**task, "url": "http://example.org/" + "a" * 2048}],
        [task, task],  # duplicate id
        [task] * 21,
    ]
    for bad in bad_tasks:
        with pytest.raises(ProtoError):
            parse_response(VerifyTasksResponse, json.dumps({"tasks": bad}).encode())


def test_results_request_valid() -> None:
    req = parse_body(
        VerifyResultsRequest,
        _results(
            FETCHED,
            {"id": "v_aaaaaaaaaaaa", "outcome": "timeout"},
            {**FETCHED, "id": "v_bbbbbbbbbbbb", "family": None},
        ),
    )
    assert [i.outcome for i in req.items] == ["fetched", "timeout", "fetched"]
    # padded like every spn/1 request
    padded = sign.pad_body({"protocol": "spn/1", "items": [FETCHED]})
    assert parse_body(VerifyResultsRequest, padded).items[0].size == 48213


@pytest.mark.parametrize("outcome", models.VERIFY_OUTCOMES)
def test_every_outcome_is_accepted_without_fetch_fields(outcome: str) -> None:
    item: dict[str, Any] = {"id": "v_0123456789ab", "outcome": outcome}
    if outcome == "fetched":
        item = FETCHED
    assert parse_body(VerifyResultsRequest, _results(item)).items[0].outcome == outcome


def test_outcomes_match_the_literal() -> None:
    literal = models.VerifyResult.model_fields["outcome"].annotation
    assert set(literal.__args__) == set(models.VERIFY_OUTCOMES)  # type: ignore[union-attr]


def test_results_request_refuses() -> None:
    nofile = {"id": "v_0123456789ab", "outcome": "unreachable"}
    cases: list[dict[str, Any]] = [
        {k: v for k, v in FETCHED.items() if k != "sha256"},
        {k: v for k, v in FETCHED.items() if k != "size"},
        {k: v for k, v in FETCHED.items() if k != "file_type"},
        {**FETCHED, "size": 0},
        {**FETCHED, "size": 67_108_865},
        {**FETCHED, "file_type": "exe"},
        {**FETCHED, "family": "notafamily"},
        {**FETCHED, "sha256": "ABC"},
        {**FETCHED, "id": "x_0123456789ab"},
        {**FETCHED, "outcome": "ok"},
        {**nofile, "sha256": H},
        {**nofile, "family": "mirai"},
        {**nofile, "size": 5},
        {**FETCHED, "extra": 1},
    ]
    for item in cases:
        with pytest.raises(ProtoError) as err:
            parse_body(VerifyResultsRequest, _results(item))
        assert err.value.code == "invalid_payload"


def test_results_request_envelope_rules() -> None:
    with pytest.raises(ProtoError):
        parse_body(VerifyResultsRequest, _results(FETCHED, FETCHED))  # duplicate id
    many = [{"id": f"v_{i:012x}", "outcome": "skipped"} for i in range(51)]
    with pytest.raises(ProtoError):
        parse_body(VerifyResultsRequest, _results(*many))
    fifty = many[:50]
    assert len(parse_body(VerifyResultsRequest, _results(*fifty)).items) == 50
    with pytest.raises(ProtoError) as err:
        parse_body(VerifyResultsRequest, json.dumps({"protocol": "spn/2", "items": []}).encode())
    assert err.value.code == "unsupported_protocol"
    with pytest.raises(ProtoError):
        parse_body(VerifyResultsRequest, json.dumps({"items": []}).encode())
    with pytest.raises(ProtoError) as err:
        parse_body(VerifyResultsRequest, b"x" * (64 * 1024 + 1))
    assert err.value.code == "too_large"


def test_family_and_file_type_vocabularies_are_reused() -> None:
    for fam in enums.FAMILIES_V1:
        item = {**FETCHED, "family": fam}
        parse_body(VerifyResultsRequest, _results(item))


def test_existing_models_still_refuse_new_names() -> None:
    # Old shapes are untouched: unknown fields stay refused.
    with pytest.raises(ProtoError):
        parse_body(
            models.RevealsRequest, json.dumps({"protocol": "spn/1", "items": [], "x": 1}).encode()
        )


# --- key set and alternate signature ---


def _keys(n: int) -> tuple[list[bytes], list[str]]:
    privs = [sign.generate_private_key() for _ in range(n)]
    return privs, [sign.node_key(sign.public_key_of(p)) for p in privs]


def test_parse_key_set() -> None:
    _, keys = _keys(4)  # M40: primary and standby hub, each with a rollover key
    assert sign.parse_key_set(keys[0]) == (keys[0],)
    assert sign.parse_key_set(f" {keys[0]} , {keys[1]},{keys[2]},{keys[3]}") == tuple(keys)
    for bad in (
        "",
        ",",
        f"{keys[0]},",
        f"{keys[0]},{keys[0]}",
        "<HUB_PUBLIC_KEY>",
        "short",
        ",".join([*keys, sign.node_key(sign.public_key_of(sign.generate_private_key()))]),
    ):
        with pytest.raises(ValueError):
            sign.parse_key_set(bad)


def test_answer_accepted_under_any_pinned_key_and_either_header() -> None:
    privs, keys = _keys(3)
    binding = sign.RequestBinding.unsigned("GET", "/v1/info", "n" * 22)
    body = b'{"ok":true}'
    primary = sign.sign_response(privs[0], binding, 200, body)
    alt = sign.sign_response(privs[1], binding, 200, body)
    assert sign.verify_response_any(keys[:2], [primary, alt], binding, 200, body)
    # a node that pins only the new key accepts through the alternate header
    assert sign.verify_response_any([keys[1]], [primary, alt], binding, 200, body)
    # a node that pins only the old key accepts through the primary header
    assert sign.verify_response_any([keys[0]], [primary, alt], binding, 200, body)
    # the alternate header may be absent
    assert sign.verify_response_any([keys[0]], [primary, None], binding, 200, body)
    assert not sign.verify_response_any([keys[2]], [primary, alt], binding, 200, body)


def test_answer_checks_stay_bound_to_the_request() -> None:
    privs, keys = _keys(2)
    binding = sign.RequestBinding.unsigned("GET", "/v1/info", "n" * 22)
    other = sign.RequestBinding.unsigned("GET", "/v1/info", "m" * 22)
    body = b"{}"
    sig = sign.sign_response(privs[0], binding, 200, body)
    assert not sign.verify_response_any(keys, [sig, None], other, 200, body)
    assert not sign.verify_response_any(keys, [sig, None], binding, 201, body)
    assert not sign.verify_response_any(keys, [sig, None], binding, 200, b"{ }")
    assert not sign.verify_response_any(keys, [None, None], binding, 200, body)
    assert not sign.verify_response_any(keys, ["", "!!"], binding, 200, body)


def test_key_set_size_and_garbage_keys_fail_closed() -> None:
    privs, keys = _keys(5)
    binding = sign.RequestBinding.unsigned("GET", "/v1/info", "n" * 22)
    sig = sign.sign_response(privs[0], binding, 200, b"")
    assert not sign.verify_response_any([], [sig], binding, 200, b"")
    assert not sign.verify_response_any(keys, [sig], binding, 200, b"")  # 5 keys
    assert sign.verify_response_any(keys[:4], [sig], binding, 200, b"")  # 4 (M40)
    assert sign.verify_response_any(["garbage", keys[0]], [sig], binding, 200, b"")
    assert not sign.verify_response_any(["<HUB_PUBLIC_KEY>"], [sig], binding, 200, b"")
    with pytest.raises(ProtoError) as err:
        sign.require_response_any(keys[1:3], [sig], binding, 200, b"")
    assert err.value.code == "hub_signature"
    sign.require_response_any(keys[:2], [sig], binding, 200, b"")
    assert sign.key_in_set(keys[:2], keys[1]) and not sign.key_in_set(keys[:2], keys[2])


def test_single_key_verify_response_unchanged() -> None:
    privs, keys = _keys(2)
    binding = sign.RequestBinding.unsigned("GET", "/v1/info", "n" * 22)
    sig = sign.sign_response(privs[0], binding, 200, b"x")
    assert sign.verify_response(keys[0], sig, binding, 200, b"x")
    assert not sign.verify_response(keys[1], sig, binding, 200, b"x")
    assert sign.H_HUB_SIGNATURE == "X-SPN-Hub-Signature"
    assert sign.H_HUB_SIGNATURE_ALT == "X-SPN-Hub-Signature-Alt"


# --- committed defaults ---


def test_committed_defaults_load_and_are_placeholders_until_release() -> None:
    d = defaults.load()
    assert d.version == 1
    assert d.hub_url == "https://suckerpot-hub.selfhostr.io"
    assert d.feed_url == "https://suckerpot-feeds.selfhostr.io/v1"
    # Until the release fills the keys, they are placeholders and the network is not joinable.
    if d.placeholders():
        assert set(d.placeholders()) == {"NETWORK_HUB_KEY", "NETWORK_FEED_KEY"}
        assert not d.hub_configured and not d.feed_configured
        assert d.hub_keys == () and d.feed_keys == ()
    else:
        assert d.hub_configured and d.feed_configured
        assert len(d.hub_keys) == 1 and len(d.feed_keys) == 1


def test_host_mirror_is_identical_to_package_data() -> None:
    pkg = Path(defaults.__file__).parent / "data" / defaults.DEFAULTS_FILE
    mirror = REPO / "config" / "network-defaults.env"
    assert mirror.read_bytes() == pkg.read_bytes()


def test_placeholder_detection() -> None:
    for v in ("", "  ", "<HUB_PUBLIC_KEY>", "<FEED_PUBLIC_KEY>", "prefix<X>"):
        assert defaults.is_placeholder(v)
    assert not defaults.is_placeholder("https://suckerpot-hub.selfhostr.io")
    assert not defaults.is_placeholder(
        sign.node_key(sign.public_key_of(sign.generate_private_key()))
    )


def _file(**over: str) -> str:
    _, keys = _keys(2)
    values = {
        "NETWORK_DEFAULTS_VERSION": "1",
        "NETWORK_HUB_URL": "https://hub.example.org",
        "NETWORK_HUB_KEY": ",".join(keys),
        "NETWORK_FEED_URL": "https://feeds.example.org/v1",
        "NETWORK_FEED_KEY": FEED_PUBLIC,
    }
    values.update(over)
    return "# c\n" + "\n".join(f"{k}={v}" for k, v in values.items() if v != "<DROP>") + "\n"


def test_real_values_validate() -> None:
    d = defaults.from_text(_file())
    assert d.placeholders() == ()
    assert d.hub_configured and d.feed_configured
    assert len(d.hub_keys) == 2 and len(d.feed_keys) == 1


@pytest.mark.parametrize(
    "over",
    [
        {"NETWORK_DEFAULTS_VERSION": "2"},
        {"NETWORK_DEFAULTS_VERSION": "x"},
        {"NETWORK_HUB_URL": "http://hub.example.org"},
        {"NETWORK_HUB_URL": "https://hub.example.org/path"},
        {"NETWORK_HUB_URL": "https://user:pw@hub.example.org"},
        {"NETWORK_HUB_URL": "https://198.51.100.9"},
        {"NETWORK_HUB_URL": "https://hub.internal"},
        {"NETWORK_HUB_URL": "https://localhost"},
        {"NETWORK_FEED_URL": "https://feeds.example.org/v1?x=1"},
        {"NETWORK_FEED_URL": "ftp://feeds.example.org"},
        {"NETWORK_HUB_KEY": "notakey"},
        {"NETWORK_FEED_KEY": "notakey"},
        {"NETWORK_HUB_KEY": "<DROP>"},
    ],
)
def test_malformed_defaults_are_refused(over: dict[str, str]) -> None:
    with pytest.raises(defaults.DefaultsError):
        defaults.from_text(_file(**over))


def test_trap_pack_key_is_optional_and_checked() -> None:
    """M37: TRAP_PACK_KEY may be absent or empty (downloaded trap packs off); a value must be a
    minisign public key. It never makes a release a placeholder release."""
    assert defaults.from_text(_file()).trap_key == ""
    assert defaults.from_text(_file(TRAP_PACK_KEY="")).trap_key == ""
    d = defaults.from_text(_file(TRAP_PACK_KEY=FEED_PUBLIC))
    assert d.trap_key == FEED_PUBLIC and d.placeholders() == ()
    with pytest.raises(defaults.DefaultsError):
        defaults.from_text(_file(TRAP_PACK_KEY="notakey"))
    committed = defaults.load().trap_key
    assert committed == "" or minisign.parse_public_key(committed)
    assert defaults.effective({"TRAP_PACK_KEY": FEED_PUBLIC}, "TRAP_PACK_KEY") == FEED_PUBLIC


def _standby(**over: str) -> str:
    """A defaults file with a standby hub (M40)."""
    _, keys = _keys(1)
    values = {
        "NETWORK_HUB_STANDBY_URL": "https://hub2.example.net",
        "NETWORK_HUB_STANDBY_KEY": keys[0],
        "NETWORK_FEED_STANDBY_URL": "https://feeds2.example.net/v1",
        "NETWORK_FEED_STANDBY_KEY": OTHER_FEED_PUBLIC,
    }
    values.update(over)
    return _file(**values)


OTHER_FEED_PUBLIC = minisign.generate_keypair().public.encoded


def test_standby_is_optional_and_never_a_placeholder_release() -> None:
    """M40: the standby lines may be absent, empty or placeholders; none makes the release a
    placeholder release, and none adds a hub."""
    for over in (
        {},
        {"NETWORK_HUB_STANDBY_URL": "", "NETWORK_HUB_STANDBY_KEY": ""},
        {"NETWORK_HUB_STANDBY_URL": "<STANDBY_HUB_URL>", "NETWORK_HUB_STANDBY_KEY": "<K>"},
        {"NETWORK_FEED_STANDBY_URL": "<STANDBY_FEED_URL>", "NETWORK_FEED_STANDBY_KEY": "<K>"},
    ):
        d = defaults.from_text(_file(**over))
        assert d.placeholders() == () and d.hub_standby is None and d.feed_standby is None
    committed = defaults.load()
    assert "NETWORK_HUB_STANDBY_URL" not in committed.placeholders()


def test_standby_values_are_checked() -> None:
    d = defaults.from_text(_standby())
    assert d.hub_standby is not None and d.hub_standby[0] == "https://hub2.example.net"
    assert d.feed_standby is not None
    for over in (
        {"NETWORK_HUB_STANDBY_KEY": "<STANDBY_HUB_KEY>"},  # half set
        {"NETWORK_HUB_STANDBY_URL": "http://hub2.example.net"},
        {"NETWORK_HUB_STANDBY_URL": "https://hub.example.org"},  # the primary's host
        {"NETWORK_HUB_STANDBY_KEY": "notakey"},
        {"NETWORK_FEED_STANDBY_KEY": "notakey"},
        {"NETWORK_FEED_STANDBY_URL": "https://feeds2.example.net/v1?x=1"},
    ):
        with pytest.raises(defaults.DefaultsError):
            defaults.from_text(_standby(**over))


def test_effective_pair_appends_the_standby(monkeypatch: pytest.MonkeyPatch) -> None:
    text = _standby()
    monkeypatch.setattr(defaults, "load", lambda: defaults.from_text(text))
    d = defaults.from_text(text)
    url, key = defaults.effective_pair({}, "NETWORK_HUB_URL", "NETWORK_HUB_KEY")
    assert url == "https://hub.example.org,https://hub2.example.net"
    assert key == f"{d.hub_key},{d.hub_standby_key}"
    assert len(sign.parse_key_set(key)) == 3
    furl, fkey = defaults.effective_pair({}, "NETWORK_FEED_URL", "NETWORK_FEED_KEY")
    assert furl.split(",")[1] == "https://feeds2.example.net/v1"
    assert len(defaults.check_feed_keys(fkey)) == 2
    # The operator's own pair never mixes with a default standby.
    own = {"NETWORK_HUB_URL": "https://mine.example.com", "NETWORK_HUB_KEY": d.hub_standby_key}
    assert defaults.effective_pair(own, "NETWORK_HUB_URL", "NETWORK_HUB_KEY") == (
        "https://mine.example.com",
        d.hub_standby_key,
    )
    # The direct-mode scope names every hub and feed host.
    scope = defaults.scope_env({})
    assert scope["NETWORK_HUB_URL"] == "https://hub.example.org,https://hub2.example.net"
    assert defaults.effective({}, "NETWORK_HUB_URL") == "https://hub.example.org"


def test_url_lists() -> None:
    assert defaults.check_url_list(
        "https://a.example.org/, https://b.example.org", allow_path=False
    ) == ("https://a.example.org", "https://b.example.org")
    for bad in (
        "https://a.example.org,https://a.example.org",
        "https://a.example.org,",
        "https://a.example.org,https://b.example.org,https://c.example.org,https://d.example.org",
    ):
        with pytest.raises(defaults.DefaultsError):
            defaults.check_url_list(bad, allow_path=False)
    assert defaults.first_url("https://a.example.org,https://b.example.org") == (
        "https://a.example.org"
    )


def test_info_role_fields_are_optional() -> None:
    from suckerpot_netproto import models

    base = {
        "protocols": ["spn/1"],
        "hub_key": _keys(1)[1][0],
        "pow": {"algorithm": "sha256-leading-zero-bits", "difficulty": 20},
        "limits": dict.fromkeys(
            (
                "max_observations_bytes",
                "max_body_bytes",
                "max_sources",
                "max_payloads",
                "max_c2",
                "max_files",
                "max_reveals",
                "max_rechecks",
            ),
            1,
        ),
        "thresholds": {"min_nodes": 5, "min_age_days": 14},
        "today": "2026-11-28",
    }
    assert models.InfoResponse.model_validate(base).role is None
    info = models.InfoResponse.model_validate({**base, "role": "standby", "epoch": 3})
    assert info.role == "standby" and info.epoch == 3
    with pytest.raises(ValueError):
        models.InfoResponse.model_validate({**base, "role": "leader"})


def test_software_version() -> None:
    from suckerpot_netproto import enums

    assert enums.software_version("v0.16.0") == "0.16.0"
    assert enums.software_version("0.16.0-rc.1") == "0.16.0-rc.1"
    assert enums.software_version(" 0.16.0 ") == "0.16.0"
    for bad in (
        None, "", "dev", "0.16", "0.16.0;x", "0.16.0-" + "a" * 30, "abc1234", "0.16.0/x",
        "\u0660.16.0", "0.\u0661\u0666.0",  # Arabic-Indic digits: not ASCII
    ):  # fmt: skip
        assert enums.software_version(bad) is None


def test_parse_is_strict() -> None:
    good = _file()
    for bad in (
        good + "NETWORK_EXTRA=1\n",
        good + "NETWORK_HUB_URL=https://hub.example.org\n",
        good + "not a line\n",
        good + "network_hub_url=x\n",
    ):
        with pytest.raises(defaults.DefaultsError):
            defaults.from_text(bad)


def test_effective_prefers_explicit_environment_value() -> None:
    assert defaults.effective(
        {"NETWORK_HUB_URL": "https://hub.example.org"}, "NETWORK_HUB_URL"
    ) == ("https://hub.example.org")
    assert defaults.effective({"NETWORK_HUB_URL": "  "}, "NETWORK_HUB_URL") == (
        "https://suckerpot-hub.selfhostr.io"
    )
    # a placeholder default reads as unset
    if defaults.load().placeholders():
        assert defaults.effective({}, "NETWORK_HUB_KEY") == ""
    assert defaults.effective({}, "NETWORK_UNKNOWN") == ""


def test_defaults_file_names_no_private_values() -> None:
    text = (REPO / "config" / "network-defaults.env").read_text()
    assert not re.search(r"\b(?:10|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d+\.\d+", text)
    # the product name may appear only inside the public hostnames of the hub and the feed, and
    # of their standby (owner decision 2026-11-04)
    stripped = text
    for host in (
        "suckerpot-hub.selfhostr.io",
        "suckerpot-feeds.selfhostr.io",
        "suckerpot-hub2.selfhostr.io",
        "suckerpot-feeds2.selfhostr.io",
    ):
        stripped = stripped.replace(host, "")
    assert "suckerpot" not in stripped.lower()


# --- pseudonym words ---


def test_pseudonym_words() -> None:
    adjectives, nouns = defaults.pseudonym_words()
    assert len(adjectives) >= 64 and len(nouns) >= 64
    assert len(set(adjectives)) == len(adjectives) and len(set(nouns)) == len(nouns)
    assert not set(adjectives) & set(nouns)
    reserved = {
        "admin", "administrator", "root", "hub", "official", "moderator", "staff", "support",
        "system", "network", "node", "suckerpot", "selfhostr", "honeypot",
    }  # fmt: skip
    pattern = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.-]{1,22}[A-Za-z0-9]$")
    for a in adjectives:
        for n in (nouns[0], nouns[-1], max(nouns, key=len)):
            name = f"{a}-{n}-99"
            assert pattern.fullmatch(name) and len(name) <= 24
    for w in (*adjectives, *nouns):
        assert w not in reserved
        assert not any(r in w for r in ("suckerpot", "selfhostr", "honeypot"))
    longest = max(map(len, adjectives)) + max(map(len, nouns)) + 4
    assert longest <= 24
