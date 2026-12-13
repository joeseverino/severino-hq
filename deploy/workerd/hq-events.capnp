# The inbound-events Worker as HQ's own host runs it, in workerd, for the
# senders beside HQ: severino-hq-workerd.service serves it, handed both
# sockets by systemd. Written by `mise run manage -- inbound_worker` from the
# providers' INBOUND declarations.
using Workerd = import "/workerd/workerd.capnp";

const config :Workerd.Config = (
  services = [
    (name = "events", worker = .events),
    (name = "answers", worker = .answers),
    (name = "state", disk = (path = "/var/lib/severino-hq-workerd", writable = true)),
  ],
  # Each is handed in by its name (-S), as systemd bound it. The senders'
  # serves TLS with the certificate the host's CA issued for its address.
  sockets = [
    (name = "senders", https = (tlsOptions = (keypair = (privateKey = embed "/TLS_KEY", certificateChain = embed "/TLS_CHAIN"), minVersion = tls1Dot3)), service = "events"),
    (name = "listener", http = (), service = "events"),
  ],
);

const events :Workerd.Worker = (
  modules = [(name = "index.js", esModule = embed "index.js")],
  compatibilityDate = "2026-11-23",
  bindings = [
    (name = "SENDERS", text = "host"),
    (name = "POCKET_ID_WEBHOOK_SECRET", text = embed "/POCKET_ID_WEBHOOK_SECRET"),
    (name = "SOCKET_TOKEN", text = embed "/SOCKET_TOKEN"),
    (name = "HUB", durableObjectNamespace = "Hub"),
    (name = "ANSWERS", service = "answers"),
  ],
  durableObjectNamespaces = [(className = "Hub", uniqueKey = "hq-events-Hub", enableSql = true)],
  durableObjectStorage = (localDisk = "state"),
);

const answers :Workerd.Worker = (
  modules = [(name = "answers.js", esModule = embed "answers.js")],
  compatibilityDate = "2026-11-23",
);
