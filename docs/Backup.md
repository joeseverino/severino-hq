# Backup

HQ's state is six things:

1. The SQLite database (`SEVERINO_DATABASE_PATH`).
2. Uploaded receipt files (`SEVERINO_MEDIA_ROOT`).
3. Generated exports (`SEVERINO_EXPORTS_ROOT`), which can be regenerated from
   the database.
4. The controller's sealing seed (`/opt/apps/severino-hq/secrets/seal/`),
   without which no value HQ sealed to the controller can be opened
   ([Secrets](Secrets.md#sealing-to-the-controller)).
5. HQ's signing key ([Security](Security.md#signing-key)).
6. The connections this machine keeps, on a host with no 1Password
   ([Secrets](Secrets.md#kept-on-this-machine)).

## The backup

`hq-host backup` ([`controller/host/backup.go`](../controller/host/backup.go))
asks Docker where HQ's volumes are. It snapshots the live database with
SQLite's `VACUUM INTO`, so a write in progress cannot tear it, and checks the
snapshot's integrity. It then archives the snapshot with the uploads, the
exports and the secrets a restore cannot get elsewhere:

| In the archive | What | Left out |
|---|---|---|
| `severino.sqlite3`, `media/`, `exports/` | the snapshot, the uploads, the exports | never |
| `seal/` | the sealing seed | before the controller has made one |
| `django.key` | the signing key | where the host's vault item holds the same key |
| `connections/` | what each kept connection holds, decrypted | on a host that reads its connections from 1Password |

A kept connection that does not decrypt costs the archive that connection
alone. The archive is written without it, then the unit fails and names it.

The archive is encrypted as it is written, in process with
[age](https://age-encryption.org)'s own library, so no plaintext archive is
written. The archive is `severino-hq-<UTC timestamp>.tar.gz.age` in
`/srv/severino-hq/backups`, mode `0640` with the web group (the controller
reads it for the [off-site copy](#the-off-site-copy)), and appears whole or
not at all. The host needs `sqlite3`.

So a restore, onto a new machine too, needs no secret entered again. An
identity that opens an archive therefore opens every secret HQ holds, and signs
as HQ: keep it as you keep those secrets.

### Enabling it

```sh
sudo hq-host backup --key
```

It makes the key, prints the identity that opens the archives once, writes the
key's recipient to `/etc/severino-hq/backup.env` and makes the first archive.
Keep the identity off the host.

`severino-hq-backup.timer` then runs it nightly as root and keeps 30 days of
archives, and of the databases an unfinished deploy set aside
([Deployment](Deployment.md)). Until that file is there each run is skipped,
which fails nothing, and Get started offers to back HQ up.

Every archive is encrypted, and only to post-quantum hybrid recipients
(`age1pq1...`, ML-KEM-768 with X25519). A run with a classic `age1...` X25519
one is refused before anything is written. To use a key of your own, made
with `age-keygen -pq` (age 1.3 or later), or another retention, write the file
yourself, root-owned, mode `0600`, more than one recipient separated by commas:

```sh
SEVERINO_BACKUP_AGE_RECIPIENTS=age1pq1...
SEVERINO_BACKUP_RETENTION_DAYS=30
```

When the key is replaced, keep the previous identity until the last archive
encrypted to it ages out, `SEVERINO_BACKUP_RETENTION_DAYS` after the change.

A missing database fails the run instead of skipping it.

`controller/host/restore_test.go` is the restore drill, which CI runs on every
pull request: a backup, then a crash that leaves SQLite's log, later uploads
and other secrets, then the restore, whose result is compared with the
backup's. The Molecule scenario restores one with systemd's own encryption, on
a machine whose key is another.

Back up the snapshot, never the live `.sqlite3` file.

## The off-site copy

A local archive is not an off-host backup. HQ copies each one to a
[Cloudflare R2](https://developers.cloudflare.com/r2/) bucket under a
retention lock, through the optional `r2` connection
([Connections](Connections.md#cloudflare-r2-backups)).

The backup unit, which holds the plaintext, has no network. Root makes the
archive readable by the web group before it appears, and lends the newest one,
read-only, to each applying controller pass (`lendArchive` in
`controller/host/controller.go`). The controller, which never sees plaintext,
lists the bucket. When the bucket lacks the archive and the connection
manages, it uploads it with `If-None-Match: *`, then lists the bucket again
(`controller/providers/r2.go`). That listing is the `r2.backup` reading: the
newest archive's key, size and upload time, and how many the bucket keeps,
shown on the connection's page and beside HQ's jobs on its own page. The
upload and the pages agree because they read the same listing. An archive
arrives on the first applying pass after the nightly run. The finding
`offsite-backup-late` raises once two of the backup timer's runs, each up to
its randomized delay late, pass with no newer copy, or with none at all once
the connection has been set up that long (`findings.backup`, reading the
timer's own `OnCalendar` and `RandomizedDelaySec`).

What holds:

- Only ciphertext leaves the host. The controller is lent one file whose name
  is an archive's, and refuses to upload any other.
- The web group reading an archive opens nothing: the identity stays off the
  host.
- The token on the host is an R2 Object Read & Write token scoped to the one
  bucket. It cannot read another bucket or change a bucket's configuration.
- The bucket lock refuses an overwrite or delete of an object until its
  retention passes, even for that token, and a blocked request fails with
  `409 ObjectLockedByBucketPolicy`. A lock takes precedence over lifecycle
  rules ([bucket locks](https://developers.cloudflare.com/r2/buckets/bucket-locks/)),
  so a stolen token cannot destroy what the bucket holds.
- The token that can change the lock (Admin Read & Write) is never on the
  host. Make the bucket with it on the operator's machine, then revoke it or
  keep it there.

Requests are signed with the AWS SDK's SigV4 signer alone
(`github.com/aws/aws-sdk-go-v2/aws/signer/v4`), which adds a fraction of the
weight its S3 client would. One `PUT` carries an archive, up to R2's 5 GiB
single-upload limit.

### Setting it up

Once, on the operator's machine, with
[Wrangler](https://developers.cloudflare.com/workers/wrangler/) signed in to
the account (`<bucket>` is a name of your choosing):

```sh
npx wrangler r2 bucket create <bucket> && npx wrangler r2 bucket lock add <bucket> keep --retention-days 90 --force && npx wrangler r2 bucket lifecycle add <bucket> expire --expire-days 91 --force
```

The lock keeps each copy for 90 days, and the lifecycle rule removes it the
day after. Then, in the dashboard under R2, Manage API tokens, create an
Object Read & Write token for that bucket alone. Store its Access Key ID,
Secret Access Key, the account's S3 endpoint
(`https://<account id>.r2.cloudflarestorage.com`) and the bucket as the item
[Connections](Connections.md#cloudflare-r2-backups) describes, with `manages`
set to `1`. The next controller pass probes the bucket, and the one after the
nightly backup uploads its archive.

To restore from the bucket, fetch an archive and follow [Restore](#restore):

```sh
npx wrangler r2 object get <bucket>/severino-hq-<timestamp>.tar.gz.age --file severino-hq-<timestamp>.tar.gz.age --remote
```

## Restore

Decrypt the archive where its key is, with age 1.3 or later, which reads
post-quantum identities, and send it to the host:

```sh
age -d -i severino-backup.key severino-hq-<timestamp>.tar.gz.age | ssh <host> 'umask 077; cat > restore.tar.gz'
```

Then, on the host, which runs a release at least as new as the archive's:

```sh
sudo hq-host restore restore.tar.gz
```

An archive older than release 482426e2 needs one step first, since later
releases hold HQ's tables as one migration each and refuse a database that
ran only some of the ones they replace. Extract the archive to a directory, run
`python manage.py migrate` from that release's image on the database in it, and
restore the directory, holding only the files it came with. Until then the
restore refuses it and changes nothing.

It takes the directory an archive was extracted to as well. It either puts
back exactly what the archive holds, or changes nothing and says why
([`controller/host/restore.go`](../controller/host/restore.go)). While HQ still
serves, it checks the archive and has the installed release migrate its
database. It says when the archive's last act was and asks you to type
`restore`. Then it stops HQ, puts the archive's state in its place and starts
HQ. If HQ does not serve it, what was there before goes back. A playbook
that is running is never cut off: the restore refuses until it ends.

A restore cut off part way, as by a power cut, is put right by running it
again: it asks, puts back what HQ held before the cut restore, then restores.

What the archive held waiting or under way ends on Runs as "HQ was restored
from a backup". Every agent is paused and everyone signed out, since HQ may
have shut one out after the archive was made: read the Agents page, then
resume them there. HQ then applies what it declared at the archive's moment
over anything changed since.

Each connection in the archive is encrypted again for the machine the restore
runs on. A host whose `host.json` names `connect` reads its own from its vault,
so it leaves those in the archive out, says so, and restores the rest.

An archive leaves out what is uploaded again (the exports an extension reads,
beside the database) and what the host holds or makes itself (`host.json`, the
vault's secrets, certificates, HQ's sign-in keys).

Delete `restore.tar.gz` afterwards: it is every secret HQ holds, in the clear.
