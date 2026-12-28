#!/usr/bin/python3
"""Tailscale, as far as an install asks it, on a machine that is on no tailnet.

It answers the calls `hq-host install` makes (controller/host/newhost.go) as
Tailscale v1.106.7's own source writes them: `status --json` is ipnstate.Status
(ipn/ipnstate/ipnstate.go), `serve status --json` is ipn.ServeConfig
(ipn/serve.go), and `serve --bg` prints what cmd/tailscale/cli/serve_v2.go
does. What it serves carries the three X-Forwarded headers ipn/ipnlocal/serve.go
sets, from a device on the tailnet, with this machine at an address of the
tailnet's, and goes on after a reboot as tailscaled
does. The certificate is the machine's own, which no other machine trusts.
Any other call fails, so an install that asks something new is noticed here.
"""

import http.client
import http.server
import ipaddress
import json
import ssl
import subprocess
import sys
from pathlib import Path

NAME = "box.example.ts.net"
# This machine, and the device that asks, in the range every tailnet takes its addresses from.
TAILNET = ipaddress.ip_network("100.64.0.0/10")
ADDRESS, DEVICE = f"{TAILNET[1]}/32", str(TAILNET[2])
STATE = Path("/var/lib/example-tailscale")
CERTIFICATE, KEY, SERVES = STATE / "certificate.pem", STATE / "key.pem", STATE / "serve.json"
UNIT = Path("/etc/systemd/system/example-tailscale.service")


def serve(proxy: str) -> None:
    STATE.mkdir(exist_ok=True)
    if not CERTIFICATE.exists():
        subject = ("-subj", f"/CN={NAME}", "-addext", f"subjectAltName=DNS:{NAME}")
        curve = ("-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "30")
        written = ("-keyout", str(KEY), "-out", str(CERTIFICATE))
        subprocess.run(["openssl", "req", "-x509", *curve, *subject, *written], check=True, capture_output=True)
    handlers = {f"{NAME}:443": {"Handlers": {"/": {"Proxy": proxy}}}}
    SERVES.write_text(json.dumps({"TCP": {"443": {"HTTPS": True}}, "Web": handlers}, indent=2))
    UNIT.write_text(
        f"[Service]\nExecStartPre=/usr/sbin/ip address replace {ADDRESS} dev lo\nExecStart={Path(__file__)} forward {proxy}\nRestart=on-failure\n[Install]\nWantedBy=multi-user.target\n"
    )
    subprocess.run(["systemctl", "enable", "--quiet", "--now", UNIT.name], check=True)
    print(f"Available within your tailnet:\n\nhttps://{NAME}/\n|-- proxy {proxy}\n")
    print("Serve started and running in the background.\nTo disable the proxy, run: tailscale serve --https=443 off")


class Forward(http.server.BaseHTTPRequestHandler):
    proxy = ""

    def do_GET(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        given = {name: value for name, value in self.headers.items() if not name.lower().startswith("x-forwarded-")}
        given |= {
            "X-Forwarded-Host": self.headers["Host"],
            "X-Forwarded-Proto": "https",
            "X-Forwarded-For": DEVICE,
            "Connection": "close",
        }
        inner = http.client.HTTPConnection(self.proxy.removeprefix("http://"), timeout=60)
        inner.request(self.command, self.path, body, given)
        answer = inner.getresponse()
        said = answer.read()
        self.send_response(answer.status)
        for name, value in answer.getheaders():
            if name.lower() not in {"connection", "transfer-encoding", "content-length", "date", "server"}:
                self.send_header(name, value)
        self.send_header("Content-Length", str(len(said)))
        self.end_headers()
        self.wfile.write(said)

    do_POST = do_HEAD = do_GET


def forward(proxy: str) -> None:
    Forward.proxy = proxy
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 443), Forward)
    trust = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    trust.minimum_version = ssl.TLSVersion.TLSv1_3
    trust.load_cert_chain(CERTIFICATE, KEY)
    server.socket = trust.wrap_socket(server.socket, server_side=True)
    server.serve_forever()


match sys.argv[1:]:
    case ["status", "--json", "--peers=false"]:
        print(json.dumps({"BackendState": "Running", "Self": {"DNSName": f"{NAME}."}, "CertDomains": [NAME]}))
    case ["serve", "status", "--json"]:
        print(SERVES.read_text() if SERVES.exists() else "{}")
    case ["serve", "--bg", proxy]:
        serve(proxy)
    case ["forward", proxy]:
        forward(proxy)
    case asked:
        sys.exit(f"tailscale {' '.join(asked)}: not a call an install makes")
