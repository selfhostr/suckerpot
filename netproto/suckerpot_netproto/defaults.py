"""Committed public defaults of the SuckerPot network (design M32 section 6.5).

The values live in ``data/network_defaults.env`` (package data, so inside every signed image) and
are mirrored at ``config/network-defaults.env`` for host scripts. An explicit environment value
always wins over a default; an empty one counts as unset.

A value written ``<LIKE_THIS>`` is a placeholder: it means "not configured". The network cannot
be joined with a placeholder, and the release workflow refuses to publish one. Pure functions,
no network access.

M40 (hub fallback): the optional ``NETWORK_HUB_STANDBY_*`` / ``NETWORK_FEED_STANDBY_*`` keys name
a standby hub and its feed site. A placeholder, an empty value or a missing line means "no
standby", and the release check skips them, so a missing standby never blocks a release. An
operator's ``NETWORK_HUB_URL`` / ``NETWORK_FEED_URL`` may hold an ordered, comma-separated list.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping
from dataclasses import dataclass
from importlib import resources
from urllib.parse import urlsplit

from . import sign
from .feeds import minisign

DEFAULTS_FILE = "network_defaults.env"
WORDS_FILE = "pseudonym_words.txt"
KNOWN_KEYS = (
    "NETWORK_DEFAULTS_VERSION",
    "NETWORK_HUB_URL",
    "NETWORK_HUB_KEY",
    "NETWORK_FEED_URL",
    "NETWORK_FEED_KEY",
    "TRAP_PACK_KEY",
    "NETWORK_HUB_STANDBY_URL",
    "NETWORK_HUB_STANDBY_KEY",
    "NETWORK_FEED_STANDBY_URL",
    "NETWORK_FEED_STANDBY_KEY",
)
KEY_NAMES = ("NETWORK_HUB_KEY", "NETWORK_FEED_KEY")
# May be absent (older defaults files). Empty means "not configured": downloaded trap packs
# (M37) stay off and the bundled packs run.
OPTIONAL_KEYS = (
    "TRAP_PACK_KEY",
    "NETWORK_HUB_STANDBY_URL",
    "NETWORK_HUB_STANDBY_KEY",
    "NETWORK_FEED_STANDBY_URL",
    "NETWORK_FEED_STANDBY_KEY",
)
# (URL name, key name) -> the standby (URL name, key name) appended when the defaults apply (M40).
STANDBY_OF = {
    ("NETWORK_HUB_URL", "NETWORK_HUB_KEY"): ("NETWORK_HUB_STANDBY_URL", "NETWORK_HUB_STANDBY_KEY"),
    ("NETWORK_FEED_URL", "NETWORK_FEED_KEY"): (
        "NETWORK_FEED_STANDBY_URL",
        "NETWORK_FEED_STANDBY_KEY",
    ),
}
# An ordered hub (or feed) list holds at most this many URLs: primary, standby, one spare.
MAX_URLS = 3
MAX_FEED_KEYS = 4
SUPPORTED_VERSION = 1
RESERVED_SUFFIXES = (".local", ".lan", ".internal", ".home.arpa", ".localhost", ".test")

_PLACEHOLDER = re.compile(r"^<[A-Z][A-Z0-9_]*>$")
_LINE = re.compile(r"^([A-Z][A-Z0-9_]*)=(.*)$")


class DefaultsError(ValueError):
    """The defaults file is malformed. Never raised for a placeholder (that is a valid state)."""


def is_placeholder(value: str) -> bool:
    """True for ``<NAME>``-style values and for an empty value."""
    v = value.strip()
    return not v or _PLACEHOLDER.fullmatch(v) is not None or ("<" in v and ">" in v)


def _check_host(host: str) -> None:
    h = host.lower().rstrip(".")
    try:
        ipaddress.ip_address(h.strip("[]"))
    except ValueError:
        pass
    else:
        raise DefaultsError("a URL must name a public DNS host, not an IP address")
    if "." not in h or h.endswith(RESERVED_SUFFIXES):
        raise DefaultsError("a URL must name a public DNS host")


def check_https_url(value: str, *, allow_path: bool) -> str:
    """Normalised https URL (no trailing slash) or DefaultsError. Same rules as the hub URL."""
    url = value.strip().rstrip("/")
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise DefaultsError("a URL must be https with a host")
    if parts.username or parts.password or parts.fragment or parts.query:
        raise DefaultsError("a URL must not hold credentials, a query or a fragment")
    if parts.path and not allow_path:
        raise DefaultsError("this URL must not have a path")
    _check_host(parts.hostname)
    return url


def split_list(value: str) -> tuple[str, ...]:
    """The comma-separated items of a URL or key list, stripped (a URL loses its trailing slash).
    Empty items are kept, so that a checker can refuse them."""
    return tuple(p.strip().rstrip("/") if "://" in p else p.strip() for p in value.split(","))


def check_url_list(value: str, *, allow_path: bool) -> tuple[str, ...]:
    """An ordered list of 1 to ``MAX_URLS`` https URLs with distinct hosts, or DefaultsError."""
    parts = split_list(value)
    if not 1 <= len(parts) <= MAX_URLS:
        raise DefaultsError(f"expected 1 to {MAX_URLS} URLs")
    urls = tuple(check_https_url(p, allow_path=allow_path) for p in parts)
    hosts = [(urlsplit(u).hostname or "").lower() for u in urls]
    if len(set(hosts)) != len(hosts):
        raise DefaultsError("two URLs of the list name the same host")
    return urls


def first_url(value: str) -> str:
    """The primary (first) URL of a list, or ``""``."""
    return split_list(value)[0] if value.strip() else ""


def check_key_list(value: str) -> tuple[str, ...]:
    """A pinned key set (1 to 4 comma-separated public keys) or DefaultsError."""
    try:
        return sign.parse_key_set(value)
    except ValueError as exc:
        raise DefaultsError(f"not a key set: {exc}") from None


def check_feed_key(value: str) -> str:
    """One minisign public key (the feed key is not a hub key set) or DefaultsError."""
    try:
        minisign.parse_public_key(value.strip())
    except ValueError as exc:
        raise DefaultsError(f"not a minisign public key: {exc}") from None
    return value.strip()


def check_feed_keys(value: str) -> tuple[str, ...]:
    """A pinned feed key set: 1 to ``MAX_FEED_KEYS`` distinct minisign public keys (M40)."""
    parts = split_list(value)
    if not 1 <= len(parts) <= MAX_FEED_KEYS:
        raise DefaultsError(f"expected 1 to {MAX_FEED_KEYS} feed keys")
    keys = tuple(check_feed_key(p) for p in parts)
    if len(set(keys)) != len(keys):
        raise DefaultsError("duplicate key in the feed key set")
    return keys


def parse(text: str) -> dict[str, str]:
    """Strict parse of a defaults file: ``KEY=value`` lines, known keys only, no duplicates."""
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = _LINE.fullmatch(line)
        if m is None:
            raise DefaultsError("malformed line")
        name, value = m.group(1), m.group(2).strip()
        if name not in KNOWN_KEYS:
            raise DefaultsError(f"unknown key {name}")
        if name in out:
            raise DefaultsError(f"duplicate key {name}")
        out[name] = value
    missing = [k for k in KNOWN_KEYS if k not in out and k not in OPTIONAL_KEYS]
    if missing:
        raise DefaultsError(f"missing key {missing[0]}")
    return out


@dataclass(frozen=True, slots=True)
class Defaults:
    version: int
    hub_url: str
    hub_key: str
    feed_url: str
    feed_key: str
    trap_key: str = ""
    hub_standby_url: str = ""
    hub_standby_key: str = ""
    feed_standby_url: str = ""
    feed_standby_key: str = ""

    def placeholders(self) -> tuple[str, ...]:
        """Names of the settings that still hold a placeholder (empty tuple when releasable)."""
        values = {
            "NETWORK_HUB_URL": self.hub_url,
            "NETWORK_HUB_KEY": self.hub_key,
            "NETWORK_FEED_URL": self.feed_url,
            "NETWORK_FEED_KEY": self.feed_key,
        }
        return tuple(k for k, v in values.items() if is_placeholder(v))

    @property
    def hub_configured(self) -> bool:
        return "NETWORK_HUB_URL" not in self.placeholders() and (
            "NETWORK_HUB_KEY" not in self.placeholders()
        )

    @property
    def feed_configured(self) -> bool:
        ph = self.placeholders()
        return "NETWORK_FEED_URL" not in ph and "NETWORK_FEED_KEY" not in ph

    @property
    def hub_keys(self) -> tuple[str, ...]:
        """The pinned hub key set. Empty while the key is a placeholder."""
        return () if is_placeholder(self.hub_key) else check_key_list(self.hub_key)

    @property
    def feed_keys(self) -> tuple[str, ...]:
        return () if is_placeholder(self.feed_key) else check_feed_keys(self.feed_key)

    @property
    def hub_standby(self) -> tuple[str, str] | None:
        """(URL, key set) of the standby hub, or None when it is not configured (M40)."""
        return _standby(self.hub_standby_url, self.hub_standby_key)

    @property
    def feed_standby(self) -> tuple[str, str] | None:
        return _standby(self.feed_standby_url, self.feed_standby_key)

    def value(self, name: str) -> str:
        return {
            "NETWORK_HUB_URL": self.hub_url,
            "NETWORK_HUB_KEY": self.hub_key,
            "NETWORK_FEED_URL": self.feed_url,
            "NETWORK_FEED_KEY": self.feed_key,
            "TRAP_PACK_KEY": self.trap_key,
            "NETWORK_HUB_STANDBY_URL": self.hub_standby_url,
            "NETWORK_HUB_STANDBY_KEY": self.hub_standby_key,
            "NETWORK_FEED_STANDBY_URL": self.feed_standby_url,
            "NETWORK_FEED_STANDBY_KEY": self.feed_standby_key,
        }.get(name, "")


def _standby(url: str, key: str) -> tuple[str, str] | None:
    if is_placeholder(url) or is_placeholder(key):
        return None
    return url.strip().rstrip("/"), key.strip()


def from_text(text: str) -> Defaults:
    """Validate a defaults file. Placeholders are accepted; anything else must be well formed."""
    data = parse(text)
    try:
        version = int(data["NETWORK_DEFAULTS_VERSION"])
    except ValueError:
        raise DefaultsError("NETWORK_DEFAULTS_VERSION must be an integer") from None
    if version != SUPPORTED_VERSION:
        raise DefaultsError(f"unsupported defaults version {version}")
    d = Defaults(
        version=version,
        hub_url=data["NETWORK_HUB_URL"],
        hub_key=data["NETWORK_HUB_KEY"],
        feed_url=data["NETWORK_FEED_URL"],
        feed_key=data["NETWORK_FEED_KEY"],
        trap_key=data.get("TRAP_PACK_KEY", ""),
        hub_standby_url=data.get("NETWORK_HUB_STANDBY_URL", ""),
        hub_standby_key=data.get("NETWORK_HUB_STANDBY_KEY", ""),
        feed_standby_url=data.get("NETWORK_FEED_STANDBY_URL", ""),
        feed_standby_key=data.get("NETWORK_FEED_STANDBY_KEY", ""),
    )
    if not is_placeholder(d.hub_url):
        check_https_url(d.hub_url, allow_path=False)
    if not is_placeholder(d.feed_url):
        check_https_url(d.feed_url, allow_path=True)
    if not is_placeholder(d.hub_key):
        check_key_list(d.hub_key)
    if not is_placeholder(d.trap_key):
        check_feed_key(d.trap_key)
    if not is_placeholder(d.feed_key):
        check_feed_keys(d.feed_key)
    _check_standby(d.hub_standby_url, d.hub_standby_key, d.hub_url, d.hub_key, feed=False)
    _check_standby(d.feed_standby_url, d.feed_standby_key, d.feed_url, d.feed_key, feed=True)
    return d


def _check_standby(url: str, key: str, primary_url: str, primary_key: str, *, feed: bool) -> None:
    """A standby is optional, but never half set, and it must fit next to the primary."""
    if is_placeholder(url) and is_placeholder(key):
        return
    if is_placeholder(url) or is_placeholder(key):
        raise DefaultsError("a standby URL and its key must be set together")
    if is_placeholder(primary_url) or is_placeholder(primary_key):
        raise DefaultsError("a standby needs the primary values")
    check_url_list(f"{primary_url},{url}", allow_path=feed)
    if feed:
        check_feed_keys(f"{primary_key},{key}")
    else:
        check_key_list(f"{primary_key},{key}")


def load() -> Defaults:
    """The committed defaults of this package, strictly parsed."""
    text = resources.files("suckerpot_netproto").joinpath("data", DEFAULTS_FILE).read_text("utf-8")
    return from_text(text)


def effective(env: Mapping[str, str], name: str) -> str:
    """``env[name]`` when non-empty, else the committed default, else ``""`` (placeholder)."""
    explicit = env.get(name, "").strip()
    if explicit:
        return explicit
    value = load().value(name)
    return "" if is_placeholder(value) else value


def effective_pair(env: Mapping[str, str], url_name: str, key_name: str) -> tuple[str, str]:
    """The (URL, key) a node uses. Committed defaults apply only when the operator set neither
    value: a half-set pair is returned as is (the caller rejects it), never mixed with a default
    of the other half. A placeholder half means "not configured": both come back empty.

    M40: either value may be a comma-separated list. With the committed defaults, a configured
    standby is appended (``primary,standby`` and the union of the key sets)."""
    url = env.get(url_name, "").strip().rstrip("/")
    key = env.get(key_name, "").strip()
    if not url and not key:
        d = load()
        url, key = d.value(url_name).strip().rstrip("/"), d.value(key_name).strip()
        if is_placeholder(url) or is_placeholder(key):
            return "", ""
        names = STANDBY_OF.get((url_name, key_name))
        standby = _standby(d.value(names[0]), d.value(names[1])) if names else None
        if standby is not None:
            url, key = f"{url},{standby[0]}", f"{key},{standby[1]}"
    return url, key


def _scope_url(env: Mapping[str, str], url_name: str, key_name: str, *, allow_path: bool) -> str:
    try:
        url, key = effective_pair(env, url_name, key_name)
        if not (url and key):
            return ""
        return ",".join(check_url_list(url, allow_path=allow_path))
    except ValueError, OSError:  # DefaultsError, a urlsplit error or an unreadable file
        return ""  # a malformed default or value closes the scope, never opens it


def scope_env(env: Mapping[str, str]) -> dict[str, str]:
    """The hub and feed URLs the egress gate scopes direct mode to (M32 D2): exactly what the
    network code resolves, defaults included. ``NETWORK_HUB_URL`` / ``NETWORK_FEED_URL`` come back
    empty when unset, half-set, a placeholder or invalid, so the scope can only shrink. With a
    standby (M40) each holds the comma-separated list of every hub (or feed) URL."""
    return {
        "NETWORK_HUB_URL": _scope_url(env, "NETWORK_HUB_URL", "NETWORK_HUB_KEY", allow_path=False),
        "NETWORK_FEED_URL": _scope_url(
            env, "NETWORK_FEED_URL", "NETWORK_FEED_KEY", allow_path=True
        ),
    }


def pseudonym_words() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(adjectives, nouns) from the shared word list."""
    text = resources.files("suckerpot_netproto").joinpath("data", WORDS_FILE).read_text("utf-8")
    sections: dict[str, list[str]] = {"adjectives": [], "nouns": []}
    current: str | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            name = line.strip("[]")
            if name not in sections:
                raise DefaultsError(f"unknown word section {name}")
            current = name
        elif current is None or not re.fullmatch(r"[a-z]{2,9}", line):
            raise DefaultsError("malformed word list")
        else:
            sections[current].append(line)
    return tuple(sections["adjectives"]), tuple(sections["nouns"])
