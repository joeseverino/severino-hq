#!/usr/bin/python3
"""Tailscale, as far as an install asks it, on a machine that is on no tailnet.

It answers the calls `hq-host install` makes (controller/host/newhost.go) as
Tailscale v1.106.7's own source writes them: `status --json` is ipnstate.Status
(ipn/ipnstate/ipnstate.go), `serve status --json` is ipn.ServeConfig
(ipn/serve.go), and `serve --bg` prints what cmd/tailscale/cli/serve_v2.go
does. Caddy serves it, with the three X-Forwarded headers ipn/ipnlocal/serve.go
sets, from a device on the tailnet, with this machine at an address of the
tailnet's, and goes on after a reboot as tailscaled does. The certificate is
Caddy's own, which no other machine trusts. Any other call fails, so an install that asks something new is noticed here.
"""

import ipaddress
import json
import subprocess
import sys
from pathlib import Path

NAME = "box.example.ts.net"
# This machine, and the device that asks, in the range every tailnet takes its addresses from.
TAILNET = ipaddress.ip_network("100.64.0.0/10")
ADDRESS, DEVICE = f"{TAILNET[1]}/32", str(TAILNET[2])
STATE = Path("/var/lib/example-tailscale")
CADDYFILE, CERTIFICATE, SERVES = STATE / "Caddyfile", STATE / "certificate.pem", STATE / "serve.json"
CERTIFICATES = Path("/var/lib/example-tailscale-certificates")
UNIT = Path("/etc/systemd/system/example-tailscale.service")

# The packaged Caddy runs beside this one, so it leaves port 80 and the admin address to it.
CADDY = """{
	admin off
	auto_https disable_redirects
	skip_install_trust
	storage file_system %s
}
https://%s {
	bind 127.0.0.1
	tls internal
	reverse_proxy %s {
		header_up X-Forwarded-For %s
	}
}
"""


def keep(path: Path, text: str) -> None:
    """``text`` at ``path``, which stands untouched where it holds that already: tailscaled asked twice changes nothing."""

    if not path.exists() or path.read_text() != text:
        path.write_text(text)


def serve(proxy: str) -> None:
    STATE.mkdir(exist_ok=True)
    keep(CADDYFILE, CADDY % (CERTIFICATES, NAME, proxy, DEVICE))
    handlers = {f"{NAME}:443": {"Handlers": {"/": {"Proxy": proxy}}}}
    keep(SERVES, json.dumps({"TCP": {"443": {"HTTPS": True}}, "Web": handlers}, indent=2))
    keep(
        UNIT,
        f"[Service]\nType=notify\nExecStartPre=/usr/sbin/ip address replace {ADDRESS} dev lo\nExecStart=/usr/bin/caddy run --config {CADDYFILE} --adapter caddyfile\nRestart=on-failure\n[Install]\nWantedBy=multi-user.target\n",
    )
    subprocess.run(["systemctl", "enable", "--quiet", "--now", UNIT.name], check=True)
    # Caddy has made it once it says it is up, readable by root alone.
    keep(CERTIFICATE, (CERTIFICATES / "pki/authorities/local/root.crt").read_text())
    print(f"Available within your tailnet:\n\nhttps://{NAME}/\n|-- proxy {proxy}\n")
    print("Serve started and running in the background.\nTo disable the proxy, run: tailscale serve --https=443 off")


match sys.argv[1:]:
    case ["status", "--json", "--peers=false"]:
        print(json.dumps({"BackendState": "Running", "Self": {"DNSName": f"{NAME}."}, "CertDomains": [NAME]}))
    case ["serve", "status", "--json"]:
        print(SERVES.read_text() if SERVES.exists() else "{}")
    case ["serve", "--bg", proxy]:
        serve(proxy)
    case asked:
        sys.exit(f"tailscale {' '.join(asked)}: not a call an install makes")
