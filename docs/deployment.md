# Deploy SuckerPot to the internet

This page is the checklist for putting SuckerPot on the internet. Follow the steps in order. Do not skip the firewall, the snapshot or the verification.

Read [Getting started](getting-started.md) first, and the [Security](SECURITY.md) page for the threat model.

```{admonition} Build status
:class: note

All twelve sensors are in `docker-compose.yml`: the SSH, Telnet, ADB, web, Docker API, Redis, MySQL, MSSQL, RDP, SMB, SIP and Synology sensors. The web and Synology sensors are still under security review. The seven M9 sensors and the Synology sensor (M20) are new: check them before you forward their ports. The dashboard has a login (M8). Keep it behind the tunnel and the upstream filter described below anyway: login is one layer, not the only one.
```

## Principles

- **Only the sensor ports face the internet.** Every other port stays private.
- **The dashboard is reached through a reverse tunnel.** The tunnel (for example cloudflared) connects from a machine you control to the dashboard port. The dashboard port is never open to everyone.
- **The host's own admin SSH runs on a port that no sensor uses.** It is never exposed to the internet.
- **Filters work upstream of the host.** Docker publishes ports in its own firewall rules, so a host `INPUT` rule does not protect a published port. Filter at the router or hypervisor, or in the `DOCKER-USER` chain. On Proxmox VE, `scripts/host/proxmox-firewall.sh` writes the hypervisor rules for you (see [Proxmox firewall](#proxmox-firewall)).
- **Containers must not reach the host or the LAN.** The host firewall below enforces that.
- **A broken setup must fail closed.** Test the rules before you open the router.

## Go-live checklist

Do these in order. Tick each item only after you have checked it.

1. [ ] The host is a dedicated VM or machine (see the warning in [Getting started](getting-started.md)), with Docker and the Compose plugin up to date.
2. [ ] Generate fresh secrets (see [Secrets](#secrets)), the dashboard `SESSION_SECRET` and the [admin password hash](#dashboard-login) included. No `change-me` is left in `.env`.
3. [ ] Log out of any AI coding assistant, IDE sync and cloud CLI on the host. Revoke or rotate any git or API token that was used on the host. Check that no key sits in a file that other users can read.
4. [ ] Move the host's admin SSH to a port that no sensor or dashboard uses. Allow it only from your management network.
5. [ ] Run the [port guard](#port-guard) (`just ports`).
6. [ ] Install and verify the [host firewall](#host-firewall). If you use the VPN, set up [anonymous egress](#anonymous-egress-vpn) and run `just egress-check`.
7. [ ] If the VM runs on Proxmox VE, apply and verify the [Proxmox firewall](#proxmox-firewall) from the node. It stops the VM from reaching your LAN with a filter that a compromised VM cannot switch off, and keeps the admin SSH and dashboard ports private. On any other hypervisor, filter at the router instead.
8. [ ] Set [`DASHBOARD_BIND`](#dashboard-bind-and-upstream-filtering) and filter the dashboard port upstream.
9. [ ] Set [`API_ALLOWED_ORIGINS`](#behind-a-tls-terminating-tunnel) if the tunnel terminates TLS.
10. [ ] If you will turn on `FEEDS_ENABLED`, set `AUTH_TRUSTED_PROXIES` to the tunnel's address first. Without it every feed client looks like the tunnel, so the rate limits and the failure lockout are shared by everyone (see [Defend](defend.md)).
11. [ ] Set [`INDICATORS_IGNORE`](configuration.md) to your public IP (or CIDR block) and the host names you answer to, so your own addresses are never recorded as attack infrastructure. `API_ALLOWED_HOSTS` and `API_ALLOWED_ORIGINS` are added automatically.
12. [ ] Keep `API_ENABLE_DOCS=false`.
13. [ ] Start the stack and check it: `just up`, then `docker compose ps`. Run `just ssh-test`.
14. [ ] Take a [snapshot](#snapshot).
15. [ ] [Forward the ports](#forward-the-ports).
16. [ ] [Verify from outside](#verify-from-outside).

## Secrets

Every secret must be at least 24 characters long, and no two may be equal. The stack refuses to start otherwise, and names the variable (never its value).

Generate each one separately:

```bash
openssl rand -base64 32
```

| Secret | Purpose |
| --- | --- |
| `POSTGRES_PASSWORD` | Database owner. Schema changes only. |
| `POSTGRES_INGEST_PASSWORD` | Role `suckerpot_ingest` |
| `POSTGRES_API_PASSWORD` | Role `suckerpot_api` (read-only) |
| `REDIS_PASSWORD` | Redis `admin` user (operators only) |
| `REDIS_HEALTH_PASSWORD` | Redis `health` user |
| `REDIS_INGEST_PASSWORD` | Redis `ingest` user |
| `REDIS_SENSOR_SSH_PASSWORD` | Redis `sensor-ssh` user |
| `REDIS_SENSOR_RDP_PASSWORD` | Redis `sensor-rdp` user |
| `REDIS_SENSOR_TELNET_PASSWORD` | Redis `sensor-telnet` user |
| `REDIS_SENSOR_WEB_PASSWORD` | Redis `sensor-web` user |
| `REDIS_SENSOR_REDIS_PASSWORD` | Redis `sensor-redis` user |
| `REDIS_SENSOR_DOCKER_PASSWORD` | Redis `sensor-docker` user |
| `REDIS_SENSOR_MYSQL_PASSWORD` | Redis `sensor-mysql` user |
| `REDIS_SENSOR_MSSQL_PASSWORD` | Redis `sensor-mssql` user |
| `REDIS_SENSOR_ADB_PASSWORD` | Redis `sensor-adb` user |
| `REDIS_SENSOR_SMB_PASSWORD` | Redis `sensor-smb` user |
| `REDIS_SENSOR_SIP_PASSWORD` | Redis `sensor-sip` user |
| `REDIS_SENSOR_SYNOLOGY_PASSWORD` | Redis `sensor-synology` user |
| `REDIS_DEMO_PASSWORD` | Redis `demo` user |

Keep `.env` readable by the owner only (`chmod 600 .env`). Never commit it. `SUCKERPOT_ALLOW_DEFAULT_SECRETS=1` turns the checks off. It exists for CI only. Never set it on a real host.

### Rotating secrets

Rotate every secret before the first exposure, after any suspected leak, and from time to time. Passwords are read at container start, so each change needs a restart. Take a [snapshot](#snapshot) or a database dump first.

**Redis passwords** (`REDIS_*`):

1. Edit the values in `.env`.
2. Recreate everything that talks to Redis. Redis rewrites its ACL file on every start.

   ```bash
   docker compose up -d --force-recreate redis ingest sensor-ssh sensor-telnet sensor-adb sensor-web sensor-docker sensor-redis sensor-mysql sensor-mssql sensor-rdp sensor-smb sensor-sip sensor-synology
   ```

   Leave out any sensor you do not run. Events published while Redis restarts are dropped and counted, never buffered without limit.

**Ingest and API database passwords** (`POSTGRES_INGEST_PASSWORD`, `POSTGRES_API_PASSWORD`):

1. Edit the values in `.env`.
2. Run the migration step. It sets both role passwords on every run, from the environment, as SCRAM verifiers, so the clear text never reaches the database logs.

   ```bash
   docker compose run --rm migrate
   ```

3. Recreate the services that use the roles:

   ```bash
   docker compose up -d --force-recreate ingest api
   ```

**Database owner password** (`POSTGRES_PASSWORD`). This one is different: the database container only reads the variable when it first creates the data directory, so editing `.env` does not change the password inside the database. Change it in the database first, then in `.env`:

1. Open a `psql` shell as the owner and set the new password. `\password` hashes it on the client, so it is not written to the logs or to the shell history.

   ```bash
   just psql
   ```

   ```text
   suckerpot=# \password suckerpot
   ```

   Use the owner name from `POSTGRES_USER` if you changed it.
2. Put the same value in `.env` as `POSTGRES_PASSWORD`.
3. Check that the migration step still works: `docker compose run --rm migrate`.

If you edit `.env` first, `migrate` cannot log in and the stack will not start. Fix it by running `\password` with the old value in place.

## Dashboard login

The dashboard has one admin account. Set it up before the first start:

1. Make the password hash. It prompts twice without echo:

   ```bash
   docker compose run --rm api python -m api.hashpw
   ```

2. Put the result in `.env` in **single quotes**, because it contains `$`: `ADMIN_PASSWORD_HASH='$argon2id$...'`. Set `ADMIN_USERNAME` if you do not want `admin`.
3. Set `SESSION_SECRET` to at least 32 random bytes: `openssl rand -base64 48`.
4. Start the stack. `just up` (and `docker compose up`) refuse to start at all while `ADMIN_PASSWORD_HASH` or `SESSION_SECRET` is missing from `.env`, and the API refuses a weak hash or secret.

To change the password, make a new hash and put it in `.env`, then run `docker compose up -d api`. Changing the hash signs every session out. Rotating `SESSION_SECRET` does the same, and so does every restart of the API: the signing key includes a random value created at each start, so you sign in again after each restart. The login is limited to 5 attempts per address and 30 in total per minute, and only one password check runs at a time. The API must run as a single worker (the default).

Set `API_ALLOWED_HOSTS` (or `API_ALLOWED_ORIGINS`) to the host name you publish. With both empty the API accepts any `Host` header and logs a warning.

`API_AUTH_DISABLED=true` turns authentication off, but only together with `SUCKERPOT_DEMO=1`, and only the test overlay `docker-compose.ci.yml` (`just up-test`) sets both. The normal `docker-compose.yml` does not. Never run the test overlay on a host that other people can reach.

See [API](api.md#authentication) for the cookie and CSRF details.

## Port guard

`scripts/check-ports.sh` (`just ports`) refuses a port layout that would expose the wrong thing. It runs automatically before `just up` and `just config`, and in CI. It fails when:

- `DASHBOARD_PORT` is 22, 23, 80, 443 or 3389;
- two of `DASHBOARD_PORT` and the `*_HOST_PORT` variables are equal;
- one of them equals `ADMIN_SSH_PORT`, the optional variable in `.env` that holds the port of the host's own admin SSH daemon;
- a value is not a number between 1 and 65535.

The dashboard port must never be a sensor port. The script refuses the five classic service ports listed above. It also compares the dashboard port with every `*_HOST_PORT`, defaults included, and fails on a clash. Keep the dashboard on a port that no sensor uses. The default, 8443, is safe.

Set `ADMIN_SSH_PORT` in `.env`. It is used only by this script. If you start the stack with plain `docker compose up`, run `just ports` yourself first.

## Host firewall

Docker's network settings remove the containers' route to the internet, but they do not stop a compromised container from opening connections to the host itself (for example its admin SSH port) or to other machines on your LAN. The nftables table `inet suckerpot_host` closes that gap. The full reference, with every rule, is `scripts/host/README.md`.

There are two templates, with no address from any real network. They match Docker networks by interface name, not by address, so they do not depend on the address pools Docker picks.

| Template | For | Values to set |
| --- | --- | --- |
| `scripts/host/firewall.nft` | A full install (dashboard, optional VPN) | Admin SSH port, dashboard port, WireGuard endpoint |
| `scripts/host/firewall-participant.nft` | A participant node (no dashboard, no VPN) | Admin SSH port only |

### Render and install it

```bash
# Full install (add --vpn-endpoint <VPN_WG_ENDPOINT_IP>:<VPN_WG_ENDPOINT_PORT> with the egress profile):
scripts/host/render-firewall.sh --full --admin-ssh-port <port> --dashboard-port <DASHBOARD_PORT> --out ~/suckerpot-firewall.nft
# Participant node:
scripts/host/render-firewall.sh --participant --admin-ssh-port <port> --out ~/suckerpot-firewall.nft

scripts/host/install-firewall.sh ~/suckerpot-firewall.nft
```

`render-firewall.sh` needs no root and changes nothing: it fills in the values, reads the resolvers hubproxy's DNS goes to, and writes the file with mode 0600. It refuses (exit 2) when a host bridge that is not Docker's matches the rules' `br-*` or `sp-*` wildcard (a VM or LAN bridge called `br-lan`, say): the drops would hit it, and an admin SSH that arrives through it would be locked out. Rename the bridge, or pass `--allow-bridge NAME` when you are sure. `install-firewall.sh` runs itself through `sudo`, copies the file to a root-owned temporary file next to `/etc/suckerpot-firewall.nft`, refuses the copy if it holds a placeholder or `nft -c` refuses it, renames it into place, installs the dedicated `suckerpot-firewall.service` unit, loads it and checks that the table is there. Keep the rendered file out of git: it holds your admin port.

```{warning}
Do **not** use the stock `nftables` service for this. On Debian and Ubuntu, `/etc/nftables.conf` starts with `flush ruleset`. Starting that service on a running host wipes Docker's own rules (NAT and published ports) until Docker restarts. The dedicated unit only touches its own table, so it never does that.
```

### What each rule does

| Rule | Effect |
| --- | --- |
| `input`, from `sp-ingress` and `sp-dashboard` | Containers on the sensor network and the dashboard network can send the host nothing but replies (new, invalid and untracked packets are dropped). |
| `input`, from the internal networks (`sp-s-*`, `sp-backend`, `sp-tools`, `sp-egress`, `sp-samples`, `sp-hubproxy`) | Nor can these. On Docker Engine 28 or later the host has no address on these bridges at all (see below); the rule covers older engines. |
| `input`, from `docker0`, `br-*` and `sp-*`, to the admin SSH port (and, in full mode, the dashboard port) | No container on any Docker network can reach them. |
| `forward`, from `sp-ingress` and `sp-dashboard` | Everything that is not a reply is dropped: no LAN scanning, no outbound traffic, not even a one-way SYN or UDP packet, no traffic between sensors. Replies to inbound connections still go out. |
| `input`, from `sp-vpn` | The `vpn` container can send the host nothing but replies. |
| `forward`, from `sp-vpn` | The only new connection allowed is UDP to the WireGuard endpoint. Everything else is dropped, so the kill switch holds even if the container's own firewall fails. A participant without a VPN allows nothing but replies. |
| `forward`, from `sp-hubgate` (participant mode) | `hubproxy` may open TCP 443 to public unicast addresses and UDP 53 to the host's upstream resolvers (`HUBGATE_DNS`), nothing else: private, CGNAT, loopback, link-local, multicast and documentation ranges are dropped, and so is anything else whatever its connection state. |
| `forward`, IPv6 from `sp-*` | Dropped. The networks have no IPv6. |
| `forward`, internal bridges (`sp-s-*`, `sp-backend`, `sp-hubproxy`, ...) | No rule but the IPv6 drop: a sensor and Redis, ingest and the database, ingest and hubproxy talk across these bridges, and Docker keeps them internal. |

Nothing here affects traffic from the internet to the published sensor ports, or your own admin SSH from the LAN. Loopback and established connections are always accepted. Docker's own rules are left alone: the table only adds drops, at a priority ahead of Docker's chains.

**Why DNS from `sp-hubgate` is allowed, and only that far.** Docker's embedded resolver forwards each query of `hubproxy` from the container's own network namespace, so the query crosses `sp-hubgate` towards the upstream servers Docker read from the host (`/etc/resolv.conf`, or `/run/systemd/resolve/resolv.conf` behind the systemd-resolved stub `127.0.0.53`). A loopback upstream is queried from the host's namespace instead and needs no rule. The renderer lists exactly those upstream servers; pass `--dns IP` if `/etc/docker/daemon.json` sets its own. Render and install again when your resolvers change: a stale list fails safe (the node cannot resolve the hub and stays idle).

**Isolated gateways need Docker Engine 28 or later.** Every internal network sets `com.docker.network.bridge.gateway_mode_ipv4: isolated`, so the host keeps no address on the bridge and a compromised container there has no host address to connect to. On an older engine this isolation does not apply, and only the host firewall protects the host. Upgrade Docker.

**Existing installs.** The networks' bridge names and options changed, and Docker cannot change them on a network that already exists. Run `docker compose down`, then `just up`: the networks are created again, and the data volumes (external) are kept.

### Verify

1. After starting the stack, list the table. Counters on the `drop` rules stay at 0 in normal operation.

   ```bash
   sudo nft list table inet suckerpot_host
   ```

   An error means the firewall is not active. Check this after every reboot.
2. From inside a sensor, a new connection to the host must fail. Replace the placeholders: the gateway is the `.1` address of the `sp-ingress` subnet.

   ```bash
   docker run --rm --network container:<sensor-container> busybox nc -w2 -zv <gateway> <admin-ssh-port>
   ```

   It must time out, and the `input` drop counter must go up.
3. From the internet, or from another machine, the sensor ports must still answer.
4. The host listens on each sensor port for IPv4 only. `ss -tlnp | grep ':22 '` shows `0.0.0.0:22` and no `[::]:22`.
5. The internal bridges have no host address: `ip -4 addr show sp-backend` prints no `inet` line.

### Roll back

```bash
scripts/host/install-firewall.sh --uninstall
```

or, for the running session only, `sudo nft delete table inet suckerpot_host`.

Without the table, a compromised sensor can reach the host's admin SSH port. Do not forward ports while it is off.

## Proxmox firewall

If the VM runs on Proxmox VE, add the hypervisor layer. The nftables table runs inside the VM; the Proxmox firewall sits outside it, so a fully compromised VM cannot turn it off. `scripts/host/proxmox-firewall.sh` manages the VM's own firewall file, `/etc/pve/firewall/<vmid>.fw`. Run it as root **on the Proxmox node**. The full reference is in `scripts/host/README.md`.

```bash
# Dry run (the default): prints the generated file and its difference, changes nothing.
scripts/host/proxmox-firewall.sh --vmid 210 --gateway 192.0.2.1 \
  --admin-port <the port you chose with scripts/move-admin-ssh.sh> --admin-from 198.51.100.0/24 \
  --private-port 8443 --private-from 192.0.2.50

# The same command with --apply added writes it. Go back one step with:
scripts/host/proxmox-firewall.sh --undo --vmid 210
```

In this example, `210` is the VM, `192.0.2.1` is the LAN gateway (the VM's DNS), `198.51.100.0/24` is the network you SSH from, `192.0.2.50` is the host of your reverse tunnel (for example a cloudflared VM) and `8443` is the dashboard port. Repeat `--private-port` for another private port (the hub's is `<HUB_HTTP_PORT>`), `--private-from` for another tunnel host, `--allow-out` for another LAN host the VM must reach on every port, and `--dns` for another resolver the VM uses (DNS only; IPv4 or IPv6, such as the box's IPv6 link-local or ULA resolver). Check what the VM resolves through with `resolvectl dns` on the VM. `--private-from-admin` lets the admin network reach the private ports too. `--gateway-all` opens every port of the gateway instead of its DNS only. `--vm-addr` (see below) limits the source addresses of the VM. Required: `--vmid`, `--gateway`, `--admin-port` (no default) and `--admin-from`.

Proxmox evaluates the rules top to bottom and the first match wins. The file the script writes:

| Order | Rule | Effect |
| --- | --- | --- |
| Options | `enable: 1`, `policy_in: ACCEPT`, `policy_out: ACCEPT`, `macfilter: 1` | The sensors must accept the internet on many ports, so the input policy stays open. |
| 1 | `OUT DROP -p udp -dport 68` and `-dport 546` | No rogue DHCP server: the VM is a DHCP client, and a server's replies go to these ports. |
| 2 | `OUT ACCEPT -dest <gateway>` for `-p udp -dport 53` and `-p tcp -dport 53` (every port with `--gateway-all`), then the same two per `--dns`, then `OUT ACCEPT -dest <host>` per `--allow-out` | The VM reaches the gateway for DNS only: the router's admin page and UPnP stay out of reach. Routing through the gateway is not affected. A resolver other than the gateway needs `--dns`. |
| 3 | `OUT DROP` to the private ranges: the three RFC 1918 ranges (10/8, 172.16/12, 192.168/16), `100.64.0.0/10` (CGNAT), `169.254.0.0/16` (link-local) and `fc00::/7` (IPv6 unique local) | The VM cannot start a connection to your LAN. Replies to connections that came in still pass. |
| 4 | `OUT DROP -dest fe80::/10 -p tcp` and `-p udp` | Every IPv6 host of the LAN answers `ping -6 ff02::1`, and the Proxmox node's SSH and web UI listen on their link-local address: without this, a compromised VM could find them and connect. ICMPv6 is not dropped: IPv6 neighbour discovery is ICMPv6, and Proxmox accepts it before any rule here. |
| 5 | `IN ACCEPT -source <admin CIDR> -p tcp -dport <admin port>`, then `IN DROP -p tcp -dport <admin port>` | The admin SSH answers your management network only. |
| 6 | For each `--private-port`: `IN ACCEPT -source <tunnel host>`, then `IN DROP -p tcp -dport <port>` | The dashboard (and a hub port) answer the tunnel host only. This is the [upstream filter](#dashboard-bind-and-upstream-filtering) for the dashboard. |

**Split node.** For a node [split across two hosts](#split-across-two-hosts), run it once per VM with `--role`, and list **every** address of the other VM (IPv4 and IPv6) with `--link-peer`, repeated: the split rules know only the addresses listed. Both roles add the options `dhcp: 1` and `ndp: 1`, so the drop policies below keep DHCP and IPv6 neighbour discovery working.

- `--role sensors --link-peer <core> ... --vm-addr <sensors VM> ...` (`--vm-addr` is required, so the sensors VM cannot send from an address the core's rules do not know). It accepts UDP to each core address on the WireGuard port (51820, `--link-port N` for another) and then drops everything else to them, before the private-range drops. Outbound is strict by default: `policy_out: DROP`, with DNS to the gateway and `--dns`, NTP (UDP 123, to the gateway and to the internet), HTTPS (TCP 443: images, git, Sigstore, OS updates) and HTTP (TCP 80: package mirrors) to public addresses, which is what `just update` and the operating system need. Everything else new from the VM is dropped; answers to the connections attackers open still pass. A compromised sensors VM can still reach any public host on those three ports: this layer narrows its way out, it does not close it. `--open-out` keeps `policy_out: ACCEPT` (with a warning), for an agent that needs another port.
- `--role core --link-peer <sensors VM> ...` sets `policy_in: DROP`: only the admin port, the `--private-port` ports from their sources, and WireGuard from the listed sensors VM addresses reach the core. Put the dashboard port in `--private-port` if you reach it through the core's address. It also drops every connection the core would open to those addresses, and drops anything else from them before the admin and private-port accepts, so they reach neither the admin SSH nor a private port even when `--admin-from` covers them. Tunnel replies are established traffic, which Proxmox accepts before these rules, so the sensors host must start the tunnel (`Endpoint` and `PersistentKeepalive` on its side). The core answers ping (ICMP echo, ICMPv6 for an IPv6 source) from `--admin-from` and from each `--allow-ping-from ADDR` (repeat it), never from the sensors VM; ICMP errors that belong to a connection are related traffic and IPv6 neighbour discovery is the `ndp` option, so nothing else is needed. A core runs no sensor, so its admin SSH may stay on port 22: a sensor port as `--admin-port` is refused for the other roles only.
- `--deny-from ADDR` (address or CIDR, IPv4 or IPv6, repeat it; any role) drops everything from that host before the first accept, so it reaches nothing on the VM even when `--admin-from` covers it. Use it on the core for a LAN host that must never reach it, such as the hub VM. It is refused when it covers `--admin-from`, a `--private-from`, a `--link-peer` or an `--allow-ping-from`.

Without `--role` (or with `--role all`) the file is the same as before. Moving an existing VM to a role changes its options (`policy_in` or `policy_out`), which the script cannot tell from an option you set yourself: the dry run lists them and `--apply` asks for `--replace` (the backup keeps the old file).

**Source addresses.** With `--vm-addr ADDR` (repeat it for each address), the file lists the addresses in `[IPSET ipfilter-net0]` (`--vm-nic` picks another NIC): a set with that name filters the NIC, so the VM can only send from them. An address is IPv4 or IPv6, or a CIDR no broader than a `/24` (IPv4) or a `/64` (IPv6); a VM that rotates temporary IPv6 addresses needs its `/64`. The script does not write the `ipfilter: 1` option: it would give every NIC an empty set, which drops all of that NIC's IPv4 traffic, so a NIC that later gets `firewall=1` would lose its traffic. List **every** address the VM uses on that NIC, IPv6 included: any other address loses its traffic, and a wrong list cuts the VM off. The NIC must exist, or the script refuses to apply it.

How it stays safe:

- **A dry run changes nothing.** `--apply` pushes the current file on a stack of backups in `/root/suckerpot-firewall-backups/<vmid>-<UTC timestamp>.fw` (mode 0600), checks the copy, writes the new file atomically, runs `pve-firewall compile` and puts the backup back if that fails (a failed apply leaves no backup). If `/etc/pve` is read-only (a cluster without quorum), it says so and changes nothing. `--undo` goes back one step per call: it restores the most recent backup with the same check, then takes it off the stack.
- **It refuses to drop your own rules.** If the current file holds a rule, option or section the script did not generate, the diff lists it and `--apply` refuses (exit 4) unless you pass `--replace`, which drops them (the backup keeps them). Its own rules carry a `# SuckerPot:` comment and are replaced freely.
- **It warns about wide values.** An `--admin-from` or `--private-from` broader than a `/16` (IPv4) or `/48` (IPv6), and an `--allow-out` that covers a whole private range (which would cancel its drop), are accepted with a warning.
- **It never changes the datacenter or node firewall.** It checks them and warns. If the datacenter firewall is disabled, the VM's rules do nothing until you enable it. Enabling it applies the datacenter `policy_in` (`DROP` by default) to the node itself: unless rules allow the web UI (8006/tcp) and SSH from your management network, you can lose access to the node, so read the warning first and keep the console at hand.
- **The VM's NIC needs `firewall=1`.** The script checks `qm config` and prints the exact `qm set` command if a NIC lacks it. It only runs it with `--apply --set-nic-firewall` (a running VM's NIC reconnects briefly).

Exit codes: 0 done (or the dry run worked), 2 bad arguments, 3 not a Proxmox node or a tool is missing, 4 refused, 5 the change failed (a failed check is rolled back; a read-only `/etc/pve` or a bad backup changes nothing).

Keep the Proxmox console open the first time. A wrong `--admin-from` cuts your SSH to the VM, and `--undo` on the node brings it back. `--admin-from` must be the address the VM sees as the source of your SSH connection.

What it does not cover:

- **The router or ISP box.** Forward only the sensor ports there.
- **The nftables table inside the VM.** Keep it: the Proxmox firewall cannot see a container reaching the VM's own admin SSH port, or one container reaching another.
- **A LAN reachable over global IPv6.** Proxmox matches address ranges, and the script cannot know your global prefix, so it drops `fc00::/7` and link-local only. Turn IPv6 off on the VM's network, filter it at the router, or add an `OUT DROP` rule for your prefix by hand (the script lists such a rule as foreign on the next run and needs `--replace`, which drops it).
- **IPv6 discovery.** ICMPv6 to link-local addresses stays open, so a compromised VM can still find the IPv6 hosts of the LAN with a ping. It cannot open a TCP or UDP connection to them.
- **Attacks on the LAN's layer 2.** ARP spoofing of the gateway, rogue router advertisements and MAC flooding are not handled by this file (`macfilter` only checks the VM's own source MAC address, and the file adds no ARP rules). Use the protections of your switch, and check the `radv` option of your Proxmox version.
- **Spoofed source addresses** without `--vm-addr`, a DHCP client flood, and the bandwidth the VM uses.

Verify:

1. On the node, `pve-firewall status` says `enabled/running`.
2. From inside the VM, a new connection to another LAN machine must time out (`nc -zv -w3 <lan-machine> 22`), while DNS through the gateway (`dig @<gateway> example.org`) and the internet keep working. Another port of the gateway must time out too (`nc -zv -w3 <gateway> 80`), unless you passed `--gateway-all`. If DNS fails, the VM resolves through another address than the gateway: `resolvectl dns` on the VM lists its resolvers, and each goes with `--dns`.
3. IPv6 link-local, from inside the VM: `ip -6 neigh` still shows the gateway as `REACHABLE` (neighbour discovery works), `ping -6 -c1 ff02::1%<interface>` still answers, and a connection to the link-local address of another LAN host or of the Proxmox node (`nc -6 -zv -w3 <fe80:: address>%<interface> 22`) must time out.
4. From another LAN machine, the admin SSH answers from the `--admin-from` network and not from anywhere else, the dashboard port answers from the tunnel host only, and a sensor port still answers.
5. From the internet, the sensor ports still answer.

## Anonymous egress (VPN)

The stack's own outbound traffic (GeoIP downloads, reputation and intel lookups, CVE feeds, alerts and the payload collector) leaves through a WireGuard tunnel in the `vpn` service, never from your own address. Sensors and the dashboard keep their current paths, and the host itself is unchanged. Without the `egress` profile these features stay idle. Settings shows "no egress".

You need a WireGuard configuration from any provider that gives you one: an interface private key, interface addresses, the server's public key, and the server address and UDP port.

### 1. Set the variables

Copy the values into `.env` (never into a tracked file). Split the server address in two:

```bash
COMPOSE_PROFILES=egress
VPN_WG_PRIVATE_KEY=<interface private key>
VPN_WG_PEER_PUBLIC_KEY=<server public key>
VPN_WG_ADDRESSES=<interface address, a /32 from the provider>
VPN_WG_DNS=<provider DNS address>
VPN_WG_ENDPOINT_IP=<server IPv4 address, e.g. 203.0.113.10>
VPN_WG_ENDPOINT_PORT=<server UDP port, e.g. 51820>
EGRESS_PROXY_PASSWORD=<at least 24 random characters>
POSTGRES_COLLECTOR_PASSWORD=<at least 24 random characters>
POSTGRES_ANALYZER_PASSWORD=<at least 24 random characters>
```

Generate the three passwords like the others (`openssl rand -hex 24`), all different. `just up` and `just config` run `scripts/check-vpn-env.sh`, which names any missing or invalid variable and never prints a value.

The exit address of the tunnel must be inside the expected network. By default that is the /24 of the server address. If your provider exits elsewhere, the gate stays closed with `ip_not_allowed`. Read the observed exit address in Settings (one click reveals it) and set `EGRESS_ALLOWED_CIDRS`.

### 2. Apply the host firewall rules

The kill switch has two layers. The second one is on the host. Render the table again with the WireGuard endpoint (see [Host firewall](#host-firewall)), then install it:

```bash
scripts/host/render-firewall.sh --full --admin-ssh-port <port> --dashboard-port <DASHBOARD_PORT> \
  --vpn-endpoint <VPN_WG_ENDPOINT_IP>:<VPN_WG_ENDPOINT_PORT> --out ~/suckerpot-firewall.nft
scripts/host/install-firewall.sh ~/suckerpot-firewall.nft
sudo nft list table inet suckerpot_host         # look for the sp-vpn, sp-egress and sp-samples rules
```

### 3. Start it and check it

```bash
just up                  # waits for healthy; vpn, collector and analyzer start with the profile
just guardrails          # static test of the compose layout (no stack needed)
just egress-check        # live proof, see below
```

`just egress-check` prints PASS or FAIL per line and exits non-zero on any FAIL. It checks that `ingest`, `collector` and `analyzer` cannot reach a public address directly or resolve external names, that the gate is open, that the proxy refuses the bridge gateway and loopback names, and then takes the tunnel down to prove that nothing leaves. It briefly stops `vpn`, so run it when a pause of outbound lookups does not matter. For read-only checks that leave the tunnel alone, run `scripts/egress-check.sh --quick`. It never prints the exit address. On a [split node](#split-across-two-hosts), run it on both hosts: the core checks its egress as above, that no sensor runs on it and that `corelink` has no way out (a FAIL without the host firewall's link rules); a sensors host has no egress of its own, so every mode checks the isolation of its sensors and of `sensorlink` there.

After it, `sudo nft list table inet suckerpot_host` should show the `sp-vpn` accept rule counting the handshake packets and the drop counters at 0.

### 4. Turn the collector on

Set `COLLECTOR_ENABLED=true` and restart. The collector then fetches captured download URLs through the tunnel into the `quarantine` volume, and the analyzer examines them. Files are never executed. Settings has an Egress card with the gate state, the collector quota and the quarantine use. See [Security](SECURITY.md#anonymous-egress-m21) for the guarantees.

### If the tunnel is down

Nothing leaves. Lookups wait with a reason in Settings, events are still stored, and ingest stays healthy. The tunnel restarts itself. Check `docker compose logs vpn`.

## Anonymous reporting

Abuse reports are off by default. Their setup, the three ways to send them (by hand, one click or automatic), the pacing rules and the advice on keeping your mailbox from being blocked are in [Reporting attacks](reporting.md). Reports need the [anonymous egress](#anonymous-egress-vpn) above: RDAP lookups and report mail leave only through the VPN.

## Host safeguards

Two optional or recommended host settings protect the host from floods. The repository never applies them for you. Run them yourself, as the host owner.

### Connection tracking (recommended)

The kernel keeps a table of open connections. Scans and floods (many short TCP connections, spoofed UDP to SIP) can fill it. When it is full, the kernel drops **new** connections for every service on the host, including your admin SSH port. The file `scripts/host/sysctl-suckerpot.conf` raises the table size and shortens the timeouts of half-open and UDP entries. Install it with:

```bash
sudo install -m 0644 <repo>/scripts/host/sysctl-suckerpot.conf /etc/sysctl.d/90-suckerpot.conf
sudo sysctl --system
sysctl net.netfilter.nf_conntrack_max      # verify
```

Replace `<repo>` with the path of your clone, for example the folder where you ran `git clone`. The `sysctl --system` command reloads all sysctl files, so it applies the other files in `/etc/sysctl.d/` too.

### Aggregate cap for the sensors (optional)

Each container already has its own limits in `docker-compose.yml`. The optional file `scripts/host/suckerpot-sensors.slice` caps their **sum**, so that a flood on every sensor at once cannot starve Redis, the database, ingest or the API. It sets a memory ceiling of 1536 MB, no swap and a CPU quota of 120 %. Nothing uses it by default.

1. Check the Docker cgroup driver. The slice only works with the `systemd` driver: `docker info | grep -i 'cgroup driver'`. If the driver is `cgroupfs`, skip this section.
2. Install the slice unit and reload systemd:

   ```bash
   sudo install -m 0644 <repo>/scripts/host/suckerpot-sensors.slice /etc/systemd/system/
   sudo systemctl daemon-reload
   ```

3. In `docker-compose.yml`, add `cgroup_parent: suckerpot-sensors.slice` to each `sensor-*` service, then recreate the sensors. Only the host owner should make this change.

### Optional SIP rate limit in the firewall

The firewall template has a commented-out rule that rate-limits new SIP flows on UDP 5060 before they reach the sensor. Read the comment in `scripts/host/firewall.nft` before you enable it. Keep it off until you have measured your normal SIP traffic.

## Dashboard bind and upstream filtering

`DASHBOARD_BIND` is the host address the dashboard port binds to.

| Setup | `DASHBOARD_BIND` | Filter |
| --- | --- | --- |
| The tunnel runs on the same host | `127.0.0.1` (default) | None needed. The port is reachable from the host only. |
| The tunnel runs on another machine | The host's LAN address | Filter the port **upstream**: accept it only from the tunnel's address, drop everything else. |

A host `INPUT` rule is not enough, because Docker publishes the port in its own rules. Filter at the router or hypervisor firewall, or in the `DOCKER-USER` chain. Example rules, with documentation addresses only:

| Rule | Source | Port | Action |
| --- | --- | --- | --- |
| 1 | `198.51.100.10` (tunnel machine) | 8443/tcp | Accept |
| 2 | any | 8443/tcp | Drop |

On a Proxmox VM, `scripts/host/proxmox-firewall.sh --private-port <port> --private-from <tunnel machine>` writes exactly these two rules (see [Proxmox firewall](#proxmox-firewall)).

Test from a machine that is not the tunnel machine: the dashboard port must not answer.

This matters most if you forward **all** ports to the host (a DMZ). A DMZ also forwards the dashboard port. Put the upstream filter in place first.

## Behind a TLS-terminating tunnel

A tunnel such as cloudflared usually terminates TLS and forwards plain HTTP to the dashboard port. The browser then loads the page from `https://dash.example.com` while the API sees a plain-HTTP request with another `Host`. The live WebSocket checks the `Origin` header against the request's host, so it would be refused (close code `1008`), and the dashboard would fall back to polling.

Fix it by listing the public origin in `.env`:

```text
API_ALLOWED_ORIGINS=https://dash.example.com
```

Use full origins (scheme and host, no path), comma-separated. Then restart the API: `docker compose up -d api`. Same-host origins are always accepted, so local use keeps working.

Also set the tunnel's own access policy (for example Cloudflare Access) in front of the dashboard, as a second layer in front of the dashboard login. If you give a colleague an account (Settings > Users), **add their email address to the Cloudflare Access policy as well**, or they never reach the sign-in page.

Keep `COOKIE_SECURE=true` (the default). The browser talks HTTPS to the tunnel, so the `__Host-` cookies work, even though the tunnel talks plain HTTP to the API. Production must be served over HTTPS. `COOKIE_SECURE=false` (plain cookie names, no `Secure` flag) is for local development over HTTP only. Without the full origin in `API_ALLOWED_ORIGINS`, **login fails with 403** and the live feed is refused, so set it before you try to sign in. Also set `API_ALLOWED_HOSTS` to the tunnel's host name, or the API accepts any `Host`.

Set `AUTH_TRUSTED_PROXIES` to the CIDR range of the machine that runs the tunnel. Then the API takes the client address from the tunnel's `CF-Connecting-IP` header, but only for requests that really come from that range. Without it, every login attempt appears to come from the tunnel, and the per-address login limit becomes one limit for everybody.

## Dashboard on the LAN only

The dashboard port serves plain HTTP. SuckerPot does not terminate TLS itself, and the login needs HTTPS: with `COOKIE_SECURE=true` (the default) the session cookies are `__Host-` cookies with the `Secure` flag, and a browser keeps such a cookie only from an HTTPS page or from `localhost`. So opening `http://192.0.2.1:8443` from another machine of the LAN does not work. When `API_ALLOWED_HOSTS` (or `API_ALLOWED_ORIGINS`) is set, the API answers `Invalid host header` to a host it does not list; when it is not, the page loads but the login cannot keep its session. Adding the LAN address to `API_ALLOWED_HOSTS` alone does not change the second part.

The supported ways, from the simplest:

1. **An SSH tunnel** to the dashboard port, as on a single host (see [Open the dashboard](getting-started.md#2-open-the-dashboard)). With `DASHBOARD_BIND=127.0.0.1` (the default):

   ```bash
   ssh -N -L 8443:127.0.0.1:8443 <admin>@192.0.2.1
   ```

   Then open `http://localhost:8443` on your own machine. The API always accepts `localhost` and `127.0.0.1`, whatever `API_ALLOWED_HOSTS` says, and browsers treat `localhost` as a secure context, so the `__Host-` cookies work. Nothing else is needed: no `.env` change, and the dashboard port is never open on the LAN.
2. **A TLS-terminating proxy on the LAN**, for example Caddy with its internal certificate authority, or a tunnel such as cloudflared. Configure it as in [Behind a TLS-terminating tunnel](#behind-a-tls-terminating-tunnel): its host name in `API_ALLOWED_HOSTS` and its full `https://` origin in `API_ALLOWED_ORIGINS` (both can be set with `just set`, for example `just set API_ALLOWED_HOSTS=dash.lan API_ALLOWED_ORIGINS=https://dash.lan`), `DASHBOARD_BIND` and an upstream filter as in [Dashboard bind and upstream filtering](#dashboard-bind-and-upstream-filtering). A proxy that is reached by its IP address works the same way: list the address in both variables (`https://192.0.2.1` as the origin). The browser must trust the proxy's certificate.

Do not set `COOKIE_SECURE=false` to reach the dashboard over plain HTTP on a LAN. It drops the `Secure` flag and the `__Host-` prefix, and the session cookie and the password then cross the network in clear text. It is for local development only.

## Data volumes and backups

### The volumes are external

Every data volume (`db-data`, `redis-data`, `quarantine`, `ssh-hostkeys`, `vpn-config`, `geoip-data`, `backups` and the sensor data volumes) is declared `external: true` in `docker-compose.yml`, named `${SUCKERPOT_VOLUME_PREFIX}_<volume>` (live: `suckerpot_<volume>`). `SUCKERPOT_VOLUME_PREFIX` is a **required** variable from `.env` (`.env.example` ships it commented out: uncomment it as `SUCKERPOT_VOLUME_PREFIX=suckerpot` in the live `.env` only): a checkout without `.env` cannot run any compose command, so it can never mount the live data. Compose fills in `COMPOSE_PROJECT_NAME` from the folder name on its own, which is why a separate variable is needed. When you upgrade an existing install, add `SUCKERPOT_VOLUME_PREFIX=suckerpot` to `.env` first. Compose never creates, owns or deletes an external volume, so `docker compose down -v`, a different project name or a checkout in another folder cannot wipe the live data. (A second stack that mounts the same volumes is still a bad idea: never run two databases on one data directory.)

`just up` runs `scripts/ensure-volumes.sh` first. It creates the missing volumes (`docker volume create` is idempotent) and never touches the data of an existing one. Plain `docker compose up` on a host where they do not exist fails with "external volume not found" instead of starting empty.

The test overlays (`docker-compose.it.yml` for `just test-integration`, `docker-compose.ci.yml` for CI and `just up-test`) turn every volume back into a project-local one with an explicit name `test-<prefix>_<volume>`, which can never equal a live `<prefix>_<volume>` name, even when a test is given the live project name. The live recipes also refuse to run from a linked git worktree, and `just restore` restores the dump into a side database first and swaps it in only when that worked. Guardrail tests (`just guardrails`, in CI) assert that no service of either overlay mounts an external or `suckerpot_*` volume, and that the base file's data volumes are external. `just test-integration` also refuses to run unless its project name contains `-it-`, and `just up-test` never uses the live project name. Never copy `.env.example` to make a test `.env`: its project name and volume prefix are the live ones. The live recipes (`up`, `down`, `ps`, `logs`, `backup*`, `restore`, `psql`, `demo`, `egress-check`) refuse to run unless both variables are set, and `just test-integration`, `just up-test` and the CI job set their own throwaway values.

### Missing database volume

If `suckerpot_db-data` is missing but `suckerpot_backups` holds dumps, `just up` stops with a message instead of silently creating an empty database. Then either restore (create the volumes with `scripts/ensure-volumes.sh --force-empty`, start only the database with `docker compose up -d --wait db`, then `just restore latest`), or start from scratch on purpose with `just up --force-empty` (or `SUCKERPOT_ALLOW_EMPTY_DB=1`).

The same three steps restore a dump on a **new machine** (copy the dump over first and restore it by its path). There the database is empty and no migration has run, so the restricted database roles (`suckerpot_ingest`, `suckerpot_api` and the others) do not exist yet. The restore creates the ones the dump refers to before it loads it (see step 2 below); you do not need to run `migrate` first. In images mode, verify and pull the release images first (`./scripts/verify-images.sh --pull vX.Y.Z`): the restore runs the `migrate` image.

`scripts/ensure-volumes.sh` and `scripts/restore-db.sh` read `SUCKERPOT_VOLUME_PREFIX` from `.env` when the environment does not set it, so they work run directly as well as through `just`.

### Daily backups

The `backup` service (backend network only, no route out, non-root, read-only) runs `pg_dump -Fc` (TimescaleDB data included) with the database owner account, once a day, into the `suckerpot_backups` volume. It also dumps at start when the newest dump is older than 24 hours (a failed dump is retried after 30 s, then 60 s, 120 s and so on, never later than the hourly check), keeps the newest 7 (`BACKUP_KEEP`) plus the newest dump of each of the last 4 weeks and 3 months. It needs 2 GiB plus twice the last dump free (it prunes to 6 daily dumps first when tight, and fails if that is not enough). A dump smaller than half of the previous one is kept but **nothing is pruned** and the service turns unhealthy (marker file `/backups/.shrunk`: look at the database, then remove it). The healthcheck also fails when no dump younger than 26 hours exists, so `docker compose ps` shows a failing backup. One backup runs at a time (`just backup` and the daily loop share a lock). The test overlays keep this service behind the profile `backup`, so `just up-test` and CI never start it.

```bash
just backup      # dump now into the backups volume
just backups     # list the dumps
just backup-host # dump into the host folder ./backups (BACKUP_DIR, BACKUP_KEEP), for copies off the machine
```

The quarantine volume is not backed up: it holds captured malware that can be fetched again.

A volume lives on the same disk as the data it protects. For a real safeguard, copy dumps off the machine to storage you control (for example `just backup-host`, then copy `./backups`), and keep Proxmox snapshots too.

To restore:

```bash
just restore latest                          # newest dump of the backups volume
just restore volume:suckerpot-20261101T020000Z.dump
just restore backups/suckerpot-20261024T020000Z.dump   # a dump file on the host
```

This **replaces the whole database**, but only once the dump has restored cleanly. The script asks you to type `restore` (or pass `--yes`), prints the size of the dump, and then:

1. checks that the dump is readable, and reads the TimescaleDB version that made it (the dump records it);
2. creates the database roles that the dump's row security policies name (`CREATE POLICY ... TO suckerpot_api`) when they do not exist, as bare `NOLOGIN` roles with no privilege. That is the case on a new machine, where no migration ran yet. Only this node's own role names are created (`POSTGRES_INGEST_USER`, `POSTGRES_API_USER`, `POSTGRES_COLLECTOR_USER`, `POSTGRES_ANALYZER_USER`, or their defaults): a dump that names another missing role, or any `pg_*` role, is refused before anything is changed. If the old node used other names, set the same ones in `.env` first. The migration in step 5 gives the node's roles their login, password and grants, and re-creates their policies. A role the node does not use (the collector without the `egress` profile, or a role that had another name) stays `NOLOGIN`. Then it restores the dump into a **side database** (`<db>_restore`) while ingest and the API keep running on the live database. A leftover side database of an earlier failed run is dropped first. The side database gets the extension at the dump's TimescaleDB version, because a TimescaleDB dump restores only into the version that made it. When that version is older than the image's, the extension of the side database is then updated to the image's version (`ALTER EXTENSION timescaledb UPDATE`, first statement of a fresh `psql -X` session);
3. checks the side database: `alembic_version` has exactly one row and the `events` hypertable exists. If any step fails, it drops the side database, says that nothing was changed and exits with an error. The live database and the services are untouched;
4. only now stops ingest, the API and the backup service, refuses new connections, terminates the remaining ones (TimescaleDB keeps a background worker connected to every database with the extension) and swaps the two databases with one transaction of `ALTER DATABASE ... RENAME`: the live one becomes `<db>_before_restore`, the restored one becomes the live one. The restore refuses to start while a `<db>_before_restore` exists (see below);
5. restarts the TimescaleDB background jobs on the restored database (a renamed database loses its scheduler), runs the migrations (which re-apply the role grants), starts ingest, the API and the backup service and waits until they are healthy. Then it drops `<db>_before_restore`, unless you pass `--keep-previous`.

Sensors keep running during a restore: their events wait in Redis and are ingested afterwards.

**TimescaleDB versions.** The db image ships the libraries of many older TimescaleDB versions, so a dump of an older node restores on a newer image. A dump is refused before anything is changed when its version is newer than the image's (update this node first), or older than every version the image ships. Then update the node the dump comes from first (`just update` there: after v0.16.1 its `migrate` step brings the extension to the version of its image, see [the TimescaleDB extension](updates.md#the-timescaledb-extension)), take a new dump there and restore that one.

**Disk space.** Until the swap, the side database lives next to the live one, so the restore needs room for a second copy of the database (and `--keep-previous` keeps the old one until you drop it by hand). Check `docker system df` and the size of the `db-data` volume first.

**A kept previous database blocks the next restore.** After `--keep-previous`, or after a restore that failed after the swap, `<db>_before_restore` may be the only copy of the data it replaced. The next restore refuses to start while it exists, changes nothing and prints this command. Drop it by hand once you no longer need it (replace `suckerpot` with your `POSTGRES_DB`):

```bash
docker compose exec -T db sh -c 'PGPASSWORD="$POSTGRES_PASSWORD" exec psql -v ON_ERROR_STOP=1 -h 127.0.0.1 -U "$POSTGRES_USER" -d postgres -c "DROP DATABASE \"suckerpot_before_restore\" WITH (FORCE)"'
```

A database name longer than 47 characters is refused, because PostgreSQL cuts names at 63 bytes.

**If the migration or the start fails after the swap**, both databases stay in place and the script prints the exact commands to swap back. They are:

```bash
docker compose stop ingest api backup
docker compose exec -T db sh -c 'PGPASSWORD="$POSTGRES_PASSWORD" exec psql -v ON_ERROR_STOP=1 -h 127.0.0.1 -U "$POSTGRES_USER" -d postgres' <<'SQL'
ALTER DATABASE "suckerpot" ALLOW_CONNECTIONS false;
SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = 'suckerpot' AND pid <> pg_backend_pid();
ALTER DATABASE "suckerpot" RENAME TO "suckerpot_bad_1";
ALTER DATABASE "suckerpot_before_restore" RENAME TO "suckerpot";
ALTER DATABASE "suckerpot" ALLOW_CONNECTIONS true;
SQL
docker compose exec -T db sh -c 'PGPASSWORD="$POSTGRES_PASSWORD" exec psql -v ON_ERROR_STOP=1 -h 127.0.0.1 -U "$POSTGRES_USER" -d suckerpot -c "SELECT timescaledb_post_restore()"'
docker compose up -d --wait ingest api backup
```

Replace `suckerpot` with your `POSTGRES_DB`. The last `psql` call starts the TimescaleDB background jobs on the database you just renamed. The same commands work later if you used `--keep-previous` and want to go back.

`just test-backup-restore` (and the CI job `backup-restore`) proves the whole path on a throwaway project: it dumps a known data set with the `backup` service, changes the data, restores the dump with `restore-db.sh`, checks the row counts, the migration head, the role grants and the TimescaleDB jobs, and then checks that a truncated dump is refused and leaves the live database alone. It also restores a dump made with an older TimescaleDB version that the image ships, checks that it ends at the image's version, and checks that a dump of a version the image does not ship is refused. Last, it restores the first dump on a "fresh host": a new, empty database volume where no migration ran and none of the restricted roles exists, and checks the rows, the role logins and grants and the row security policies. It refuses to run unless `COMPOSE_PROJECT_NAME` is a throwaway name and `SUCKERPOT_VOLUME_PREFIX` equals it.

### Deleting data on purpose

Nothing in the stack deletes a live volume. To wipe one deliberately, stop the stack (`just down`), then remove the volume by name, for example `docker volume rm suckerpot_db-data`. Do it only after `just backup-host` and a check that the copy is readable. Never run `docker volume prune` or `docker system prune --volumes` on this host.

```{warning}
Dumps contain captured attack data: attacker addresses, credentials and payload fragments. Keep them private. Never commit them, never put them in a public place, and copy them off the machine only to storage that you control.
```

## Snapshot

Take a snapshot of the VM, or a full image of the machine, in a clean state **after** the stack works and **before** the first exposure. If the host is compromised, you can restore a clean state in minutes. Name it clearly, for example `clean-before-internet`. Update it when you change the setup.

## Forward the ports

Forward the sensor ports to the host, then verify each one. Forward only the ports of sensors that are actually running. Each row is one host port. The variable is the one in `.env` that sets it.

| Sensor | Port | Protocol | Variable |
| --- | --- | --- | --- |
| SSH | 22 | TCP | `SSH_HOST_PORT` |
| Telnet | 23 | TCP | `TELNET_HOST_PORT` |
| ADB | 5555 | TCP | `ADB_HOST_PORT` |
| Web | 80 and 443 | TCP | `HTTP_HOST_PORT` and `HTTPS_HOST_PORT` |
| Docker API | 2375 | TCP | `DOCKER_HOST_PORT` |
| Redis | 6379 | TCP | `REDIS_HOST_PORT` |
| MySQL | 3306 | TCP | `MYSQL_HOST_PORT` |
| MSSQL | 1433 | TCP | `MSSQL_HOST_PORT` |
| RDP | 3389 | TCP | `RDP_HOST_PORT` |
| SMB | 445 | TCP | `SMB_HOST_PORT` |
| SIP | 5060 | UDP **and** TCP | `SIP_HOST_PORT` |
| Synology DSM | 5000 and 5001 | TCP | `SYNOLOGY_HTTP_HOST_PORT` and `SYNOLOGY_HTTPS_HOST_PORT` |

The dashboard port (`DASHBOARD_PORT`, 8443 by default) and the admin SSH port are **never** forwarded. Keep them off the list.

The host must not run its own service on any of these ports. For example, a Samba server on 445 or a MySQL server on 3306 would collide with the sensor.

```{warning}
A DMZ forwards **every** port to the host, including the dashboard port and the admin SSH port. Use one only after the host firewall and the upstream dashboard filter are in place. If your router can forward only the ports you need, prefer that.
```

### SIP needs the real source address

The SIP sensor answers each UDP datagram to the address that sent it. Its per-source limits and its verification of the source depend on that address being the attacker's. Docker can break this. For a published port, Docker uses NAT (iptables), which keeps the source address. But when the userland proxy (`docker-proxy`) handles the port, the sensor sees the proxy's address for every datagram. Then every attacker looks like one source.

The userland proxy is on by default and applies to all published ports. To keep the source addresses for SIP, the host owner must turn it off:

1. Add `"userland-proxy": false` to `/etc/docker/daemon.json`. Keep any other keys in the file.
2. Restart the Docker daemon. This stops the containers unless `live-restore` is set, so plan a short window.
3. Test from a machine outside your network. Send one SIP `OPTIONS` request to UDP 5060 and check the `connect` event in the dashboard. Its source address must be the address of the test machine. It must never be a private address of the Docker bridge.

With the proxy off, a connection from the host to its own published ports may stop working. The internet path is the one that matters, and it uses NAT.

## Verify from outside

From a machine outside your network:

- [ ] The sensor ports answer (a connection to port 22 gets an OpenSSH banner, and a connection to 6379 gets a Redis reply).
- [ ] UDP 5060 answers an OPTIONS request, and the SIP `connect` event shows the real source address.
- [ ] The dashboard port does not answer.
- [ ] The admin SSH port does not answer.
- [ ] The tunnel URL reaches the dashboard, and the Live indicator reads "Live" without the "Polling" note.

Then check the logs for new events:

```bash
docker compose logs --tail=50 ingest
```

## Split across two hosts

A node can run on two machines instead of one: a **sensors host** that faces the internet and runs only the sensors, and a **core** on your LAN that runs everything else (Valkey, the database, ingest, the dashboard, the backups and the VPN). If someone breaks out of a sensor on the sensors host, they find no database, no dashboard and no secret of the core there. They get only the right to append events to the sensors' own streams, which is all a sensor container has today. Design and threat model: [M39](dev/design/m39.md).

```{admonition} Before you start
:class: note

- Both hosts run the same release, from M39 on.
- The tunnel between them is yours to set up: WireGuard, managed by the operating system, outside SuckerPot. SuckerPot needs one thing from it: the sensors host must reach TCP 6379 on the core's tunnel address. On the core, allow only that port from the tunnel, **in the `forward` hook as well as `input`** (see [The core's tunnel filter](#the-cores-tunnel-filter)).
- The sensors host needs 2 GiB of memory. With 1 GiB, the kernel kills sensors for lack of memory (exit code 137, and `just up` says so); on 2 GiB, with all twelve sensors, about 770 MiB stay free. Size the core like a full node (see [Requirements](install.md#requirements)).
- The examples use `192.0.2.1` for the core's tunnel address and `192.0.2.2` for the sensors host. Use your own.
```

### How it fits together

```
Internet ──► sensors host (DMZ)                         core (LAN)
             sensor-* ──► sensorlink ══ WireGuard ══► corelink ──► Valkey (TLS port) ──► ingest ──► database
             (internal networks, alias "redis")       192.0.2.1:6379                               └► dashboard
```

- **The role.** `SUCKERPOT_ROLE` in `.env` is `all` (one host, the default), `core` or `sensors`. Each role adds one compose overlay to `COMPOSE_FILE`: `docker-compose.core.yml` or `docker-compose.sensors.yml`. `scripts/split.sh` writes both settings, and `scripts/check-role.sh` (run by `just up` and `just update`) refuses a mismatch.
- **Valkey stays internal.** On the core, Valkey gets a second, TLS-only port. The `corelink` relay (`python -m hubproxy.relay`, the image of the small proxy) is published on the tunnel address only (`SENSORS_LINK_BIND`) and forwards to that TLS port. It carries bytes and never sees a password or an event.
- **The sensors keep no route.** On the sensors host each sensor stays on its own internal network. There, `redis` is the `sensorlink` relay, which forwards to the core's tunnel address and nowhere else. The sensors speak TLS end to end with the core's Valkey and accept only the core's certificate.
- **The same Valkey users.** Each sensor logs in with its own `sensor-<name>` user, which may only append to its own stream. Only the passwords of the enabled sensors go to the sensors host. The admin, ingest and database passwords, the TLS key, the dashboard and VPN secrets stay on the core.
- **Bounded relays.** Each relay closes a connection idle for 5 minutes (Valkey's own idle timeout), and closes both sides once one side ends. `sensorlink` accepts at most 4 connections per sensor (each uses 2), so one compromised sensor cannot take every slot. Valkey disconnects the clients that use the most memory once all clients together pass half of `maxmemory`, so a client that never reads its replies cannot exhaust it; ingest is exempt.
- **Link outages.** On a sensors host, a sensor keeps each event and tries again (from 0.5 s up to every 15 s) while the core cannot be reached. Events wait in the sensor's queue (5,000 events or 8 MiB per sensor), and once that is full the newest ones are dropped. The sensors keep answering attackers the whole time.
- **Sensor health.** The dashboard computes it from the stored events, so remote sensors show up as before: active, quiet or silent. When the link is down every sensor turns quiet after 15 minutes, and `just status` on the sensors host says `Link DOWN`. The core's `.env` stays the record of which sensors are on and their ports: change them there, then export and import again (below).

### The core's tunnel filter

Treat the sensors host as hostile: it faces the internet, and the split is there for the day it is broken into. The core must accept exactly one thing from the tunnel, the link port, and nothing else, including through the core.

An `input` rule alone does not do that. Docker publishes `corelink` with DNAT, so a connection to the link port goes through the `forward` hook, not `input`, and so does a connection to any other published port of the core (the dashboard, if it listens on a LAN address) and any packet the core would route on into your LAN. Filter `forward` too.

The SuckerPot host firewall does it for you on the core: render it with `--core-link --tunnel-if wg0 --sensors-ip 198.51.100.2` (step 7), where `198.51.100.2` is the sensors host's tunnel address. With `--sensors-ip` the tunnel rules match that source only, so other peers on the same `wg0` (an admin laptop, say) keep their access to the core, SSH included, and still cannot open a connection to `corelink`. Without it, every new connection from `wg0` other than the link is dropped, SSH over `wg0` included: then `wg0` must carry the sensors host only, or you lock yourself out if it is your way in. WireGuard drops a packet whose source is outside the sending peer's `AllowedIPs`, so on the core the sensors host's peer must have `AllowedIPs` set to its tunnel address alone (`198.51.100.2/32`). If you write your own rules instead, they must do the same. A minimal nftables table for the core (WireGuard interface `wg0`, the sensors host at `198.51.100.2` on it, link port 6379), loaded by the operating system before Docker:

```
table inet sp_tunnel {
  chain input {
    type filter hook input priority -20; policy accept;
    iifname "wg0" ct state established,related accept
    iifname "wg0" ip saddr 198.51.100.2 tcp dport 6379 ct state new accept
    iifname "wg0" ip saddr 198.51.100.2 drop
  }
  chain forward {
    type filter hook forward priority -20; policy accept;
    ct state established,related accept
    # After Docker's DNAT the destination is the corelink container, port 6379.
    iifname "wg0" ip saddr 198.51.100.2 oifname "sp-link" tcp dport 6379 ct state new accept
    iifname "wg0" ip saddr 198.51.100.2 drop
    oifname "sp-link" ct state new drop
  }
}
```

If `wg0` carries the sensors host only, you may drop the `ip saddr` matches: everything else from `wg0` is then dropped too.

Keep the WireGuard port itself (UDP on the LAN interface) limited to the sensors host's address. Check from the sensors host that only the link answers: `nc -zv 192.0.2.1 6379` connects, `nc -zv 192.0.2.1 8443` and `nc -zv 192.0.2.1 22` time out.

**Start order.** `corelink` binds the tunnel address, so it cannot start while the tunnel is down. If Docker starts before WireGuard at boot, `corelink` stays down until the next `just up`, and `just status` on the core says so. Make Docker wait for the tunnel with a drop-in:

```bash
sudo mkdir -p /etc/systemd/system/docker.service.d
printf '[Unit]\nWants=wg-quick@wg0.service\nAfter=wg-quick@wg0.service\n' | sudo tee /etc/systemd/system/docker.service.d/10-wireguard.conf
sudo systemctl daemon-reload
```

### Move an existing node to two hosts

The database and the node identity (network key, pseudonym, settings) stay on the core: nothing is reinstalled.

1. **Back up.** Update the node to a release with M39 and take a dump: `just backup-host`. Check first that `just status` shows no TimescaleDB warning: a dump restores only into the TimescaleDB version that made it, and the new host may not ship an old one (see [the TimescaleDB extension](updates.md#the-timescaledb-extension)).
2. **Bring up the tunnel** between the two hosts and the core's tunnel rule (TCP 6379 from the tunnel only). Check from the sensors host that the tunnel carries the link port: `nc -zv 192.0.2.1 6379`. Do not use `ping`: the core's tunnel filter drops everything but the link port, ICMP included. Until step 4, nothing listens on the core's port, so `Connection refused` is the right answer here (the tunnel and the rule work); a timeout means the tunnel or the rule is wrong.
3. **If the core is a new machine**, move the node there first. If the current host becomes the core, skip this step. On the new machine, with the same release as the old one:

   ```bash
   git clone https://github.com/selfhostr/suckerpot.git && cd suckerpot
   git switch --detach vX.Y.Z                  # the old node's release
   # copy .env (it holds the node's secrets) and the dump of step 1 over SSH, then:
   ./scripts/verify-images.sh --pull vX.Y.Z    # images mode only: the restore runs the migrate image
   ./scripts/ensure-volumes.sh --force-empty
   docker compose up -d --wait db
   just restore ~/suckerpot-20261101T020000Z.dump
   ```

   The restore creates the database roles the dump needs (the new database has none yet), runs the migrations and starts ingest, the API and the backup service: check that the dashboard works. Do not run `just up` yet: with the old `.env` it would start the sensors on the core too. Go on with step 4. The old node must stay stopped from now on: two nodes must never run with the same identity.
4. **On the core**, make it the core and create the link certificate:

   ```bash
   ./scripts/split.sh role core --bind 192.0.2.1
   ./scripts/split.sh link-init
   ./scripts/verify-images.sh --pull vX.Y.Z    # images mode only, when the core does not have every image yet
   just up
   ```

   `role core` stops and removes the sensor containers on this host (their data volumes stay). Events already queued in Valkey are kept and stored. `link-init` runs `openssl` inside the node's own Valkey image, with no network. The certificate authority signs one certificate and its key is never written down. When the Valkey image is not on the host yet (a new core), `link-init` fetches it first: in images mode it verifies its signature and pulls it by the verified digest (`verify-images.sh --pull --only redis`), from source it builds it. Run `verify-images.sh --pull` after `link-init`, not before `role core`: a core's stack can only be rendered once the link certificate is in `.env`, and `verify-images.sh` says so when it is not.

   A node installed from source keeps building its images, and the export of step 5 passes that mode on to the sensors host. To run the signed release images on both hosts, switch the core first with `just update --images vX.Y.Z` (see [From source to the release images](updates.md#from-source-to-the-release-images)).
5. **Export the sensors host's settings** on the core, copy them over SSH, then delete the file:

   ```bash
   ./scripts/split.sh export sp-sensors.env
   scp sp-sensors.env admin@192.0.2.2:
   rm sp-sensors.env
   ```

   The file (mode 0600) holds the tunnel address and port, the core's CA certificate, the project and volume names, the release, the sensor switches, ports and banners, and the passwords of the enabled sensors' Valkey users. Nothing else. The command prints counts, never a value. Never send the file through chat, mail or a shared folder.
6. **On the sensors host**, clone the same release as the core, import the file and delete it:

   ```bash
   git clone https://github.com/selfhostr/suckerpot.git && cd suckerpot
   git switch --detach vX.Y.Z            # the core's release
   ./scripts/split.sh import ~/sp-sensors.env
   rm ~/sp-sensors.env
   ```

   `import` builds the `.env` of the sensors host. Settings that only the core uses get random local values there, unrelated to the core's. It refuses a file that sets anything a sensors host never receives, and it never touches an existing full or core install.
7. **Host firewalls.** Both hosts use the full template with their part of the link filled in. On the sensors host:

   ```bash
   scripts/host/render-firewall.sh --full --admin-ssh-port <port> --sensors-link 192.0.2.1:6379 --out /tmp/suckerpot.nft
   sudo scripts/host/install-firewall.sh /tmp/suckerpot.nft
   ```

   From `sp-linkup` (the relay's uplink) it allows only new TCP connections to that address and port. On the core, add `--core-link --tunnel-if wg0 --sensors-ip <sensors host's tunnel address>` (and `--link-port N` if `SENSORS_LINK_PORT` is not 6379) to the options you already use: from the sensors host it accepts only new TCP to the link, in `input` and in `forward`, drops everything else new from it, and lets nothing else open a connection to `corelink` (see [The core's tunnel filter](#the-cores-tunnel-filter), which also says what happens without `--sensors-ip`). A node on one host renders none of these options and gets the same ruleset as before.
   On Proxmox VE, also write each VM's hypervisor firewall from the node with its part of the link (see the split node part of [Proxmox firewall](#proxmox-firewall)): `--role sensors` with every address of the core in `--link-peer` and every address of the sensors VM in `--vm-addr`, and `--role core` with every address of the sensors VM in `--link-peer` (plus `--deny-from` for a LAN host that must never reach the core, such as the hub VM). The core never opens a connection to the sensors VM, so the sensors host must start the tunnel (`Endpoint` and `PersistentKeepalive` in its WireGuard settings, no `Endpoint` for it on the core).
8. **Start the sensors**: with release images, `./scripts/verify-images.sh --pull vX.Y.Z` then `just up`; from source, `just up`. On a sensors host `verify-images.sh` checks and pulls only the images that host runs: the twelve sensor images (all of them, so a sensor you turn on later also starts from a verified image) and `hubproxy`, the image of `sensorlink`. On the core it skips the sensor images. The signature check of each image is the same as on one host. It reads the role from `.env` only, and refuses to verify anything when the stack of the host (`docker compose config --images`) names an image of the release outside that list, so `just update` never pulls an image that was not verified.
9. **Trap packs.** If the export wrote `sp-sensors.env.traps.json` (the core holds a downloaded trap pack bundle), copy it and its `.minisig` with the export, and once `just up` has run on the sensors host, load it there: `./scripts/split.sh traps-import ~/sp-sensors.env.traps.json`. See [Trap packs on the sensors host](#trap-packs-on-the-sensors-host).
10. **Move the port forwards** of your router from the old host to the sensors host. Then check `just status` on both hosts (the sensors host shows `Link up`), `just egress-check` on both (the core checks its egress and that no sensor runs there; the sensors host checks the isolation of each sensor and of `sensorlink`, and that no sensor reaches the core's tunnel address by itself), and the sensor list in **Settings** on the dashboard.

### Day to day

| Task | Core | Sensors host |
| --- | --- | --- |
| Start, stop | `just up`, `just down` | `just up`, `just down` |
| Update | `just update` (backup first, as always) | `just update`: no backup and no migration (there is no database); the version is read from `sensorlink` |
| Status | `just status` (also says when `corelink` is down) | `just status`: the services, the link (a sensor logs in over TLS, certificate checked), the firewall |
| Backups, restore, `psql` | as before | refused: the database is on the core |
| Change the sensors | `just sensors ...` on the core, then export and import again | do not change them here |
| New certificate | `./scripts/split.sh link-init --force`, `just up`, then export and import again | `just up` after the import |
| Live checks | `just egress-check`: the egress, no sensor on the core, `corelink` closed | `just egress-check`: the isolation of the sensors and of `sensorlink` (there is no egress to check) |
| Trap packs | `./scripts/split.sh traps-export traps.json` | `./scripts/split.sh traps-import traps.json` (or `just trap-import traps.json traps.json.minisig`) |

Update the core first, then the sensors host, to the same release. Automatic updates work on both hosts.

### Trap packs on the sensors host

Downloaded trap packs (M37) reach a node through ingest, which the sensors host does not have, and the sensors host has no route to fetch them anyway. So the web sensor there runs the packs its image ships with until you carry the core's bundle over:

```bash
# on the core
./scripts/split.sh traps-export traps.json        # writes traps.json and traps.json.minisig
scp traps.json traps.json.minisig admin@192.0.2.2:suckerpot/
# on the sensors host
./scripts/split.sh traps-import traps.json
rm traps.json traps.json.minisig
```

`split.sh export` does the first step for you when the core has a bundle (`sp-sensors.env.traps.json`).

This changes nothing in how packs are trusted. The bundle is the one ingest on the core already verified, copied byte for byte. On the sensors host, `traps-import` checks it again with the web sensor's own code, inside the web sensor image, with no network: the signature against the trap pack public key of the release (or `TRAP_PACK_KEY`, which the export carries when the core sets it), the seq, the bundle's shape, and that it is not older than the bundle already there. Only then does it write it to the `trap-packs` volume; the web sensor loads it within 30 seconds and checks the signature a third time. The sensors host needs no private key and no network access, and a file that was changed on the way is refused. Nothing carries newer bundles over by itself: run the two commands again from time to time, and after a `just trap-import` on the core. A bundle never goes back, so running them with the same bundle changes nothing. The local kill list `TRAP_PACKS_DISABLED` goes over with the export.

### Back to one host

On the sensors host, `just down`. On the core, `./scripts/split.sh role all` and `just up`: the sensors start on the core again, with the same Valkey users. `role all` stops and removes the `corelink` relay and its published network, which the stack without the core overlay would otherwise leave running on the tunnel address. Move the port forwards back, and render the core's host firewall again without `--core-link`.

## Upgrading

Use `just update`. It takes a database dump first, checks the image signatures and records how to go back. `just rollback` puts the previous state back. See [Updates and rollback](updates.md).

Migrations run on start. Read the [changelog](https://github.com/selfhostr/suckerpot/blob/main/CHANGELOG.md) first for anything that needs a change in `.env`.

## Troubleshooting

| Symptom | Likely cause and fix |
| --- | --- |
| After an upgrade the browser shows only the dark background. | The browser kept old app files. Close every tab of the dashboard, then hard-reload with `Ctrl+Shift+R`. |
| The dashboard is very slow through a tunnel, but the server is idle. | Usually the uplink is saturated. Compare a ping to your gateway with a ping to an internet host (for example `ping -c 10 192.0.2.1` for the gateway and `ping -c 10 example.com`). High loss or delay on both points at the uplink, not at SuckerPot. |
| The first image build fails with a DNS error. | A transient name-resolution failure while pulling a base image or package. Run `docker compose build` again. |
| `just up` says containers were killed for lack of memory (exit code 137). | The host has too little memory for the services it runs: the kernel's OOM killer ended them. No image is missing, so `just update` does not help. Give the host more memory (2 GiB for a sensors host, see [Requirements](install.md#requirements)), turn sensors off with `just sensors`, or use [low-memory mode](install.md#low-memory-hosts). |
| `just up` says images are missing locally. | Images mode runs only images that were verified. Run `just update` (or `./scripts/verify-images.sh --pull vX.Y.Z`): it verifies and pulls them. |

## After go-live

- Watch the disk usage. Attackers can send a lot of data. Check it every day for the first week.
- Check `docker compose ps` for restarting sensors. A sensor that restarts often points at an attack that hits a limit.
- Keep the host updated. Apply security updates regularly.
- Keep the snapshot up to date when you change the setup.
- Read the logs of the admin SSH service, not only of SuckerPot.

## Planned

- API rate limits beyond the login limits (M8).
