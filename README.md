<img src="burrow/ui/icon.svg" width="96" alt="">

# Burrow

Cold storage for your archive, in a cloud you do not have to trust.

Burrow is a Windows app that turns ordinary cloud space, today Google Drive, into a safe place for a
long-term copy of your files. Everything is locked twice on your computer before it leaves. What
arrives in the cloud is of no use to Google, or to anyone who gets into your account.

**What you see in Burrow:**

![A folder of videos in Burrow, with names, pictures and lengths](docs/screenshot.png)

**What the cloud has of the same folder:**

![The same videos in the cloud: scrambled names, unknown types and unreadable bytes](docs/in-the-cloud.png)

<sub>Drawn as a plain file list. The names, sizes and bytes are the real ones of the vault above.</sub>

## Why

Cloud storage is a cheap and easy place for one more copy of an archive: a place that survives a
broken disk, a theft or a fire at home. Many people still do not use it for what matters most,
because the provider can read the files, and so can anyone who takes over the account.

Burrow removes that reason:

- **Only you can open it.** Contents, file names and folders are encrypted with keys that never leave
  your computer unlocked. The cloud holds nothing but pieces of noise.
- **It is made for archives.** Upload a folder, let Burrow verify it, and leave it there for years.
  Once it is safe, you can free the space on your own disk and still see every file in the list.
- **It does not depend on Burrow.** With your keys, two well-known free programs can open the vault
  too, even if this one is gone by then.

## A copy you can rely on

An archive is worth nothing if it turns out to be damaged on the day you need it. A cloud folder can
list a file by name while its content is empty, so Burrow never takes "upload complete" as an answer:

- **Every piece is checked right after its upload.** Burrow asks Drive what it stored and compares
  size and MD5 with the values the encrypted piece must have. A piece that is empty, short,
  altered or missing is sent again before the upload goes on.
- **A file here is deleted only after a new check.** The hashes are compared again, and restic
  confirms that every byte of the local file is in the vault. Only then does it go to the recycle
  bin.
- **Checks do not download your files.** At most one random part of about 1 MB is fetched and
  opened with both keys. *Check* does the same at any time, also for files that exist only in Drive.
- **Damage is traced to files.** If a piece goes bad later, the files it belongs to are marked, and
  uploading them again repairs the vault.

## What it does

- **Shows where each file is**: here and in Drive, only in Drive, not uploaded, or changed here.
- **Plays videos straight from the archive** in [mpv](https://mpv.io), and fetches only the parts
  that are needed. If the line is slower than the video, it works out how much must be there first
  and shows the remaining time. The buffer on the disk stays locked.
- **Makes preview pictures** at upload time. They are stored locked and stay blurred until you point
  at them. Moving over one shows eight moments of the video.
- **Follows moved files.** Burrow finds files that were moved or renamed, asks, compares the whole
  content and corrects the record. Nothing is uploaded again.
- **Keeps folders backed up.** Choose folders here or on a network drive. What is new or changed in
  them goes up every night, in the hours and at the speed you set. The folders are only read, and
  what is deleted there stays in Drive. The earlier version of a changed file stays for 30 days, and
  if unusually many files have changed, Burrow asks before it uploads them.
- **Makes room on your disks.** Click a disk in the sidebar and say how much you need. One list shows
  what could go, from what costs you nothing (files that are safe in Drive) to what costs the most.
- **Makes videos smaller.** H.264 videos become AV1 with the same picture size and sound. The new
  file is played from start to end before it takes the place of the original. If the video is in
  Drive, the original stays there.
- **Waits by itself** when Drive is full, Google's daily limit is reached or the internet is gone.
- **Cleans up.** Cancelling an upload deletes what had gone to Drive. A scan finds leftovers that no
  file needs, and can bring them back into a folder before you delete them.
- **Speaks English and Turkish.**

## The two locks

| Layer | Method |
| --- | --- |
| Inner: [restic](https://restic.net) | AES-256 in counter mode with Poly1305 |
| Outer: [rclone crypt](https://rclone.org/crypt/) | XSalsa20 with Poly1305, file names included |
| Keys on this computer | AES-256-GCM, with a key made from your password by scrypt |

The layers use unrelated ciphers and separate random keys. Google sees the number, size and time of
encrypted pieces, and nothing else.

The vault is an ordinary restic repository behind an ordinary rclone crypt remote. The **recovery
sheet** holds the keys and the steps to open it with those two programs, without Burrow.

> [!WARNING]
> If you lose both your password and the recovery sheet, nobody can open your files.

## Install

You need Windows 10 or 11 and [uv](https://docs.astral.sh/uv/).

```powershell
git clone https://github.com/uluutku/burrow
cd burrow
.\get-tools.ps1          # restic, rclone, mpv and ffmpeg, with verified checksums
uv run burrow
```

Burrow talks to Drive through a Google app of your own, so nobody else is between you and your
files. You make it once:

1. Create a project in the [Google Cloud console](https://console.cloud.google.com) and enable the
   **Google Drive API** for it.
2. Set up the OAuth consent screen. Then set its publishing status to **In production**, because
   Google ends the access of apps in testing after a week.
3. Create an OAuth client ID of the type **Desktop app**.

At the first start, Burrow asks for the client ID, the client secret and a new password. It keeps
everything in one folder of your Drive, named `Burrow`.

### A second backup, read-only

If another computer backs up your files with restic, Burrow can show that backup in a tab of its own
and compare it with a folder here. Describe it in `%LOCALAPPDATA%\Burrow\settings.json`:

```json
{
  "language": "",
  "other_backup": {
    "name": "Home server",
    "command": ["ssh", "server", "restic", "-r", "/backup", "find", "--json", "*"],
    "folder_there": "/srv/photos",
    "folder_here": "P:\\photos",
    "health_command": ["ssh", "server", "backup-runs"]
  }
}
```

`health_command` is optional. It prints when the backup ran in the last week or so, and Burrow then
shows whether last night went well and warns when a night was missed or failed:

```json
{"runs": [{"time": "2026-01-30T03:09:00", "ok": true}, {"time": "2026-01-31T03:09:00", "ok": false}]}
```

Burrow never starts or changes that backup. If there is no answer, that counts as a problem too.

## Development

```powershell
uv run ruff check; uv run ruff format --check; uv run pyright
uv run pytest -n 8
```

The tests use the real programs with a folder in place of Drive, and need no Google account. They
damage pieces, cut off uploads, move files at the worst moment and play videos over a slow line.
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) explains how the parts fit together.

## License

[MIT](LICENSE). restic, rclone, mpv and ffmpeg are separate programs with their own licenses.
