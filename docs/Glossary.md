# Glossary

The words these docs use for HQ's own parts, each with where it is described in full.

| Word | What it is |
| --- | --- |
| Host | This repository: the application every extension runs inside. It names none of them. |
| Extension | A separate package that adds a domain (its pages, data and work) through `hq_sdk`. The code calls it a plugin (`hq_sdk.plugin`, `PLUGIN_API_VERSION`). [Extensions](Plugins.md) |
| Admission | HQ's check, as it starts, that the extensions enabled are exactly those its image's lock names. [Extensions](Plugins.md#admission) |
| Pin | The commit of the extensions' repository a host tree is composed with (`composition/extensions.json`). [Extensions](Plugins.md#composition) |
| Composition | The host image plus every extension its tree pins, built by CI on the pull request into the one image production runs. [Deployment](Deployment.md) |
| Provider | An outside system HQ reads or acts on: a DNS host, a container manager, a tailnet, a repository host. |
| Connection | A credential HQ holds for one provider, with what it is allowed to see and do. |
| Reading | What one provider says about one kind of thing at one moment, as stored rows. [Derived Facts](Derived-Facts.md) |
| Observation | The record a reading is stored as, declared for each kind as an `ObservationRecord` in `hq/domains/control_plane/observations/`. |
| Controller | The Go program that takes readings and applies approved changes, run by a timer on the host. [Architecture](Architecture.md) |
| Bridge | How the controller talks to HQ: HTTP on a Unix socket HQ's process serves. |
| Derivation | An answer computed from stored rows (the topology, Notifications, a page's figures) and kept until a table it reads changes. |
| Derive-ahead pass | The thread that recomputes what a write made stale, so the next page finds it ready. |
| Record | One thing HQ has declared or read at a provider: a DNS name, a certificate, a container. |
| Finding | A problem a rule finds in the readings, with what to do about it. |
| Finding rule | What a finding is looked for by: what it detects, how serious each level is and what resolves it. |
| Security checks | What HQ checks of its own install's security, each met, not met or not confirmed. [Security Checks](Security-Checks.md) |
| Notifications | Problems to fix, requests to approve, work under way, and news that needs no action. |
| Capability | A named action, with the input it takes and who may run it; every interface (web, API, MCP, CLI) acts through one. [API](API.md) |
| Principal | Who is acting, through which interface, with which capabilities. |
| Outbound work | Work a domain does outside the process, declared once and run as a job; it may declare a cadence. [Extensions](Plugins.md) |
| Tailnet | The private network HQ and its machines reach each other on. |
