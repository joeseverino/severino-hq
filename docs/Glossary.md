# Glossary

The words the setup docs use for HQ's own parts.

| Word | What it is |
| --- | --- |
| Host | The Linux server HQ runs on, which `hq-host` sets up and `host.json` describes. Where a doc is about extensions, it is HQ itself, which they run inside. |
| Provider | An outside system HQ reads or acts on: a DNS host, a container manager, a tailnet, a repository host. |
| Connection | One provider's credential, which the controller holds. |
| Controller | The Go program that takes readings and applies approved changes, run by a timer on the host. [Architecture](Architecture.md) |
| Reading | What one provider says about one kind of thing at one moment. [Derived Facts](Derived-Facts.md) |
| Record | One thing HQ has declared or read at a provider: a DNS name, a certificate, a container. |
| Finding | A problem a rule finds in the readings, with what to do about it. |
| Security checks | What HQ checks of its own install's security, each met, not met or not confirmed. [Security Checks](Security-Checks.md) |
| Notifications | Problems to fix, requests to approve, work under way, and news that needs no action. |
| Capability | A named action, with the input it takes and who may run it; the web, the API, MCP and the CLI all act through one. [API](API.md) |
| Extension | A separate package that adds a domain (its pages, data and work) through `hq_sdk`. The code calls it a plugin. [Extensions](Plugins.md) |
| Composition | HQ's image plus the extensions it is pinned to, built into the one image production runs. [Deployment](Deployment.md) |
| Tailnet | The private network [Tailscale](https://tailscale.com) makes of your devices. HQ can answer it, or a network you name. |
