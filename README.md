# Burrow

A Windows app that keeps your files in your own Google Drive, locked twice before they leave the
computer, and that **proves each upload arrived** before it calls a file stored. Videos in the
vault can be watched directly from Drive.

![A folder of videos in Burrow](docs/screenshot.png)

## Why

A cloud folder can list a file by name while its content is empty or damaged. Burrow never takes
"upload complete" as an answer:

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
- **Plays videos from Drive** in [mpv](https://mpv.io), and fetches only the parts that are needed.
  If the line is slower than the video, it works out how much must be there first and shows the
  remaining time. The buffer on the disk stays locked.
- **Makes preview pictures** at upload time. They are stored locked and stay blurred until you point
  at them. Moving over one shows eight moments of the video.
- **Follows moved files.** Burrow finds files that were moved or renamed, asks, compares the whole
  content and corrects the record. Nothing is uploaded again.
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
    "folder_here": "P:\\photos"
  }
}
```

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
