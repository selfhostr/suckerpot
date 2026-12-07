# Progress log

Newest entries at the bottom. One entry per milestone or significant step: date, what was done, what is left.

## 2026-10-24 — M0 Bootstrap

- Created `.gitignore` first, then the project rules and review checklists, roadmap, architecture and security docs, README skeleton, MIT licence and `.env.example` (placeholders only).
- Added a gitleaks pre-commit hook (`scripts/install-hooks.sh`, custom rule for private IPv4 ranges) and a CI workflow (gitleaks over full history, Python/web lint and tests, compose config check).
- Left open: CI to be confirmed green on GitHub; secret scanning and push protection to be enabled in the repo settings by the owner.

## 2026-10-24 — M1 Foundations

- Shared Event schema and Redis publisher (`sensors/common`), demo generator (`scripts/demo`: ~3,000 realistic sessions over 30 days across SSH, Telnet, Web and RDP, plus a live mode).
- TimescaleDB schema with Alembic (events hypertable, sessions), least-privilege roles for ingest and the API with statement timeouts.
- Ingest: Redis Streams consumer, batched writes and session upserts, stream trimming after ACK, dead-lettering of poison messages.
- API: sessions, events and summary endpoints with keyset pagination; the live WebSocket feed and SPA serving (early M3 backend work) with security headers.
- Compose stack with four networks, Redis ACL users (admin, sensor, ingest, health), full container hardening and no added capabilities; justfile; CI with lint, typecheck, unit and integration tests and a full compose smoke test.
- Documentation site (Sphinx + MyST, Read the Docs config).
- Security review: first pass FAIL (unbounded stream, egress, poison messages, defaults), all fixed; second pass PASS. Remaining low/medium follow-ups are listed under M2.
- Verified: all services healthy, demo data end to end, WebSocket live feed, only the dashboard port published (loopback by default).

## 2026-10-25 — M2 to M7, most of M8

- Sensors: SSH (OpenSSH 9.6 fingerprint, emulated shell with fake filesystem, terminal replay), Telnet (BusyBox telnetd, Mirai flows), Web (Apache 2.4.58 + PHP 8.3 byte-identical error pages, WordPress/phpMyAdmin, PHP2Shell detection), RDP (Windows NLA, username capture). Each has its own ingress network without NAT, internal network to Redis, Redis user limited to XADD on its stream, watchdog, cgroup memory guard and per-connection/IP/global budgets.
- Security reviews: SSH 4 passes, Web 4 passes, Telnet 2, RDP 2, auth 1 — all PASS. No path executes attacker input.
- Pipeline: per-sensor streams, multi-stream ingest with never-trim-past-pending, enrichment (DB-IP Lite or MaxMind, AbuseIPDB/GreyNoise with quotas), regex-free YAML tagging, publisher byte backstop, retention (90 d raw, compression, continuous aggregates) and disk guard.
- API and UI: analytics, insights, trends, malware, settings, single-admin auth (argon2, CSRF, rate limits); pages Live (3D globe), Overview, Attacks, Session detail with safe terminal replay, Attackers, Trends, Malware, Settings, login; screenshot mode.
- Ops: backups, host firewall template, port guard, CI overlay, Sphinx docs, project page and offline demo for GitHub Pages.
- Left for v0.1.0: owner actions (firewall, disk, GitHub Pages/RTD/secret scanning), then the release.

## 2026-10-25 — M9 Seven more sensors

- Sensors: Redis 7.2 (6379), Docker Engine API 27.3 (2375), MySQL 8.0 (3306), SQL Server 2019/2022 with TLS inside PRELOGIN (1433), Android ADB TV box (5555), SMB2/3 with NTLM capture and SMB1 disabled (445), SIP/Asterisk over UDP and TCP (5060). Each tested with real clients (redis-cli, docker CLI, mysql/PyMySQL/hydra, impacket/sqlcmd, adb, smbclient, sipsak/SIPVicious) and nmap.
- New sensor contract lessons 16–18: wall-clock CPU budgets with per-IP buckets, pending output charged to the memory budget, per-IP event fairness with a priority path and a disconnect reserve. SIP never sends a reply larger than its request (measured amplification under 0.001 during a flood).
- Security reviews: Redis 2 passes, MySQL 2, MSSQL 3, ADB 2, Docker 2, SMB 2, SIP 2, compose and Redis ACLs 1 — all PASS. Every first-pass failure was a denial of service; no path executes attacker input, writes outside its data directory or opens outbound connections.
- Pipeline and UI: tags and severities for the new flags, per-IP brute-force tagging and insight, multi-sensor filters, readable scan summaries, demo data for eleven sensors; sensors grouped into four colour families; a flat world map is now the default Live view, with the globe as an option.
- Ops: memory limits sized from measured peaks, OOM and CPU priorities that protect db/redis/ingest, a shorter stream cap for the new sensors, port guard extended, conntrack sysctl and optional sensor slice templates.

## 2026-10-25 — M13 Indicators and threat intelligence

- Ingest extracts URLs, domains, IPs and file hashes from stored events (bounded scanning, no regular expressions; credentials stripped, private, documentation and own values dropped) into `indicators` and bounded `indicator_sessions` (migration 0009, retention aligned with raw events).
- Passive enrichment: URLhaus and ThreatFox (one abuse.ch Auth-Key) and VirusTotal for hashes only, at three fixed hosts, no redirects, byte caps, timeouts, persisted daily quotas (VirusTotal default 400) and a 24 h cache. Keys come from `.env` or Settings, like the other providers.
- API: indicators list, detail, a bounded infrastructure graph, and owner-triggered CSV and STIX 2.1 export.
- Web: an Infrastructure page (finding, flow diagram of addresses, indicators and families, list fallback on mobile, filterable table, detail panel, export buttons). Indicators are defanged text, never links.
- Open: migration 0009 follows 0007 (0008 reserved), to be re-chained at merge.

## 2026-10-25 — M11 Settings you can edit

- AbuseIPDB, GreyNoise and MaxMind keys can be set, replaced and removed from Settings. Keys are stored with AES-256-GCM (key derived from `SETTINGS_ENCRYPTION_KEY`, provider bound as associated data), shown only by their last four characters, and every change needs the admin password again; five wrong passwords end the session.
- Ingest reloads keys every 30 s without a restart; Settings shows where each key comes from (`.env` or Settings). "Test key" asks ingest for one quota-counted check, at most 10 per provider per day.
- Security review PASS; follow-ups fixed (MaxMind redirect, shared re-auth budget, test cap, no forced GeoIP re-download, weak or reused master keys refused). A sealed-box scheme so the API can only encrypt is listed for later.

## 2026-10-25 — M10 RDP sensor, deeper

- CredSSP now goes as far as the NTLM challenge: every brute-force attempt records domain, user, workstation and NTLM version (an 8-byte response preview only). Responses for a short list of public decoy accounts are verified against their known passwords, so weak-password attempts are recognised; nothing is ever cracked and no session is granted.
- Optional "NLA disabled" mode (off by default) runs the MCS/GCC sequence up to the Client Info PDU and records the cleartext credentials TLS-only clients send.
- Client tool identification (nmap, FreeRDP and the tools built on it, rdesktop, mstsc) from JA3, cookie, NTLM and GCC data, stored on the session and shown on the session page; new tags `bluekeep`, `weak-credentials` and `rdp-cleartext`.
- Security review: first pass FAIL (a busy loop in the optional MCS path, TLS slots without a per-IP cap), both fixed; second pass PASS in both modes. Contract lessons 16–18 now apply to RDP too.

## 2026-10-25 — M12 CVE watch

