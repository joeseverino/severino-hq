# Playbooks

HQ runs Ansible playbooks from a repository you own. A playbook gets a small
file beside it, its sidecar, that says what HQ needs to know. HQ scans the
repository, a person adopts what the scan found, and only an adopted playbook
runs. Every run goes through HQ's permission, approval and audit like any other
command ([Architecture](Architecture.md#one-operation-end-to-end)), and a
separate worker carries it out.

To set the worker up on a host, see
[Tokens on the host](Deployment.md#tokens-on-the-host).

## Declaring a playbook

A playbook is `<name>.yml` with a sidecar, `<name>.hq.yml`, beside it, anywhere
in the repository. The sidecar holds these fields (`ProcedureTerms` in
`hq/platform/application/automation_manifest.py`). An unknown field, or a value
of the wrong type, keeps the playbook from being adopted.

| Field | What it says | Left out |
| --- | --- | --- |
| `id` | A dotted name, `example.service_logs`. Runs, approvals and grants name the playbook by it. | required |
| `target_kinds` | The kinds of record it may act on, at least one. | required |
| `hosts` | The machines it may run on. | any machine of those kinds |
| `delegates_to` | Other machines its tasks may be delegated to. A run needs a login to every one. | none |
| `effect` | `read`, `infrastructure_change` or `destructive`. | required |
| `privilege` | The profile whose login it runs through. A read names none. | the `read` login |
| `timeout_seconds` | 1 to 3600. The run is stopped past it. | required |
| `recovery` | What to do when a run fails, a list of statements. | required |
| `retry` | Whether a run with no known outcome may run again: `never`, `observe_first` (check the machine first) or `safe` (HQ queues it again by itself). | required |
| `inputs` | A `pattern` and a `max_length` for each text input its roles take. | none |
| `fixes` | The finding rules a run of it fixes. | none |
| `investigates` | The finding rules a read helps explain. Only a read may name one. | none |
| `readings` | The kinds of reading a run states ([What a playbook may state](#what-a-playbook-may-state)). | none |
| `previews_head` | Whether HQ previews it at each new commit of the default branch ([Applying each head](#applying-each-head)). One playbook of a repository may, and only a change for named `hosts` whose one required input is `revision`. | false |
| `paths` | Path patterns, written as GitHub Actions' `on.push.paths`: the last one that matches decides. | `["**"]` |

`paths` means one of two things:

- With `previews_head`, it says which files make a commit worth previewing. If
  it takes a file in the folder of an app the repository holds, the playbook
  sets up what the apps stand on, and its apply goes on to release them. A
  playbook that sets up something else names its own paths, since the default
  takes every folder.
- Without it, it names what a run reads that HQ cannot tell by itself. A commit
  that changes none of those files leaves the playbook as adopted.

The rest comes from Ansible's own files:

- **Title:** the first play's `name`.
- **Preconditions and verification:** the names of the
  `ansible.builtin.assert` tasks in `pre_tasks` and in `post_tasks`. A playbook
  that changes something needs both.
- **Inputs:** the argument specs of the roles its plays list. Each input is a
  scalar or a list of scalars. A text input needs its `choices` in the spec, or
  its bound in the sidecar.

No input may have the name of a setting that chooses what runs, where or as
whom (`automation_manifest.EXECUTION_FIELDS`): `inventory`, `limit`, `tags`,
`become` and the like. Those come from the adopted playbook and HQ's records,
never from the caller.

### From a finding

A playbook that `fixes` a rule is offered on a finding of it, on a machine the
playbook can reach. One that destroys never is. One with a required input is
offered only where the rule leaves its fix to a playbook, and there the reader
fills the form; otherwise the workflow that supplies the input runs it.

A playbook that `investigates` a rule is offered with the machine chosen. HQ
fills the inputs that have these names, where the finding names one of each
(`findings.model.LookInto`):

| Input | Filled with |
| --- | --- |
| `service_unit` | a systemd service's full name |
| `mount` | where a filesystem is mounted |
| `revision` | the merge commit an app update waits to be applied at |

It is not offered while it has an optional input the finding does not fill,
since its default would read something other than what the finding is about.

## What a playbook may state

A run reports what `ansible.builtin.set_stats` sets with `per_host: false`. HQ
takes two names and drops every other:

- `result`: one text, or one for each machine by name. It is what the run says
  it found or did. A run that sets none is said by its verification.
- `readings`: `{machine: {kind: [record]}}`, for the kinds its sidecar names.

A kind must be one HQ has words for: a reading a sweep takes
(`ObservationSpec`), or a playbook's own (`StatedKind`), which are
`apps.pull` and `apps.receipt` ([Approving an app
update](#approving-an-app-update)) and `host.recap`. A sidecar that names
another is refused.

Where a kind is read only by a run (`ObservationSpec.read_by` is `run`), HQ
runs the playbook itself, on that reading's clock, on every machine it reaches.
That needs a read with no required input. The playbook keeps no schedule.

A text is at most 500 characters, and one run's readings at most 65,536 bytes
(`RunStated`, `StatedText` and `StatedBytes` in `run_outcome.py`). The worker
keeps one machine's records of one kind whole or leaves them out and says so.

### The recap

`host.recap` is one record for each machine Ansible played: `host`, and
Ansible's own `changed`, `failed` and `unreachable` counts. HQ decides from the
counts alone whether anything changes, so a preview that leaves a machine out
says it cannot tell. A record may also carry:

| Field | What it holds |
| --- | --- |
| `revision` | the commit the machine had |
| `changes` | a list of `{change, name, said}`, `change` one of `added`, `removed`, `changed`: what changes in the playbook's own words |
| `only` | the one part of the setup every changed task belongs to; left out where there are several |
| `plays` | the parts the run plays; left out where it plays all, empty where it plays none |

A part left out of `plays` counts as already applied, so leave one out only when
the machine has it.

### What changed, whole

The output of a preview is too long for a stat. The playbook writes it as one
file per machine, named as the run's `hosts` name it, in the directory
`HQ_PREVIEW_DIR` names. One that runs Ansible on the machine fetches its log
there with `ansible.builtin.fetch`, `flat: true` and `check_mode: false`. All
the files of a run together are at most 4 MiB, each kept whole or left out. The
run's page draws them under **Changes**, and the `runs` read carries them.

### A task that waits for a unit

A task that polls a systemd unit with `until:` shows the line the unit writes
about itself (`STATUS=`, sd_notify(3)) while it waits. Any other polling task
reads as started until it ends.

```yaml
- name: Start the example backup
  ansible.builtin.command: systemctl start --wait example-backup.service
  async: 1800
  poll: 0
  register: example_backup
  changed_when: true

- name: Follow the example backup
  ansible.builtin.systemd_service:
    name: example-backup.service
  register: example_unit
  until: example_unit.status.ActiveState != "activating"
  retries: 600
  delay: 3
  check_mode: false

- name: Read how the example backup ended
  ansible.builtin.async_status:
    jid: "{{ example_backup.ansible_job_id }}"
  register: example_ended
  until: example_ended is finished
  retries: 600
  delay: 3
```

- Read how the unit ended from the last task, never from `status.Result`:
  systemd drops a unit as it ends, and a dropped one answers `success`.
- Make `retries` times `delay` cover the longest the unit runs.
- `check_mode: false` has the poll read the unit in a preview too. Give it to
  all three tasks only where a preview starts a unit that applies nothing.

## Checking a repository

A repository checks its own commit with the code HQ's adoption runs: the
worker's scan, then HQ's judgment of it (`automation_adoption.refusals`). From
a checkout of HQ:

```sh
mise run playbooks:check <checkout>
```

It reads every file git would commit and exits 1 with each reason, in the
Playbooks page's words. It cannot check the commit's signature, which GitHub
says only of a pushed commit. Run it in the repository's CI, so a commit HQ
would refuse fails before it merges.

## Scanning

HQ scans the repository each time its default branch moves, at once on a push
and otherwise once its next reading shows a new head
(`automation_sources.scan_when_due`). A failed scan is tried again the next day.

The worker fetches the commit and runs nothing of it (`hq_runner/catalog.py`).
It reports each playbook with its sidecar as parsed, every file with its git
object id, whether GitHub verified the commit's signature, and each machine and
profile it has a login for. HQ stores the report and judges it each time it is
read, so the verdict is always the running release's.

What the scan refuses is a problem of that playbook alone. Write a playbook so
that:

- each file it reaches parses, and each role is in `roles/`;
- each task names its module in full, from `ansible.builtin` or a collection
  the worker ships (`hq_runner/collections.yml`). A short name,
  `ansible.legacy` and a name Ansible only redirects are refused;
- a read escalates nowhere it reaches, by a `become` keyword or an
  `ansible_become` variable. `become: false` is allowed.

A file named only by a template is not read. A module in it that the worker does
not ship stops the run before its first task.

## Adopting

**Adopt** makes a scanned commit's changes the playbooks HQ runs
(`hq/platform/application/automation_adoption.py`): one playbook's change, or
every one HQ can adopt. **Reject** sets one change or the whole scan aside, and
the playbooks stay as adopted. Both are on the Playbooks page and on the audit
entry of the scan, where **View diff** shows each change file by file. Only a
person does either: an agent's request is refused, never held
(`security.HELD_ONLY_AT`).

HQ refuses the whole commit where GitHub did not verify its signature, or where
it holds an `ansible.cfg` or a directory Ansible loads code from. Any other
problem keeps only its own playbook from being adopted.

HQ marks each way a change lets a run do more: more machines or kinds of record,
a higher effect, another privilege, a preview at every commit, a new playbook
that does more than read, and a read whose files changed. A changed read is
marked because it runs with nobody asked again.

Each playbook keeps the commit it was adopted from, and a run uses that commit's
files alone. So adopting one playbook leaves the others as they were. A commit
asks for a playbook's adoption only where it changes a file HQ binds to it:

- its sidecar, its playbook and every file of the roles its plays list;
- each file its plays name (an import, an include, `vars_files`), and every
  file of the roles those name or depend on;
- files its `paths` take that no playbook runs. A playbook with
  `previews_head` has `group_vars/` and `host_vars/` beside it instead.

HQ cannot see a file that only a lookup or a template names. For a playbook with
`previews_head`, put such a file in a role it lists. Elsewhere a change to it
asks for no adoption, and runs keep reading the old one.

Adopting a changed playbook ends every held run of it, which its card says
beforehand. Adopting a changed read that states a reading runs it again on its
machines, if the adopter may run it.

## Running

Each adopted playbook has a command, `automation.<id>.run`
(`automation_runs.py`), so a grant or a rule names playbooks one by one. A read
needs `read`. Anything else needs `manage_infrastructure`, and an agent's
request for it waits for a person every time; no agent rule lifts that.

| Field | What it takes |
| --- | --- |
| `hosts` | machines, by their name or an alias in HQ |
| `parameters` | the playbook's inputs |
| `correlation` | your own id to find the run by, up to 200 characters with no space or comma |
| `reason` | why it is run |
| `check` | true to preview it ([Previewing](#previewing)) |

HQ refuses any other field. It also refuses a run on a machine the playbook does
not name or has no working login to, of a disabled playbook, or while no worker
would take it. The press, the held request, its **Approve** and the queueing
all ask that one question (`automation_verdict.runnable`).

An approval is of the playbook as adopted, the validated inputs and the machines
they resolve to. If any of them changes first, the request is stale and has no
**Approve**.

### Its turn

Two runs under way never share a playbook or a machine, one it delegates to
included. A run that would waits its turn, oldest first, and its page names the
run ahead. A run of a paused or blocked agent does not start and holds up nobody
else's. The worker does one run at a time.

- The same person asking for the same run again while it waits gets that run
  back, with `queued: false`.
- HQ's own new run replaces the one HQ left waiting for the same playbook,
  machines and mode. It never ends a run someone else asked for.
- As its turn comes, a run whose playbook was adopted at another commit since,
  or whose asker may no longer run it, ends refused.
- A server's [publish](Deployment.md#sites-from-git) waits in the same queue as
  the runs that change its machine. A preview or a read does not hold it up.

`automation.run.cancel` cancels a run no worker has started. A person may cancel
any run they could ask for, an agent only its own. A run whose worker stopped
before it reported ends as unknown, unless its `retry` is `safe`: that one is
queued again.

When a run that changes something ends, however it ended, HQ reads again
everything it reads through the machines the run touched
(`automation_runs.read_moved`).

## Previewing

Set `check` on the run command and Ansible runs the playbook in check mode. A
preview is the same command, so whoever may not run a playbook may not preview
it.

Check mode is no sandbox. A module that supports it reports what it would
change, one that does not is skipped, and a task that declares
`check_mode: false` runs as it does in the apply. So:

- A preview uses the apply's login and has the apply's access.
- An agent's preview of a change waits for a person, as its run does.
- Approving a preview never queues a run that acts.
- What a preview does on a machine is what its `check_mode: false` tasks do.
  A person adopted those tasks, except where the playbook runs its repository
  at the commit it is given. There the commit's own code runs with the
  playbook's access, so HQ previews by itself only a commit it can vouch for
  ([Applying each head](#applying-each-head)).

**Apply** on a passed preview (`automation.run.apply`) runs the same playbook on
the same machines with the same inputs. It is refused once the playbook is
adopted at another commit, a newer preview replaced it, it found nothing to
change or it was rejected. It queues one run, and another only after that one
failed.

## Workflow instances

A workflow is a set of steps HQ declares once (`sequences.SequenceSpec`): an app
update, a certificate's renewal, a head applied, a run pressed from a finding.
Each time through one is an instance, named `<workflow>:<key>`, with a page at
an address that never changes. One instance of a workflow and key is open at a
time. A record that is its own instance, such as a certificate, uses its
record's page.

Notifications, the dashboard and an agent read each instance as one row: its
finding, its held requests and its work together. The row stays for fifteen
minutes after the instance ends. Runs lists every instance.

Each operation and each held request is a step of one instance at most. HQ
decides which (`instances.filed_for`):

- A call may name its instance. HQ's own links do, and an agent takes the
  `instance` and the whole call from the `sequences` read. The call is refused
  unless that instance offers exactly that press to that caller now.
- A call that names none is filed under the one instance that offers it, and
  under none where several do.
- A press that is a step of a workflow works only where an instance offers it.

Filing grants nothing. Who may make the call and whether it waits for a person
are decided as for any call. A held request that belongs to no other workflow is
an instance of its own, `change`. An instance shows a held request only to a
reader who may read it.

To declare a workflow, build a `SequenceSpec`: each field says what it takes, and
a declaration that leaves a failure unsaid is refused as it loads.

## Applying each head

A playbook with `previews_head` reaches its machines in two moves: HQ previews
each new commit of the default branch, and a person applies it. Its steps
(`automation_heads.HEAD`) are Preview approval, Preview, Apply approval, Apply,
Adopt, Release and Caddy files. A step with nothing to do is left out.

**Preview.** HQ asks for one preview for each head that changes one of the
playbook's `paths`, once that commit is scanned. It runs the playbook as adopted
now, whatever the commit changes of it. HQ asks by itself only where every move
of the branch, since a commit the playbook last ran at, merged a pull request
and was made or decided by an active person who may run the playbook
(`head_moves.judged`). HQ reads the moves from GitHub's activity list, never
from an event. A push, an app's merge, a stranger's merge or a gap in the list
leaves the head waiting for a person's **Preview**, with the reason. An agent
may not run it at such a head until a person approves.

**Apply.** Where the preview says something would change, or cannot tell, the
head waits for **Apply** and raises a finding. The page shows what changes on
each machine and which commits come with it. One press or one approval covers
everything the page names:

- the run, on the machines and inputs previewed;
- the changes the commit makes to HQ's own playbooks, adopted once the run
  succeeds;
- the release of the commit's apps, on each machine that has one to release,
  after that;
- the Caddy files that wait on each server of the repository
  ([Sites from git](Deployment.md#sites-from-git)), loaded last.

The person needs the capability for each. A change to the preview, a playbook,
a machine, a commit to release or a file that waits stales a held request. The
release is refused, with the reason on its step, where the run failed, a
playbook was adopted anew by anyone else, a commit the approval did not name
would be released, or the person may no longer run it.

A failed apply adopts nothing, and the same press is offered again. A failed
release raises the finding until a later run applies its commits. A head that
leaves nothing to change on the machines but changes HQ's playbooks waits for
**Adopt** alone.

**Reject** (`automation.run.reject`) turns the head down with a reason. A rule
may let an agent press it, which none can for **Apply**. HQ then previews that head
no more and refuses to apply its preview until a newer head is previewed. A newer
head replaces one nobody approved.

**A firewall path** changed in HQ is the one thing applied with no second press,
as the person who changed or approved it. The preview must say that this path on
its machine is all that changes, and that nothing else is adopted, released or
under way. Otherwise the head waits for a person, with the reason
(`firewall_setup.waits_because`).

Until a worker starts to apply a firewall path or a site changed in HQ, its page
offers **Undo**, which cancels the apply and puts the file back in git
(`change_flow.Landed`).

Security properties:

- HQ runs the playbook as adopted, with its machines, privilege and inputs. A
  changed playbook runs nowhere until a person adopts it.
- What is adopted is the set whose digest the person was shown. A person who
  lacks the capability to adopt is refused, never given a narrower approval.
- A run acts on the commit it names, a preview's too. The playbook itself must
  refuse, on the host, a commit it does not trust.

## Approving an app update

One press merges an app update's pull request and then applies it where the app
runs (`app_update.approve` in `app_update_approval.py`). It needs one adopted
playbook that `fixes` the image-update finding and takes a `revision` input,
which is called the applier here. HQ refuses where there is none or more than
one.

Every update of a running image has one state (`app_updates.update_state`), with
one action:

| State | Action |
| --- | --- |
| A pull request is open | **Approve** |
| The default branch holds a pin, or a changed file, the container does not run | **Apply** (`app_update.apply`), at the branch's head |
| Renovate holds a branch with no pull request | **Create PR** (`app_update.open`), a dependency run of that repository |

A container's hardening finding offers **Fix** (`container.hardening.apply`). It
opens a pull request with HQ's own edit of the Compose file, and is that
update's approval: once every check on HQ's commit passes, the merge and the
apply follow. `app_update_open.py` holds its security properties.

**Approve** is refused, with the reason in place of the press, where:

- the pull request is not Renovate's or HQ's own, comes from another repository
  or does not target the default branch;
- it changes a file outside the folders of the apps it names, or HQ did not read
  every file it changes;
- its checks are not passing, GitHub cannot merge it, or its head moved;
- the applier does not run on a machine the app runs on, or that machine says
  another playbook releases the app;
- a machine still waits for its setup from an earlier commit;
- the run could not be asked now ([Running](#running)).

Before the press, HQ says what the apply reaches: the names it takes down while
containers restart, the other merged apps the same pull releases, and every
commit it applies. An approval is bound to all of that and to the head, the pins
and the applier. If any changes, a held request is stale.

What follows:

1. The controller merges at the reviewed head. It refuses a repository outside
   HQ's update plan, a fork and any branch but the default.
2. HQ queues the applier at the merge commit, on the machines the approval
   fixed, as the approver. If the merge brought a commit the approval did not
   name, nothing is applied and **Apply** asks again.
3. Where the pull request changes a file a setup's `paths` take, the release
   waits for that setup's own apply, or for its preview to find nothing to
   change.
4. HQ writes a GitHub deployment for each machine: under way as the run starts,
   then a success or a failure (`app_release_runs.ask_deployment`).

An image built on its host has no registry to ask. Any change under
`compose/<app>/` is its update.

The applier states two readings of each machine, read as `PullReceipt` and
`AppRelease` in `app_releases.py`:

- `apps.receipt`, the machine's last pull: `revision` (the one asked),
  `last_attempt`, `ok`, `unit_result` (how the pull's unit ended, in systemd's
  word) and `releases` (the apps the machine releases);
- `apps.pull`, one record for each service, once that pull is of the revision
  asked: `project`, `service`, `image`, `result`, `health` and `changed`.

A machine counts as applied only where its receipt is `ok` and its unit did not
fail. Without `releases`, HQ cannot say which commits a release applies there.

Security properties:

- Nothing runs on a host before the merge. The review is the pull request's diff
  and checks.
- Each step runs as the approver, keyed to the approval, and is refused once
  they may no longer run the playbook. Pausing or blocking an agent stops it.
- The playbook, its commit and its machines are fixed at the approval. The one
  value taken later is GitHub's merge commit, which must be 40 hex.
- The merge is asked once for each head and the apply once for each merge
  commit, so a repeated report queues nothing.
- The controller commits only a hardening edit HQ could have written
  (`compose_keys.py`), and none that gives a service a power its file does not
  (`controller/providers/compose_powers.go`).
- HQ opens a change as its GitHub App, and the person who decided merges it [as
  themselves](Single-Sign-On.md#your-github-account). Values in what it writes
  there are data: they open no mention, reference or link
  (`landings.landing_body`).

## The worker and its logins

`hq_runner/` is the worker. It ships in its own image, imports nothing of HQ and
talks to HQ only over a bridge socket. It claims work until none is left, then
exits. Its environment names everything it reads (`hq_runner/__main__.py`), and
a claim names none of it.

There is one worker for each privilege profile, and it holds only that profile's
logins. The Playbooks page shows each one, when it was last seen and the machines
it reaches. A worker HQ has never seen, or that missed two of its timer's turns,
is absent: its runs are refused, waiting ones read **Not started**, and
`automation-worker-absent` says how to set it up.

A login is an `ssh_transport` connection whose `role` is `runner`, with a
`machine` and a `profile`. A playbook with a `privilege` runs through that
profile's login. Every other runs through `read`. Give each profile its own
account on the machine, since Ansible cannot limit what `become` runs.

HQ learns the worker's logins from each scan, so a new one is seen after the
next. The worker also tries each login a playbook needs, daily, and hourly while
a machine refuses one (`automation_logins.py`). It offers the key and opens no
session. A refused login raises `login-refused` on the machine, with the
`authorized_keys` line to add, and blocks the runs that need it.

How a run is confined:

- **The commit.** The worker fetches the one adopted commit over https and runs
  only once the checkout is at it. No git hook or outside git configuration is
  read (`procedures.py`).
- **The connection.** Address, port, user, key and SSH options are pinned as
  extra vars, which outrank everything a playbook sets (`ansible.PINNED`). A
  playbook can only choose among the logins the run carries. Host keys are
  checked against the pinned `known_hosts`.
- **Escalation.** A read runs with `ansible_become` pinned to false. The `read`
  account should have no sudo, which is the boundary beneath that.
- **Inputs.** A parameter is data. Ansible never reads it as a template
  (`ansible.as_data`).
- **Code.** Ansible reads the worker's own configuration, never a project's
  `ansible.cfg`. Plugins come only from Ansible and the collections in the image,
  which `hq_runner/collections.yml` pins by commit. No setting turns off what
  Ansible loads beside a playbook, so adoption refuses a commit that carries it.
- **What it reports.** For each task and machine, its outcome, message and
  warnings, struck of the run's secrets, and never a module's whole result
  (`events.py`). HQ strikes known secret shapes again.
- **Which machines.** A run states nothing of a machine it was not asked on. The
  worker drops it, and HQ refuses a report that carries it
  (`run_outcome.hold_stated`).

`mise run smoke:runner` runs a real playbook through the worker on your own
machine, and holds these properties against the pinned Ansible.

## On the host

HQ rings a doorbell when it queues a run, and that starts
`severino-hq-automation.service`. A 15-minute timer is the fallback. Its
`hq-host automation` (`controller/host/automation.go`) asks HQ which profiles
have work and runs one container for each, one after another.

- **Where playbooks come from.** The host's `automation` entry names the
  repository and the grant that reads it. A grant with any permission above
  `read` is refused.
- **Image.** `hq-host release` verifies the worker image's signature and pulls
  it by digest. The unit runs that digest and pulls nothing.
- **Account.** The container runs as the web account with no capability, a
  read-only root, a `noexec` scratch space, and limits on memory and processes.
  The one host path it writes is its journal, on a `noexec` mount.
- **Keys.** Each container gets its own profile's keys alone, lent read-only
  from the renderer's tmpfs. No controller pass holds a runner's key.
- **Bridge.** It has its own socket, which serves the worker's claims, renewals
  and reports, says which profiles have work, and does nothing else. The
  controller's socket refuses the worker's kinds.
- **Network.** It reaches the address and port of each login lent to it, and
  public IPv4 addresses. Everything else is dropped, the LAN and the tailnet
  included. A login whose host is not an IPv4 address is not lent. A machine
  sees the connection come from the host's own address (`confinement.rules` in
  `controller/host/egress.go`).
- **Time.** Root removes the container at `AutomationBound`. A run then under
  way ends as one whose worker stopped.

A reviewed playbook's local tasks run as the worker's account. They can read its
token and its profile's keys.

A compromised worker reaches its own profile's login on each machine lent to it,
and reads the playbooks' repository for up to an hour. The containers share one
socket, so it can also claim any profile's runs and scans and misstate how they
went. It cannot run them, since it lacks their keys, and it cannot send another
kind of reading, settle a merge or report any other work.
