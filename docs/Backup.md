# Backup

One nightly archive holds everything a new server needs to be the HQ you had.

## The backup

`hq-host backup` ([`controller/host/backup.go`](../controller/host/backup.go))
has the running release's own image copy the live database and check the
copy's integrity, so a write in progress cannot tear it and the host needs no
SQLite. It archives the copy with the rest of HQ's state:

| In the archive | What | Left out |
|---|---|---|
| `severino.sqlite3`, `media/`, `exports/` | the database, the uploads, the generated exports | never |
| `seal/` | the controller's sealing seed, without which no value HQ sealed can be opened ([Secrets](Secrets.md#sealing-to-the-controller)) | before the controller has made one |
| `acme/` | each certificate HQ issued with its private key, and the accounts and keys the controller keeps beside them | never |
| `django.key` | HQ's signing key ([Security](Security.md#signing-key)) | where the host's vault item holds the same key |
| `connections/` | the connections this machine keeps, decrypted ([Secrets](Secrets.md#kept-on-this-machine)) | on a host that reads its connections from 1Password |

Four things are not in it:

- `host.json` and `backup.env`, which you declare. Keep both with your
  servers' own configuration.
- What a 1Password vault gives HQ, which it gives again.
- HQ's sign-in key, and a manager key the TPM holds. A new server makes its
  own, to register once more ([Single Sign-On](Single-Sign-On.md)).
- What is uploaded again: the exports an extension reads, beside the database.

A kept connection that does not decrypt costs the archive that connection
alone. The archive is written without it, then the unit fails and names it. A
missing database fails the run.

The archive is encrypted as it is written, in process with
[age](https://age-encryption.org)'s own library, so no plaintext archive
touches the disk, and only to post-quantum recipients (`age1pq1...`, ML-KEM-768
with X25519). The seed, the certificates' private keys and every other secret in
it have that one protection. So an identity that opens an archive opens every
secret HQ holds, and signs as HQ: keep it off the host, as you keep those secrets.

It is `severino-hq-<UTC timestamp>.tar.gz.age` in `/srv/severino-hq/backups`,
mode `0640` with the web group (the controller reads it for the
[off-site copy](#the-off-site-copy)), and appears whole or not at all.

### Enabling it

```sh
sudo hq-host backup --key
```

It makes the key, prints the identity that opens the archives once, writes the
key's recipient to `/etc/severino-hq/backup.env` and makes the first archive.

`severino-hq-backup.timer` then runs it nightly as root and keeps 30 days of
archives, and of the databases an unfinished deploy set aside
([Deployment](Deployment.md)). Without that file each run is skipped, which
fails nothing: Get started offers to back HQ up, and where the off-site bucket
holds a copy, a notification says backups are no longer set up.

To use a key of your own, made with `age-keygen -pq` (age 1.3 or later), or
another retention, write the file yourself, root-owned, mode `0600`, more than
one recipient separated by commas:

```sh
SEVERINO_BACKUP_AGE_RECIPIENTS=age1pq1...
SEVERINO_BACKUP_RETENTION_DAYS=30
```

When the key is replaced, keep the previous identity until the last archive
encrypted to it ages out, here and in the bucket.

## The off-site copy

A local archive is not an off-host backup. HQ copies each one to a
[Cloudflare R2](https://developers.cloudflare.com/r2/) bucket under a
retention lock, through the optional `r2` connection
([Connections](Connections.md#cloudflare-r2-backups)).

The backup unit, which holds the plaintext, has no network. It lends the newest
archive, read-only, to each applying controller pass (`lendArchive` in
`controller/host/controller.go`). When the bucket lacks the archive and the
connection manages, the controller, which never sees plaintext, uploads it with
`If-None-Match: *`, then lists the bucket again (`controller/providers/r2.go`).
That listing is the `r2.backup` reading the pages show. An archive arrives on
the first applying pass after the nightly run. The finding `offsite-backup-late`
raises once two of the timer's runs, each up to its randomized delay late, pass
with no newer copy (`findings.backup`).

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

## Restore

1. Where the archive's key is, get the archive, from the bucket if the server is
   gone (its dashboard lists them by date):

   ```sh
   npx wrangler r2 object get <bucket>/severino-hq-<timestamp>.tar.gz.age --file severino-hq-<timestamp>.tar.gz.age --remote
   ```

2. Decrypt it there, with [age](https://github.com/FiloSottile/age/releases) 1.3
   or later, and send it to the server. `severino-backup.key` is a file holding
   the identity `hq-host backup --key` printed:

   ```sh
   age -d -i severino-backup.key severino-hq-<timestamp>.tar.gz.age | ssh <host> 'umask 077; cat > restore.tar.gz'
   ```

3. On the server, which runs or is given a release at least as new as the
   archive's:

   - **A server that runs HQ:**

     ```sh
     sudo hq-host restore restore.tar.gz
     ```

   - **A new server:** put your `host.json` and `backup.env` in
     `/etc/severino-hq/` if you keep them. If `host.json` names `connect`,
     [set 1Password Connect up](Secrets.md#setting-up-1password-connect). Then do
     [Install](Install.md)'s first step and give the second the archive. No first
     account is asked for: yours is in it. If you ran an image of your own copy, name
     it here in place of the public one.

     ```sh
     sudo hq-host install --restore restore.tar.gz ghcr.io/joeseverino/severino-hq@sha256:DIGEST
     ```

   Either says when the archive's last act was, and goes on once you type
   `restore`.

4. Delete the plaintext, which is every secret HQ holds:

   ```sh
   rm restore.tar.gz
   ```

5. On a new server that signs in through Pocket ID, make its sign-in keys
   and register them, as [Single Sign-On](Single-Sign-On.md#setting-it-up) says.

6. Read the Agents page and resume your agents. Every agent is paused and
   everyone signed out, since HQ may have shut one out after the archive was
   made.

A restore puts back exactly what the archive holds, or changes nothing and
says why ([`controller/host/restore.go`](../controller/host/restore.go)). While
HQ still serves, the installed release checks the archive's database and
migrates it. Then HQ stops, the archive's state takes its place and HQ starts. If
HQ does not serve it, what was there before goes back. It refuses while a playbook
runs. One cut off part way, as by a power cut, is put right by running it again.
It takes the directory an archive was extracted to as well.

HQ then applies what it declared at the archive's moment over anything changed
since. What was waiting or under way ends on Runs as "HQ was restored from a
backup". The certificates are delivered as they were, with no new one asked of
the authority until each is due. Each kept connection is encrypted again for this
machine, or left out where `host.json` names `connect`.

An archive made by the release before is restored by the same steps. It holds no
`acme/`, so on a new server renew each certificate once in HQ.

`controller/host/restore_test.go` is the restore drill, which CI runs on every
pull request. The Molecule scenarios restore an archive with systemd's own
encryption, over an HQ whose machine has another key and, at each release, on a
server HQ was taken off.