- Ingest: a daily job mirrors the CISA KEV catalogue, recent NVD CVEs (API 2.0, paced to the rate limit) and GitHub security advisories into a new `cve` table. Downloads are capped in size and time, never follow redirects and are validated item by item; every request spends a persisted daily quota, and a failing feed is retried after an hour without stopping the others. NVD and GitHub keys are optional and set from Settings like the other provider keys.
- Relevance: `ingest/rules/cve/relevance.yaml` maps the emulated services (Apache + PHP, WordPress, phpMyAdmin, OpenSSH, BusyBox telnetd, RDP, Redis, Docker, MySQL, SQL Server, ADB, SMB, Asterisk/SIP) to CPE vendors and keywords and gives each CVE a relevance (high, medium, none) and matched services. The same file links CVE ids to our tags so "seen in our traffic" counts real sessions. Non-KEV, non-relevant CVEs are pruned after 180 days.
- API: `GET /api/v1/cves` (keyset pagination, filters for relevance, KEV, severity, period and text, rank or date order), `GET /api/v1/cves/{id}` (with traffic counts) and `GET /api/v1/cves/sync` (feed status). The enrichment settings now report the NVD and GitHub keys.
- UI: a "CVE watch" page that opens with a plain-English finding, a ranked list with severity, KEV, relevance, matched services and traffic counts, a detail panel, a feed status card and a "Propose a trap" button that only copies a trap-sheet template. Settings gets NVD and GitHub key rows. Demo data (fictional `CVE-2099-*` ids) lives in the MSW mocks.
- Left open: the owner reviews trap proposals before anything is built; security and UI reviews.

## 2026-10-25 — M14 Users and roles

- Database users with the roles `admin` and `viewer`, next to the `.env` owner account, which still works exactly as before (always an admin, usable without the database, password only in `.env`). New tables `users` and `audit_log` (migration 0010); the API role manages `users` and appends to `audit_log`, ingest has no access to either. The audit log is pruned after a year by a database job.
- Roles are enforced on the server with a default-deny check attached to every `/api/v1` route when it is included: only sign in, sign out and changing one's own password are open to a viewer. `tests/test_authz.py` calls every state-changing route as a viewer from the OpenAPI route table. The live WebSocket works for both roles.
- Sessions now carry the account and a per-user session version, checked against the database on each request: password change or reset, disable, role change, deletion and "Sign out everywhere" end the user's sessions at once (the WebSocket within five seconds).
- Login hardening: per-username limit next to the per-address and global ones, per-source lockout that grows (5 wrong passwords lock one source for a minute, doubling up to 15) with a high account-wide ceiling that spares the user's known sources (admins can unlock), the owner never limited by name, global and per-name windows that count failures only, the same argon2 work and the same message for unknown names. Passwords: 12 to 256 characters, a bundled list of 1000 common passwords, not the username.
- Onboarding: an admin creates a user and sees a one-time temporary password (hash stored only); the person must choose their own password before any other route answers. Admin actions re-authenticate with the admin's own password (the M11 helper, now shared) and write an audit entry; provider key changes are audited too.
- Web: Settings > Users and Audit log for admins, a read-only shell for viewers (badge, no write controls), a Set your password screen, an account menu with Change password and Sign out, mock data with `?as=viewer` and `?as=first-login`.
- Left open: security and UI reviews; optional TOTP; the owner is never locked out by failures (rate limits still apply).

- Security review follow-up: structural route test, `system` actor and ids in audit details, WebSocket closes with 1013 after repeated session-check failures, THIRD_PARTY_NOTICES.md for the common-password list.

## 2026-10-25 — M15 to M19: campaigns, ATT&CK, Defend, scripts, alerts, Today

- **M15 Campaigns and ATT&CK.** A shared command normaliser, a bounded clustering job that groups finished sessions by shared keys (script, exploit, credential list, payload host, file hash, malware family), campaign pages with a plain-English story, an ATT&CK catalogue synced hourly and event rules that tag sessions with techniques, and a Techniques heatmap. Migration 0011.
- **M16 Defend.** Scored blocklists (addresses, hosts, URLs, hashes) with a reason for every point, a never-list for resolvers, big SaaS and CDN names and the owner's own addresses, overrides with audit entries, exports for OPNsense and pfSense aliases, plain text and CSV, an opt-in token feed under `/feeds` (off by default), Sigma and Suricata rules marked "review before deploying", and "Your exposure", an inventory compared with recorded attacks. Migration 0012. Documented in [Defend](../defend.md).
- **M17 Script library.** Sessions with two or more commands are fingerprinted into scripts, explained by a declarative annotation base, with an optional LLM explainer (`LLM_ENABLED`, off by default) that sees only the normalised script text, under a daily call quota and a monthly token cap. Migration 0013.
- **M18 Alerts and weekly report.** Discord, Microsoft Teams and e-mail (TLS only) channels with validated, encrypted targets, four event alert rules and a weekly report rule, all off until switched on, a rate-limited outbox with a test button, and a weekly report with a printable view. Migration 0014.
- **M19 Today, search and research scanners.** A Today home page, a global search box, a glossary, and research scanners (for example known internet crawlers) labelled benign by the network that owns them. Benign is an allowlist of harmless behaviour, decided on what the session did, never on its user agent. Migration 0015.
- **Security reviews.** Each milestone went through a security review. The first pass of each one returned FAIL or findings, which were fixed. A second pass returned PASS.
- **Left open.** The campaign cap per network and ASN, commit per chunk in clustering, and payload analysis in quarantine (to be framed with the owner). See the [roadmap](roadmap-history.md) "Later" list. The M14 security and UI reviews are still unticked.

## 2026-10-27 — Simpler navigation and a story-style Today

- Navigation: 18 sidebar entries became 10 hubs with an underline tab strip above the page title, defined once in `web/src/app/nav.ts`. Detail pages light up their hub; the Styleguide shows only in dev builds; a new `/networks` route holds the ASN view.
- Today: rewritten around `GET /api/v1/story` (bounded queries on `sessions`, 3 s statement timeout, 30 s cache). A Sankey of origin, door and deepest stage reached, an hour strip that links to the matching sessions, and story cards whose plain sentences come from templates while attacker text stays in the technical details, clipped. The previous "what you can do" cards remain at the bottom.
- Attacks: new `stage`, `since` and `until` filters, so every number on Today opens the sessions behind it.
- Reviews: security review PASS (three low findings fixed: statement timeout on the stage filter, quoted hrefs, clipped org names); design review fixes applied (Sankey labels, stage colours, underline tabs, no duplicated navigation, attacker row width, hour strip key and ticks).

## 2026-10-30 — M20 Synology NAS sensor and CVE watch fixes

- **Synology sensor.** A twelfth sensor that looks like an unpatched Synology NAS on DSM 7.2.1 (Update 11). It serves the DSM login page and the Web API on HTTP 5000 and HTTPS 5001. Logins always fail with real DSM error codes, and the credentials are recorded. Nothing a client sends is run, written or fetched. Documented in [Synology](../sensors/synology.md).
- **Tags for the C3RB3R campaign.** Forged session IDs and SCGI header injections (CVE-2026-13639 and CVE-2026-13684) are tagged `synology-exploit`, and ransomware indicators `c3rb3r`. Both are severe. DSM API calls are tagged `synology-dsm`. ATT&CK mapping: T1190 and T1486. Migration 0017 adds the sensor to the inventory.
- **Compose and ports.** `sensor-synology` with its own network, Redis user and volume, `SYNOLOGY_*` settings in `.env.example`, and 5000 and 5001 in the port guard.
- **CVE watch.** The NVD window is 60 days. It is read in one-day chunks, oldest first, with a page budget, so a busy feed no longer loses CVEs silently at 10,000 results. A partial run resumes from its last complete chunk. GitHub advisories are read in seven-day chunks. A one-time start-up rewind refills shallow history, and watched CVEs missing from the table are fetched by id.
- **Integration tests.** `just test-integration` uses `docker-compose.it.yml`, an overlay that keeps `redis` on the backend network only, so the throwaway project fits next to the live stack.
- **Closed on 2026-10-31.** Security review passed. Deployed: every service healthy, and the Synology ports receive internet traffic. An `INGEST_STREAMS` override written before M20 left out `events:synology`; ingest now logs a warning when the override omits a built-in sensor stream.
- **CI.** Python is pinned to 3.13 in the uv jobs. Two flaky tests are fixed: the Docker sensor no longer answers 409 to an unnamed create whose random name was taken, and the alert test fixtures retry a table reset picked as a deadlock victim.

## 2026-10-31 — M21 Anonymous egress, payload collection and static analysis

- **Anonymous egress.** A `vpn` service (WireGuard through gluetun, profile `egress`) is now the only container with a route to the internet. It has a kill switch, an HTTP proxy and a read-only control server. The old `egress` network is gone. `ingest` and the new `collector` reach the internet only through the proxy, using the shared `suckerpot_egress` package. An egress gate runs a self-check every 5 minutes (tunnel up, two echo services agree, the address matches gluetun's, is global and is in the allowed network) and pauses all lookups when it fails. Events are still stored. Without the profile every outbound feature stays idle.
- **Guardrails.** `just guardrails` is a static test of the compose files (networks, members, capabilities, DNS, proxy variables). `just egress-check` proves the isolation on the running stack, including a tunnel-down test. The host firewall (`scripts/host/firewall.nft`) gets rules for `sp-vpn`, `sp-egress` and `sp-samples`.
- **Collector and analyzer.** The collector fetches captured download URLs through the proxy with an SSRF validator, size, time, redirect and rate caps, and writes files to a quarantine volume under their sha256 name (mode 0400, never executed). The analyzer has no network. It identifies the type and architecture, hashes (sha256, sha1, md5, TLSH), extracts strings, runs YARA rules, deobfuscates shell scripts as text and extracts next-stage URLs and C2 addresses, in a resource-limited child process. Migration 0018 and two new database roles.
- **API and UI.** `/api/v1/samples`, the chain, an admin-only password-protected archive download, and `/api/v1/egress`. A Samples tab on Malware, a sample page and an Egress card in Settings.
- **Reviews.** Security review passed (egress, quarantine, parser safety on hostile files). UI review passed.
- **Not deployed.** The owner still has to add the VPN settings, apply the new host firewall rules and run `just egress-check`. See [Deployment](../deployment.md#anonymous-egress-vpn). TFTP and FTP URLs are recorded but not fetched.

## 2026-10-31 — M22 Anonymous reporting

- **Reports.** A new `reporting/` package (evidence allow-list, redaction, identity guard, renderers for plain text, X-ARF v0.2, `.eml`, STIX 2.1 and MISP, encrypted sample bundle) and an ingest worker (`ABUSE_REPORTS_ENABLED`, off by default) that finds abuse contacts over RDAP through the egress gate and builds drafts per recipient and kind. Migration 0019 and the API under `/api/v1/abuse`. The stack never sends anything and stores no mail settings.
- **Identity guard.** Every artefact is checked right before it is returned and refused with reason codes only. It fails closed when no confirmed address of the monitored system is known. Learned self terms (seen from at least two distinct /24 or /48 networks, or declared by sensors in `data.self_identity`) stay inactive until the owner confirms them, and count only while fresh (72 h). `just abuse-guard-check` proves it on the live data.
- **Wording.** The package ships none. The owner writes the introduction, closing text, note and subject template in Settings > Reporting, because shipped text in a public repo could be searched. Times are rounded to the minute by default.
- **UI.** The Abuse reports page and report page, Export for CERT, the sample bundle dialog and the Settings > Reporting tab.
- **Decisions.** X-ARF v0.2 by mail only, domains go to the registrar only, CERT exports default to TLP:GREEN with both STIX and MISP.
- **Known limit.** A reported network can match times and ports against its flow logs. See [Security](../SECURITY.md#anonymous-reporting-m22).
- **Reviews.** Security review passed.
- **Not deployed.** The owner still has to turn the worker on, fill Settings > Reporting, confirm the self terms and run `just abuse-guard-check`. See [Reporting attacks](../reporting.md).

## 2026-11-01 — M23 Upload the VPN configuration from the dashboard

- **Upload.** Settings > VPN takes the WireGuard `.conf` from the VPN provider after asking for the password again. The API parses it strictly (no `PostUp` and the like, IP endpoint only, global address, full tunnel, canonical keys) and writes a rebuilt `wg.env` into the new `vpn-config` volume, mounted read-write in `api` and read-only in `vpn` only. The private key is never shown again; audit rows hold the endpoint and a key fingerprint only.
- **Switch.** The `vpn` entrypoint reads the file with fixed patterns (never sourced), refuses a non-global endpoint, and restarts the container when the file changes. During the restart nothing leaves: the other services have no route of their own. The API gets no Docker socket and no new network.
- **Trusted exits.** A new exit address stays blocked until the owner trusts the /24 the ingest gate observed (table `egress_trusted_exits`, migration 0020, at most 8 rows). An exit inside the honeypot's own addresses (Settings > Reporting) or in an AS listed in `EGRESS_DENY_ASNS` closes the gate and can never be trusted. The exit's AS and organisation (local GeoLite2) are shown next to it.
- **Reviews.** Security review passed; its findings (home-IP trust, collector-planted candidate, IPv6 scope ids, entrypoint endpoint check, a read/checksum race, body size, stale temp files) are fixed. UI review approved.
- **Fixed on the way.** The abuse, alerts and intel workers no longer wait up to an hour for their first run on a host that booted recently (this made CI fail on fresh runners).

## 2026-11-01 — M24 Guided tour, setup checklist and tunnel controls

- **Tour and help.** A seven-step tour on first login, replayable from the top bar, and a "?" help on every page and Settings tab. The texts were checked against the design documents: nothing overpromises (the stack never sends a report itself, the sensors still answer attackers on the home address).
- **Setup checklist.** `GET /api/v1/setup/status` computes eight items from the real state and links each one to the screen that fixes it. The host firewall is outside the stack's view: the card points to `just egress-check`.
- **Tunnel controls.** "Check now" (no password, one per 10 s, migration 0021) and "Reconnect" (password, one per minute, a marker file the `vpn` entrypoint watches without reading it). A closed gate re-checks every 20 s, so a tunnel restart no longer pauses lookups for five minutes.
- **Reviews.** UI review approved after two rounds (copy accuracy, duplicated VPN controls, tour layout on phones).

## 2026-11-01 — M25 Sending abuse reports: send queue and optional SMTP

- **Decision change.** M22 said the stack never sends mail. The owner asked for optional sending: it is off by default, and the manual queue stays the main path (free Proton addresses have no SMTP).
- **Send queue.** One ready report at a time: open in the mail app with the full text on the clipboard, then "Sent, next".
- **SMTP.** Profile in Settings > Reporting (encrypted password the API cannot read back, re-authentication, Proton preset), modes off / click / automatic with a hold time, Cancel and a daily cap. The API only queues requests; ingest sends through the VPN proxy after re-checking the report and running the identity guard on the complete message, envelope and EHLO name. Closed gate: nothing is sent (tested at the socket level). At-most-once delivery with a `sending` state and an `unknown_outcome` result that is never retried.
- **Alerts.** Alert emails and webhooks now go through the identity check: own addresses and terms are masked, and alerts pause until the owner's own address is confirmed.
- **Reviews.** Security review passed; its findings (re-send after a crash, unguarded alerts, an in-thread deadline, request picking, profile locking, a lock timeout, a test address) are fixed. UI review approved.

## 2026-11-01 - Safety: protected volumes and daily backups

- **Incident.** Every live volume of the production project was destroyed, most likely by compose commands in a throwaway checkout whose `.env` copied the live `COMPOSE_PROJECT_NAME`.
- **Fix.** Data volumes are external, named from the required `SUCKERPOT_VOLUME_PREFIX` (no `.env`, no compose), and are created by `just up` (`scripts/ensure-volumes.sh`), which also refuses to start an empty database when dumps exist. The IT and CI overlays make them local; guardrail tests enforce it. `just test-integration` refuses non-`-it-` projects, `just up-test` never uses the live name, and the live recipes need `COMPOSE_PROJECT_NAME` and `SUCKERPOT_VOLUME_PREFIX` from `.env`.
- **Backups.** A `backup` service dumps daily into the external `backups` volume (7 kept); `just backup`, `just backups`, `just restore latest`.

## 2026-11-02 — M28 Installable by anyone

- **Install.** `scripts/install.sh` (also `just install`) checks the machine, asks a few questions, generates every secret on the host, writes `.env` (mode 0600), creates the volumes and starts the stack. It refuses an existing `.env`, existing volumes or containers of the project, and a non-loopback dashboard bind without `--public-host` or `--allow-lan`. Two modes: signed release images (default) or a build from the checkout.
- **Sensor switches.** `SENSOR_<NAME>` (default on) with `just sensors` and `just set`; a sensor switched off while running is stopped and removed, and the port guard follows the selection.
- **First-run setup.** `/setup` wizard (migration 0025) and a Settings "Sensors & ports" tab. The ports step puts the never-forward rule (dashboard, admin SSH, DMZ) first; the VPN step has an idle state.
- **Updates.** `just update` (pre-update dump kept outside retention, signature check before anything runs, pull by verified digest, health check, unfinished-update lock) and `just rollback`. The update check is off by default and goes through the VPN only.
- **Release.** Signed multi-arch images (cosign keyless) published only from a pushed `v*` tag; locally built images are named per compose project, so test stacks can no longer retag the live images.
- **Low memory and VPN idle.** `docker-compose.lowmem.yml`; the VPN stays idle, with no route out, until a WireGuard file is uploaded.
- **Reviews.** Security review failed once (image name collisions, stale dotenv values, mediums), then passed after fixes; the re-review findings (idle mode never starting, unverified image paths, rollback state) are fixed. UI review approved.
- **Deployed.** Backup taken first; migration 0025 applied; every service healthy; no event lost.

## 2026-11-02 — M26 Report outcomes and M27 Takedown tracking

- **Replies (M26).** An optional IMAP reader (`ABUSE_REPLIES_ENABLED`, through the VPN only) reads the reply mailbox header-first, never deletes (seen flag or move only), matches replies to reports by a reply token in the subject, a quoted Message-ID or a bounce, and classifies them with YAML rules. Only a party we wrote to can set an outcome; authentication alone vouches for a genuine bounce and nothing else. Shared-mailbox and trusted provider name (`trusted_authserv_id`) settings.
- **Takedowns (M27).** Reported payload URLs are re-checked by the collector with one bounded GET through the VPN; attacking addresses and C2s are never contacted and are followed passively only. States, time to takedown and per-provider statistics under a 48 h rule. Optional URLhaus/ThreatFox submissions (`ABUSECH_SUBMIT_ENABLED`, off by default) with a review queue and a lookup before each submission.
- **Dashboard.** Results (KPIs, takedown curve, targets and providers, answers), target detail, Submissions with the evidence behind each URL, reply and outcome cards on each report, and Settings → Reporting with IMAP, abuse.ch, a section nav and unsaved-change hints.
- **Migrations.** Renumbered to 0026 and 0027 after the deployed 0025; a test upgrades from 0025 with data to head and back.
- **Reviews.** Security review failed (a poison-pill mail, forged replies, freemail relevance, re-checks reaching attackers, token exposure), then passed after fixes. The merge review caught the forged-reply path reopened by a test-driven change; it is reverted and covered by negative tests. UI review approved after two rounds.
- **Deployed.** Backup taken first; migrations 0026 and 0027 applied; every service healthy; no event lost. Every new worker stays off until its flag is set.

## 2026-11-02 — M29 Opt-in anonymous network

- **Protocol.** `spn/1` in the new `netproto/` package: Ed25519-signed requests and answers bound to each other, replay protection, proof of work at enrolment priced per address prefix, blinding of URLs and domains until consensus, golden test vectors.
- **Hub.** `hub/`, deployed separately and never on a member's home line: enrolment, signed daily batches, consensus (5 eligible nodes, 2 days, cohort cap, corroboration), reputation, grouped reports reviewed by the operator (C2 reports never automatic), no client address stored or logged.
- **Node.** A worker in ingest (migration 0028), off unless `NETWORK_ENABLED` is set and the admin joins with re-authentication and five consents. VPN egress only; allow-listed aggregates guarded against the owner's identity on every item and batch, resent batches guarded again, demo sessions never shared, a random delay of at least 2 h. Leaving deletes everything on both sides.
- **Dashboard.** Network overview, members (pseudonyms, k-anonymous countries), Settings → Network and an optional setup step; `just set` accepts the hub URL and public key with strict validation.
- **Reviews.** Hub review failed (reportability counted ineligible nodes, corroboration on addresses only), then passed. The integration review passed with findings (demo sessions, hub URL validation, resent batches, reveals without an own address, report suppression window, unbounded hub fields), all fixed. UI review approved after fixing a join dialog that could not be completed.
- **Deployed.** Backup taken first; migration 0028 applied; every service healthy; no event lost. The node stays off; no hub is configured.

## 2026-11-02 — M30 Community blocklist feeds

- **Formats.** `netproto` renders the inbound, outbound and outbound-domains lists (plus high tiers) as plain text, nftables, ipset, MikroTik, CSV, JSON and STIX 2.1, re-validating every value so nothing can break firewall syntax; minisign signatures (checked against the upstream `minisign -V`) on a signed `index.json` with a monotonic serial and `valid_until`.
- **Hub.** Feeds are built only from k-supported consensus targets: TCP-proven inbound activity (SIP and scans never list), payload hosts and C2s only with fetch or dropper evidence from several nodes, a 6 h hold, expiry, caps, a change breaker and `HUB_FEED_MODE` (off by default). Tor exits and CDN ranges are always excluded and fail closed when stale. Atomic publication on a log-free Caddy site; public delisting (proof of work, no client address stored) and lookup; operator CLI.
- **Node.** An optional feed worker (`NETWORK_FEED_ENABLED`, off) downloads through the VPN, verifies signatures, rollback and expiry, and swaps entries in one transaction (migration 0029). The dashboard has a Network tab on Blocklists and a local mirror for firewalls (feed token kind `network`).
- **Reviews.** Security review failed twice (an inbound delisting removing outbound hosts, SIP and typed `wget` hosts as attack evidence, high tier and payload links not k-supported, then payload hosts reportable without a fetch), then passed. UI review approved.
- **Deployed.** Backup taken first; migration 0029 applied; every service healthy; no event lost. The feed worker stays off and no hub exists yet.

## 2026-11-03 — M31 Hub pre-production and abuse.ch first

- **Tunnel mode.** The hub can run behind a Cloudflare Tunnel on a host whose ports 80 and 443 are taken: Caddy on one private HTTP port, client addresses trusted only from the connector, and every outbound call (RDAP, range lists, abuse.ch, SMTP over CONNECT) through the VPN proxy, with no direct route and a startup refusal if one appears.
- **abuse.ch first.** Confirmed malware URLs go to URLhaus (optionally automatic), C2s to ThreatFox only after manual approval; bodies carry the indicator and a family only. Payload hosts now need malware-like content everywhere.
- **Site.** A blocklist policy page: listing rules, removal, data protection.
- **Reviews.** Security review failed (one node could get an ordinary page submitted to URLhaus; disputed or delisted targets still submitted; trust of private ranges), then passed after fixes.
- **Deployed.** Main stack: backup first, every service healthy, no event lost. Pre-production hub (temporary, on the same host behind the tunnel) migrated to h0008; feeds, reports and abuse.ch stay off or in review. Known flaky: the mssql `test_expensive_batches_from_two_ips_do_not_delay_a_victim` timing test fails under host load, on main as well.

## 2026-11-03 — M32 Join the network in three commands

- **Participant mode.** `./scripts/install.sh --participant`: one consent prompt, a random pseudonym, sensors, database, ingest and the network node only, no dashboard and no setup beyond opening the printed ports. `./scripts/status.sh` and `./scripts/participant.sh` (leave, join, VPN, auto-update, uninstall); `--full` later keeps the data.
- **No VPN needed.** A new `hubproxy` service is the only way out in that mode: authenticated `CONNECT` to the hub and feed names on 443 only, global addresses only, the TLS SNI must match. The egress gate gets a direct mode scoped to those hosts. The owner's full-mode rendering is unchanged (snapshot test).
- **Verifier nodes.** The hub queues download links reported by 2 or more eligible nodes (migration h0009); a verifier node (role granted by the operator, VPN and collector required) fetches them with every collector guard and no recursion (node migration 0030) and returns an attestation. URLhaus path B needs two reporters plus a malware-like attestation. Off by default, review when enabled.
- **Releases.** Hub and feed public keys ship in the release; nodes pin up to three hub keys and the hub can sign with an alternate key for a rollover. Participants update daily from a cosign-signed release manifest bound to the tag's commit and image digests, 48 h minimum age, rollback on a failed health check.
- **Tests.** End-to-end participant install against a throwaway test hub (48 checks); it found that leaving kept the node at the hub and that switching to full mode failed at its backup, both fixed. Releasing the real keys showed the feed key was validated as a hub key set; fixed.
- **Reviews.** Security review PASS with six low findings (domain fronting through the hub edge, checkout by tag name, manifest digests unchecked, a decoy self address opening the reveal guard, the firewall rule, consent wording), all fixed. UI review asked for a clearer network-check badge; fixed.

## 2026-11-03 — v0.6.0 released

- Tag `v0.6.0` pushed; the release workflow built the 19 images for amd64 and arm64, signed them, passed the smoke install and attached the signed release manifest.
- Verified on a separate machine: `scripts/verify-release.sh v0.6.0` (signer, commit, network defaults hash) and `just verify-images v0.6.0` (all 19 signatures) pass.
- The participant end-to-end job that failed once on CI passed on the next run with no code change: a CI flake, not a regression.

## 2026-11-04 — M33 Network on by default, one-button join

- `NETWORK_ENABLED` defaults to true. The full installer asks "Join the SuckerPot network? [Y/n]" (default yes, `--no-network` declines); ingest joins from the dated consent record in both modes, once, within 7 days, through the VPN only in full mode. A leave stays final; `just set NETWORK_CONSENT=` clears the record. Updates pin `NETWORK_ENABLED=false` on pre-M33 installs that never set it.
- Dashboard: the join dialog lists what is shared and asks only for the password; leave is one button; setup step 8 joins directly.
- Fixed: the setup wizard's sensor list timed out on busy systems (24 h group-by over ~1.3 M events); it now reads the newest event per sensor from the `(sensor, ts)` index.
- Security review PASS; its two medium and five low findings fixed. Lint, typecheck, unit, integration, guardrails and the participant end-to-end test (48/48) green. One collector timing test failed once and passed on rerun.

## 2026-11-04 — v0.7.0 released

- Tag `v0.7.0` built, signed and published by the Release workflow. `scripts/verify-release.sh v0.7.0` checks the manifest (commit a5000af); `just verify-images v0.7.0` reports all 19 image signatures valid.
- Docs build fixed: `design/m33` added to the docs toctree.

## 2026-11-04 — v0.7.1 (fixes)

- The dashboard read the hub address only from `.env`, so Settings → Network said "No network hub is configured" on every installer-made install. The API now uses `suckerpot_netproto.defaults.effective`, like ingest.
- A repeated join while one is pending now explains itself instead of showing a generic error; the "new" standing text no longer states a fixed two-week delay.
- The owner's node joined the network through the dashboard; enrolment went through the VPN (egress-check PASS).

## 2026-11-04 — v0.8.0 (move to Selfhostr)

- Repository transferred to `selfhostr/suckerpot`; every link, default image prefix (`ghcr.io/selfhostr/suckerpot`), update source and signature identity follow it. The checks stay strict: exact repository, `release.yml`, exact tag.
- Network defaults point at `suckerpot-hub.selfhostr.io` and `suckerpot-feeds.selfhostr.io/v1`; the hub keys are unchanged. The product name in these hostnames is visible in DNS and SNI, documented in `docs/network.md`.
- Docs moved from Read the Docs to `suckerpot.selfhostr.io/docs/`, the mock-data demo to `/demo/`; `site/`, the Pages and Sphinx workflows are removed. README screenshots refreshed on mock data.
- Full compose build healthy (20/20), egress-check PASS, CI green on the new repository.

## 2026-11-04 — v0.9.0 (participant hardening)

- Hub feeds turned on in `review` mode with the existing feed key (it matches the key shipped to nodes); the first signed publication verifies from a node through the VPN.
- Participant install: port reachability check (local evidence only), host firewall offered with sudo, DMZ advice; the "14 days" date is gone.
- Security review of participant mode: first pass FAIL (no participant host firewall, a release could lower its own update delay, host reachable through internal bridges, no generic hardening guardrail, wide DNS rule, no DMZ warning); all fixed. Second pass PASS; its two medium findings (transient failures marking releases bad, a too-broad network-recreate trigger) and the low ones fixed as well.
- Checked on this host with a throwaway project: compose recreates a changed network by itself, and refuses with "has active endpoints" when a container of another project is attached; the update path stops with instructions in that case.
- Lint, typecheck, unit tests (Python and vitest), guardrails (742 passed) and web build green.

## 2026-11-06 — v0.10.0 (dependency refresh)

- One coordinated upgrade replaces the 24 open Dependabot pull requests: Python 3.15 and uv 0.13 in every image (Debian trixie), Node 26, react-router 8, ESLint 10, Redis 8.10, TimescaleDB 2.31, gluetun v3.41.3, hub Caddy 2.11.9 and Alpine 3.24, Actions majors pinned by SHA.
- Found and fixed on the way: the TimescaleDB 2.31 concurrent-refresh error in the `migrate` backfill (now retried), the redis-py 8 reply types in ingest, the SQLAlchemy 2.1 types in the api, a timing-dependent api test.
- Lint, typecheck, unit and integration tests (Python and vitest), guardrails, hub integration tests, web build and every image build green; CI green.

## 2026-11-07 - M34 (public network observatory)

- The hub worker can publish `network.json` (schema `selfhostr-network-stats/1`, CC0) on the feed site, once a day and independent of `HUB_FEED_MODE`; off by default (`HUB_OBSERVATORY_ENABLED`). Caddy serves it to one browser origin (`HUB_OBSERVATORY_ORIGIN`), `GET` only. Design: `docs/dev/design/m34.md`.
- Final days are aggregated once from consensus-eligible nodes into `observatory_daily` (migration `h0010`, 400 days, no UPDATE grant). Figures are rounded, published with a delay, coarse (complete ISO weeks, one significant figure, small figures left out) below three eligible nodes, and outcomes are exact only with production consensus thresholds. Bootstrap figures are counted once a week, from Thursday on.
- Security review: first pass FAIL (Sybils could unlock precision, exact outcomes with relaxed thresholds, a daily-moving bootstrap, movable small figures, CVE tags, partial weeks, an UPDATE grant); all fixed. Second pass PASS; its two low findings (sliding rounded totals, a weekly count taken before late batches) fixed as well.
- Lint, full typecheck, hub unit tests and hub integration tests green.

## 2026-11-10: v0.11.0 (audit fixes)

- A review of the whole project produced 17 fixes, released together. The most serious: ingest could silently stop storing events about a week after install (migration `0031`, a savepoint around the retraction, isolated streams, a parked-event stream, and a dashboard banner plus `GET /api/v1/settings/pipeline` that say when the pipeline is stalled).
- Updates and restores no longer destroy a degraded node: health is judged against the node before the update, a rollback restores the database only when the schema moved, `just restore` loads a side database and swaps it, and the Valkey broker starts on a volume written by Redis 8.10.
- Safe defaults: the collaborative network is off unless asked for (installer default no, `NETWORK_ENABLED` unset means off), the GreyNoise quota follows the free tier (7 a day), sign-in can no longer be locked out by anonymous failures, and Settings reports the oldest stored event.
- Honesty and fingerprints: tags that name a family, a CVE or a fraud need specific evidence, and the SSH shell and the service sensors derive their identity per install. The hub counts a takedown vote only against a recheck it handed out (migration `h0011`), and releases only come from commits on main.
- Two optional features were removed: node-side abuse.ch submission and the LLM script explainer. Lookups of a session's events are bounded in time.
- Unit tests, integration tests, guardrails and the new backup-restore and broker jobs green on each pull request.

## 2026-11-11: v0.11.1 (admin SSH helper)

- New host helper `scripts/move-admin-ssh.sh`: one command moves the machine's own SSH daemon off port 22 on Debian and Ubuntu, so the SSH sensor can use port 22 on a VPS. It opens the new port next to the current one, waits for an authenticated login on it and only then closes the old port. A timeout, an interruption or a failure goes back to the port SSH was on.
- The same two-phase move serves a later change of port and `--undo`. Unusual setups are refused before any change. The installer still never edits the SSH configuration.
- `docs/vps.md` leads with the script and keeps the manual steps under "By hand".
- Two security review passes. Tests with stateful shims for both init paths, and a run against a real OpenSSH daemon in a container. A real systemd with socket activation is not covered by an automated test.

## 2026-11-11: v0.11.2 (first install on a small VPS)

- A first install on a rented 2 GB server showed two faults, then a third once it ran.
- Memory: a machine sold as "2 GB" reports about 1.9 GiB and was refused. The bar is now 1.75 GiB, so such a machine gets the default participant setup with the low-memory overlay. Below the bar and above the lite minimum, the installer offers the lite setup. The swap question is really asked in participant mode.
- First start: the `db` healthcheck used the Unix socket, which also answers while the image's temporary init server runs. `backup` then started its first dump too early, failed, and waited an hour, so the install timed out. The healthcheck now probes over TCP, and a failed dump is retried after 30 s, doubled each time up to the hour. An update recreates the `db` container once.
- Joining without a VPN: the node ran but never joined. The installer relies on the hub address shipped with the release, while the direct-mode scope of the egress gate read `.env` only, so the gate stayed closed (`direct_allow_mismatch`). The scope now comes from the same defaults as the network code, in direct mode only; a malformed value gives an empty scope and a closed gate, never a crash. The security review asked for exactly that last point before merge. The feed worker had the same gap (`--feeds` fetched nothing) and got the same rule.
- Why CI missed it: the participant end-to-end job writes the hub address and key into its test `.env`, which a real install never does. Open follow-up: make that job run on defaults only.
- `./scripts/status.sh` now says that a requested join is pending, with the last problem, instead of telling the owner to join again.
- Tests: guardrail and unit tests for all of the above, and every CI job green. Limits, stated plainly: none of these fixes was run on a real small server yet, and direct mode is covered by unit tests only until a real participant node updates to this release. The affected install was finished by hand on v0.11.1 (restart `backup`, then `./scripts/install.sh --repair`).

## 2026-11-12: v0.11.3 (network, reputation and reporting fixes)

- Seven pull requests since v0.11.2, one line each. The details are in `CHANGELOG.md`.
- Dashboard health probe (#122): the final check of `update.sh` and `install.sh` sends a `Host` the API accepts.
- Network batches (#123): a batch the hub already holds shows the item counts the node sent, not zeros.
- Hub volume penalty (#124): paused while too few nodes contribute, so a small network is not penalised every day.
- Campaigns (#125): two campaigns of one actor merge when they share enough source addresses.
- Abuse drafts (#126): a blocked draft says why and what to do, and open drafts are checked again after a settings change.
- Reputation lookups (#127): new addresses are looked up first and known answers are kept (migration `0032`).
- Reconnaissance tags (#128): `service-probe` and `iot-shell-probe` tag common recon that stayed untagged before.
- Not run on a real node yet: everything in this release except the hub volume penalty (#124), which runs on the hub. Until a real node updates, the other changes are covered by tests only.

## 2026-11-12: v0.11.4 (update permissions fix)

- One pull request since v0.11.3 (#131). The details are in `CHANGELOG.md`.
- Found while updating a real source-mode node from v0.11.2 to v0.11.3: `update.sh` ran the checkout and the image build under `umask 077`, so rewritten files became unreadable inside the containers and `migrate` stopped the update. That node was repaired by hand (files made readable, images rebuilt, stack restarted) and runs v0.11.3.
- The update, rollback, installer and `env-migrate.sh` now run git and the build under `umask 022` and make the committed files readable after every checkout, never touching `.env*`, `hub/.env`, `hub/secrets` or `.suckerpot-state`. A node updating from an older release is repaired by the new `env-migrate.sh` it runs after the checkout.
- Tests: guardrail tests under `umask 077` for every path, and every CI job green. Not run on a real node yet.

## 2026-11-12: v0.11.5 (collector stops crawling the public web)

- One pull request since v0.11.4 (#129). The details are in `CHANGELOG.md`.
- Found on a real node: the collector followed every link inside fetched web pages, so one connectivity check typed by an attacker crawled big public sites and filled the Malware page with unknown text.
- Web content (HTML, SVG and XML, CSS, JSON, web JavaScript) now has its own kinds. It is spared (no link following, no hash indicator, left out of lookups, lists, drafts and the network batch) only when the collector reached it as a page asset of other web content and no attacker typed it; anything an attacker typed or a script linked to stays attacker content. Migration `0033`.
- Five security review rounds shaped the final rule: droppers dressed as pages, a quadratic CSS scan, link sources and parent order were all found and fixed, with tests for every case.
- Not run on a real node yet: existing samples are reclassified on their own after the update.

## 2026-11-12: v0.11.6 (flood groups)

- Three pull requests since v0.11.5 (#134, #135, #136). The details are in `CHANGELOG.md`.
- Flood groups (#134, #136): a source that opens many plain connections to one sensor in one UTC hour (20 or more) has them folded into one group row, with the sums kept and the events untouched. A connection that did anything more (a successful login, a command, a download, an HTTP request, 20 or more passwords, a campaign, an indicator, a severe tag, more events than its logins explain) keeps its own row. Every count of sessions now sums connections, so the dashboard numbers do not change; the Attacks list shows a group as one row with a neutral flood chip and a Floods control, and a group page lists the credentials tried. Migration `0034`. Why: on a busy node one RDP spray left one `sessions` row per connection, and that table, never compressed, outgrew the database ceiling within the retention window.
- Three security review rounds shaped it: a demo check that read every event of the hour on each batch (fixed: per folded row, bounded by a statement timeout and a back-off, about 80 ms on a 4.8 M event hour), idle measured against the wall clock while ingest lags (fixed: against stream progress, with late events restored to their own row), and smaller gaps in the restore path.
- Sensor fix (#135): the Docker and Synology sensors reused summary session ids after a restart; they now get random ids.
- After the update the sweep folds the stored history six hours at a time. `docs/retention.md` describes an optional one-time `VACUUM (FULL, ANALYZE) sessions` to give the space back.
- Not run on a real node yet.

## 2026-11-15: v0.11.7 (Proxmox firewall script, latest-release install commands)

- Two pull requests since v0.11.6 (#138, #139). The details are in `CHANGELOG.md`.
- No change to the services or the database. `scripts/host/proxmox-firewall.sh` has not run on a real Proxmox node yet: start with the dry run.
- The install commands in the README and the docs now pick the newest release tag themselves, so release commits no longer edit them.

## 2026-11-18: v0.11.8 (participant batches paused by an expired own address)

- One pull request since v0.11.7 (#141). The details are in `CHANGELOG.md`.
- Found on a real participant node: an attacker command naming the node's address froze the refresh of the learned own address, which expired 72 hours later and held every batch back. Two days were lost before `SELF_ADDRESS` unblocked it.
- No database change and no migration.

## 2026-11-18: v0.11.9 (signature check behind a Tailscale DNS)

- One pull request since v0.11.8 (#143). The details are in `CHANGELOG.md`.
- Found on a real participant node: its DNS is the Tailscale resolver, which a container on the default Docker bridge cannot reach, so cosign never reached Sigstore and every update stopped with exit 9. cosign now runs on the host network.
- A node already caught by it still runs the old check during the step to v0.11.9: update once with `--skip-verify v0.11.9`. Later updates check signatures again.
- No database change and no migration.

## 2026-11-18: v0.11.10 (automatic updates every 6 hours)

- One pull request since v0.11.9 (#145). The details are in `CHANGELOG.md`.
- The automatic update checks every 6 hours instead of once a day. The 48-hour minimum age is unchanged; a release now reaches the nodes about 54 hours after it is published instead of about 70.
- Existing nodes move to the new schedule by themselves on their first run after this update. A failing update is still tried once a day.
- No database change and no migration.

## 2026-11-18: v0.11.11 (hub proxy health check on small VPSs)

- One pull request since v0.11.10 (#147). The details are in `CHANGELOG.md`.
- Found on two new participant nodes on 1-core, 1 GB VPSs: the hub proxy health check took about 20 s against a 3-second timeout, so the install stopped at the start step and never scheduled automatic updates or offered the host firewall. A node installed that way runs, but needs `./scripts/participant.sh auto-update on` and `./scripts/participant.sh firewall install` once.
- No database change and no migration.

## 2026-11-18: v0.11.12 (paced abuse mail, enrolment on slow machines)

- Two pull requests since v0.11.11 (#149, #150). The details are in `CHANGELOG.md`.
- Found on the first automatic run of a real node: the due reports went out about one a second, and the mailbox provider accepted 6 and refused 54. Automatic sends are now at least 3 minutes apart, a 4xx reply pauses them for an hour, and the report is retried later.
- Found on two 1-core micro VPS nodes: the enrolment proof of work ran past the 10-minute challenge. The node now stops in time. The hub difficulty was also lowered from 27 to 24 (hub `.env`, owner decision 2026-11-18).
- No database change and no migration.

## 2026-11-19: v0.11.13 (automatic abuse mail only for fresh reports)

- One pull request since v0.11.12 (#152). The details are in `CHANGELOG.md`.
- Found on the first night of paced sending: a large cloud provider closed a report about 17-day-old activity as "cannot be substantiated". Three quarters of the queue described activity older than a week. Automatic sending now takes only reports whose last activity is less than 7 days old, newest first; a queued one that ages past that is cancelled (`too_old`). Manual sends are unchanged.
- The owner discarded the backlog of old drafts on the home node (owner decision 2026-11-19), so automatic sending restarts from fresh reports.
- A date-dependent ssh sensor test failed on 2026-11-19 (the fake boot date fell on the template's own date); the test now tolerates it.
- No database change and no migration.

## 2026-11-21: v0.12.0 (one product, trap packs, abuse desk replies)

- Six pull requests since v0.11.13 (#154 to #159). The details are in `CHANGELOG.md`.
- A review of the whole product after many small releases. One mission in four parts (Observe, Defend, Report, Share), one vocabulary, one reporting doctrine, and the docs, README, website and agent guidelines aligned on it. Automatic abuse reporting stays: cleaning up attacking machines is the goal (owner decision 2026-11-19).
- Trap packs, phase 1 (M37): new web traps for fresh CVEs become data files instead of code. Three existing rules moved into packs with identical behaviour. Signed distribution to every node is phase 2 (design decisions D1 to D9 in `docs/dev/design/m37.md`).
- Participant installs need no follow-up command, and `status` lists what needs attention with the fix.
- `.env.example` shrank from 305 to about 120 names; local analysis (ATT&CK, campaigns, blocklist, scripts) is on by default.
- Found by reading two days of real abuse desk replies over IMAP: delayed-delivery notices counted as receipts, web-form-only desks kept receiving mail, dead addresses kept being tried, and reports could name shared platforms (video, file and code hosts). All four are fixed; one provider confirmed a takedown ("IP has been blocked") the same night.
- Migration 0035 (abuse recipient flags). The home node is updated first and watched before the release reaches other nodes.

## 2026-11-21: v0.12.1 (blocklist on large databases, signed trap packs, provider name hint)

- Four pull requests since v0.12.0 (#161 to #164). The details are in `CHANGELOG.md`.
- Found while watching the home node after v0.12.0: the blocklist worker had failed every cycle since 2026-11-17, when the database passed about 5 GB. A demo check read the whole 30-day `connect` window seven times per cycle. Fixed with a partial index (migration 0036) and one transaction per step. The live feed backfill had the same kind of unbounded read (5 s, now 0.2 ms).
- Trap packs phase 2 (M37): signed distribution through a protected GitHub environment, the hub relay and ingest, with hot reload in the web sensor. Two security reviews; the first found that ingest wrote the bundle before recording its state and that the sensor forgot its `seq` floor on restart, both fixed. The pack key is not set yet, so nodes keep their bundled packs.
- The reply reader suggests the mail provider name from recent headers, only when several senders agree. The owner set it by hand on the home node the same day.
- Migrations 0036 (blocklist demo index) and 0037 (`trap_state`). New volume `trap-packs`, created by the update.

## 2026-11-21: v0.12.2 (installer display, network health, Podman groundwork)

- Pull requests #166 to #174 since v0.12.1. The details are in `CHANGELOG.md`.
- Found on real participant nodes: a reinstalled node was refused with `pseudonym_taken` (its own earlier install held the name), stopped trying, and `status` still said "Member". Status now shows refused joins and network errors, `join` really clears them, the node retries by itself, and the hub frees the name of a never-batched node that has been silent for two served days. Ghost nodes no longer count in the public member numbers.
- The installer shows a step list with a progress bar and writes the details to `install.log`; plain output is unchanged off a terminal.
- Podman: the engine abstraction and the isolation core (own networks, required host firewall, stack bound to the firewall). The installer still refuses Podman until phase 3.
- The blocklist address aggregate is covered by an index (about 27x faster on the home node's data).
- Lesson: four parallel test runs on the 4-CPU host that also runs the home node and the hub pushed the load to ~20 and made the node's database cycles time out. Heavy test runs now go one at a time.
- Migrations 0038 (node) and h0013 (hub). The hub needs `hub-migrate` and the new API for the network changes.

## 2026-11-22: v0.13.0 (two-question installer, Podman experimental)

- Pull requests #176 to #180 since v0.12.2. The details are in `CHANGELOG.md`.
- The installer asks at most two questions (install type, participant consent). A missing Docker is offered from Docker's own package repository with a pinned key, never piped to a shell and never unattended. Scripted runs (`--yes`, `--full`, `--participant`) behave as before.
- Podman 5.4+ (rootful) is supported as experimental: own isolated networks, required host firewall, stack bound to the firewall, boot unit, update, rollback, status and participant tools. Requested by a participant who runs VPSs on RHEL/Fedora. Every PR now runs a real Podman participant install in CI (`podman` job, informational for now).
- Found by the new Podman CI job before release: on a fresh Podman host the installer read a version banner as the data folder and stopped silently at step 1. Fixed, and any unplanned failure now names the command and line.
- Several security reviews per phase (firewall lifetime, socket group, Docker key pinning, re-exec under `sg`).
- No database migration.

## 2026-11-22: v0.14.0 (better abuse reports: digests, X-ARF v4, effect measure, form queue)

- Pull requests #182 to #185 since v0.13.0 (design M38). The details are in `CHANGELOG.md`.
- One daily digest per recipient instead of one mail per draft, with X-ARF v4 JSON per source (schema-validated before sending, no fallback). The identity guard now decodes base64 inside JSON.
- The Results page measures whether reported sources stop more often than matched unreported ones (day 7 and day 30), and shows no number below 30 pairs.
- Desks that only take a web form get a weekly copy kit and a "Submitted" button; a reviewed, data-only directory of abuse forms ships with releases (empty at first).
- Several security review rounds per phase. Found before release: the identity guard's new pseudonym term made every node refuse its own pseudonym (caught by the participant e2e), a digest could stay frozen and block a provider forever, and the directory suggestion text could carry a ticket id from a reply link.
- Migrations 0039 to 0041. The home node is updated first and its first digest is watched before other nodes get the release.

## 2026-11-22: v0.14.1 (superseded drafts, Podman CI on release commits)

- One pull request since v0.14.0 (#187). The details are in `CHANGELOG.md`.
- Seen on the home node right after v0.14.0: a legacy draft merged into a digest kept a pending automatic send; the sender then failed it as `not_ready` (no mail left). Pending sends of superseded drafts are now cancelled as `superseded` in the same transaction.
- The `podman` CI job failed on the v0.14.0 release commit because it asked for images the Release workflow had not published yet. It now uses the newest tag whose images exist.
- No database change and no migration.

## 2026-11-24: v0.14.2 (auto-update after a release burst, web forms)

- Five pull requests since v0.14.1 (#189 to #193). The details are in `CHANGELOG.md`.
- Found in the field: participant nodes stayed on v0.11.9 for days. After a burst of six releases in 36 h, every nightly run saw a newest tag under its 48 h minimum age and stopped. Auto-update now falls back to the newest release that is old enough.
- Found in the first digest replies: one desk that accepts mail but suggests its form was marked form only and stopped getting mail, and one desk that refuses mail was missed when its reply wrapped a key phrase. Replies are now read as "form only", "form preferred" (mail keeps going, the form shows as a hint) or neither.
- The shared directory of abuse forms lists 11 providers. Waiting form reports show on the Today page and in the weekly report.
- A digest test depended on the time of day (it failed after about 21:00 UTC); it now runs on a fixed clock.
- Migration 0042 (`abuse_recipients.form_preferred`).

## 2026-11-25: v0.15.0 (dashboard redesign, nine languages)

- One pull request since v0.14.2 (#196). The details are in `CHANGELOG.md`.
- The web dashboard is reworked: lighter first load (charts load only on pages that draw them), a cheaper live map, fluid page width, a collapsible sidebar with three sections and one entry per page group, and in-page tabs. Today, Live and Overview are one single-screen page. Alerts moved into Settings; old URLs redirect.
- Duplicate content is merged and low-value charts are removed or replaced. Attacks gets a shared filter bar kept in the URL. One scroll model with sticky column headers, one type scale and control heights, motion that respects reduced motion, and contextual help on every page.
- The UI is in nine languages (en, fr, de, es, it, pt, pt-BR, ru, zh-Hans) with i18next and ICU messages. Text produced by the API and abuse report output stay in English.
- Only `web/` and its docs change. No API change, no database change and no migration.

## 2026-11-26: v0.15.1 (one-command install, node menu)

- One pull request since v0.15.0 (#198). The details are in `CHANGELOG.md`.
- `get.sh` installs a node without git, from a node bundle that the release workflow builds, signs in the release manifest and attaches to the release. This is the first release that carries the bundle.
- `./suckerpot.sh` is one menu and one command set for a node: install, status, edit (name, country, sensors, VPN, auto-update, firewall), update, ports, logs, repair, leave or join, remove. Notices at the top say what is missing.
- The participant installer asks its questions first (consent, node name, country checked against a local GeoIP database only), then runs alone with a progress bar and a log.
- The ingest image gets `python -m ingest.network.cli update`, used by `participant.sh set-name` and `set-country`. No API change, no database change and no migration.

## 2026-12-07: v0.16.4 (field report from production: RDAP NIR redirects, hub-db log noise, held feeds)

- One pull request since v0.16.3 (#234). The details are in `CHANGELOG.md`.
- Hub RDAP follows the APNIC redirects to its national registries, each hop still checked.
- `hub-db` with a `pg_hba.conf`: the example admits the TCP health check, which stays on TCP (#117); existing standby hubs add one line and reload.
- Hub `feeds status` and `status` warn when batches have waited more than 48 h for review; README notes on Tailscale and the single-file `pg_hba.conf` mount.
- Ingest logs the signal before a clean exit.
- No schema migration.

## 2026-11-29: v0.16.3 (migration feedback: hub VPN, restore on a fresh host, Proxmox, intel timeout)

- Five pull requests since v0.16.2 (#218 to #222). The details are in `CHANGELOG.md`.
- Found while moving the production node to separate VMs: a hub behind a node's public IP now has its own VPN egress and fails closed without it; restore works on a fresh host; scripts read `.env` without `just`; `update.sh --images` switches a source install to the signed images; Proxmox `--deny-from` and core admin port 22.
- The intel candidate query no longer times out on busy nodes; legacy bloom indexes are rebuilt in the background after a TimescaleDB update.
- Code review follow-ups: hubproxy allow-list limits, trap packs across feed sites, event dedup after a retried XADD.
- No schema migration.

## 2026-11-29: v0.16.2 (TimescaleDB extension update)

- One pull request since v0.16.1 (#216). The details are in `CHANGELOG.md`.
- Found while moving the node to a split core: the database kept the TimescaleDB extension at the version it was created with, so its dump could not be restored on a fresh host. migrate now updates the extension, and restore-db.sh restores dumps made with an older version.
- No schema migration.

## 2026-11-28: v0.16.1 (split node and hub fallback follow-ups)

- Three pull requests since v0.16.0 (#212, #213, #214). The details are in `CHANGELOG.md`.
- Split node: each host verifies and pulls only its own images and refuses an unverified project image; egress-check and the Proxmox firewall know the roles (strict policies, every address of the other VM); the core's verified trap packs can be carried to the sensors host.
- Hub fallback: the node keeps its epoch fence across restarts, bound to the key that signed it, with an owner reset command; status and dashboard show the hub in use; `hub-admin node list --versions`.
- Form queue: Today counts providers like the queue cards, a reply to a kit counts for every report submitted in it, help text in every locale.
- All three went through a security review before merge.
- Migrations: 0043 (`network_hub_epochs`) and 0044 (`abuse_reports.form_kit`) on the node.

## 2026-11-28: v0.16.0 (split node, hub fallback, form fill helper)

- Five pull requests since v0.15.2 (#205, #206, #209, #210, and this release). The details are in `CHANGELOG.md`.
- A node can run on two hosts (M39): a sensors host in a DMZ and a core on the LAN, joined by a WireGuard tunnel, with TLS and a pinned certificate between them. One host stays the default and is unchanged.
- The network can have a warm standby hub run by a second operator (M40), with its own keys, a streaming replica and a manual promotion. Nodes follow the active hub on their own. Nodes now report their release to the hub.
- The form queue has one card per provider and a browser fill helper that never submits.
- A receipt acknowledgement is no longer classified as resolved; `verify-release.sh` explains a tag missing locally.
- Both milestones went through a security review before merge.
- Migrations: `h0014` on the hub (`hub_epoch`, `nodes.software`). None on the node.

## 2026-11-26: v0.15.2 (slow nodes, member expiry, countries from two members)

- Three pull requests since v0.15.1 (#200, #201, #204). The details are in `CHANGELOG.md`.
- Slow nodes (1 vCPU / 1 GB): service restarts run in their own session and wait for health instead of `compose up --wait`, Ctrl-C never leaves a half-restarted stack, a cut-off update is easy to finish, and `status.sh` shows the version the containers run.
- The hub's member life cycle is one path: member, dormant (left out of the counts), gone (deleted like a leave). `hub-admin node list` / `node expire` let the operator remove dead members at once, and a node whose membership expired enrols again by itself with the same key and name.
- A member's country is shown from two members instead of three. Nodes on v0.15.1 or older refuse a network summary with a two-member country, so the hub runs this release only once the nodes do.
- `.gitleaksignore` lists two example addresses in an old test fixture of the `dev` branch, which CI scans with every branch.
- No migration.
