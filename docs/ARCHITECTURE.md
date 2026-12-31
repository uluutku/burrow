# Architecture

Burrow is a Python process with a [pywebview](https://pywebview.flowrl.com) window. restic does the
backup work, and rclone is its way to Google Drive.

## The way of a file to Drive

```
file → restic → verifying proxy → rclone (crypt) → Google Drive
      1st lock                     2nd lock
```

restic splits files into parts, encrypts them and packs them into pieces of 32 or 64 MB. It sends
the pieces to a REST server, which is the **verifying proxy** (`engine/verifying_proxy.py`). The
proxy passes each piece on to rclone and answers restic only when the piece is proven to be in Drive:

1. It asks Drive for the size, the MD5 and the first 32 bytes of the stored object.
2. Those bytes hold the random nonce that rclone chose. With it, the proxy encrypts its own copy of
   the piece in the same way and gets the exact MD5 the object must have.
3. If anything differs, it uploads the piece again.

So no piece is ever downloaded to be checked. Hashes of verified objects are kept in
`vault/packs.py`, and later checks compare them with a new listing from Drive.

## Packages

| Module | Task |
| --- | --- |
| `vault/` | The formats of rclone crypt and restic, read directly. Drive access, key file, state |
| `engine/` | Runs restic and rclone, and the proxy between them |
| `jobs/` | Everything that takes long. One job runs at a time |
| `player/` | Streams videos out of the vault to mpv |
| `catalog.py`, `file_tree.py` | The list of files, compared with this computer |
| `changes.py`, `finder.py` | Notices moved, new and changed files, and prepares the questions |
| `room.py`, `program_files.py` | Finds what could make room on a disk. Changes nothing itself |
| `video_rules.py`, `shrink_plan.py`, `encoder.py` | Which videos can get smaller, and ffmpeg |
| `versions.py` | How long earlier versions of files stay in Drive |
| `keeping.py` | Decides when the kept folders are backed up |
| `backup_health.py` | Judges whether backups ran, of the kept folders and of another computer |
| `worker.py` | The queue of jobs: progress, cancelling, results |
| `open_vault.py` | Everything that exists only while the vault is unlocked |
| `application.py`, `api.py` | Unlocking and setup, and the methods the page can call |
| `ui/` | The page: plain JavaScript modules without a build step |

Lower rows may use the ones above them, not the other way round. `open_vault.py` connects them.

## Folders in Drive

```
Burrow/              every name below is encrypted
  repository/        a normal restic repository
  extras/            small helper files, all of which can be made again
```

The extras hold the list of files, the positions of video parts, and pictures. With them, the list
opens without reading the repository. They are sealed with a key that is made from both locks.

Everything on this computer is in `%LOCALAPPDATA%\Burrow`. `vault.key` holds all keys and the state
of the vault, encrypted with the password.

## Rules the code keeps

- **A file here is never touched without proof** that Drive has the same content, and that proof is
  made again at that moment.
- **The record is corrected before anything is deleted.** A moved file gets its new record first,
  and the old one goes only after the new one is verified. A crash between the two steps leaves two
  records, never none.
- **Unfinished work is noted first.** `VaultState` says what an interrupted upload or cancellation
  has to make up for at the next start.
- **Nothing readable reaches the disk** while a video plays. The buffer is encrypted, and only mpv's
  memory holds the opened picture.
- **Costs do not grow with file size** where that can be avoided. A check of 100 GB transfers about
  1 MB, and a million small files are handled in lists, not one by one.

## Making a video smaller

`jobs/shrink.py` replaces an original, so it assumes that anything can go wrong at any moment:

1. **Only own files.** Links, files with a second name, network drives and files that a cloud service
   only shows are refused. So is a file whose size or time differs from what the user agreed to.
2. **The rules** in `video_rules.py` leave alone what would lose something or hardly gain: VR, HDR,
   turned or interlaced pictures, extra tracks, and HEVC, VP9 or AV1.
3. **The new file is made elsewhere**, in `Burrow-temporary` on another disk if there is one. ffmpeg
   stops at the first damaged part of the original. Encoding ends early once less than 10% would be
   saved, and the video is not offered again.
4. **It is checked**: codec, picture size, length, sound tracks, and then it is played to the end.
5. **It is copied beside the original**, flushed to the disk and read back to compare its SHA-256.
6. **The original is looked at once more**, and `os.replace` swaps the two in one step.

The new file keeps the whole name. With another ending, there would be a moment with two files or
none, and the record in Drive would need a move. For this reason only `.mp4`, `.m4v` and `.mkv` are
converted, because these can hold AV1.

**If the video is in Drive, the original stays there.** Between steps 5 and 6, the job makes the same
full check as before a deletion, because afterwards Drive has the only original. Then it notes the
pair in `VaultState.smaller`: size and SHA-256 of the small file, size and time of the original. Only
after that is the file replaced. A crash before the replacement leaves the original here, which still
counts as the original. A crash after it leaves a small file that is known already.

Such a file has the state `SMALLER`. No upload takes it, downloads bring the original, and before it
is deleted here, its hash is compared too. Size and time are enough for the list. If only the time
differs, the hash decides. If the small file is edited, it is an ordinary changed file and goes up as
a new version, but the original then stays as an earlier version without an end.

**If the video is not in Drive**, there is no way back, and the dialog says so. The user can have the
originals uploaded first. `VaultState.originals_in_drive` notes this, so a video is left alone if that
upload did not work. A file marked as changed is not converted, because the user first has to say
which version is right. The pairs are only known on this computer. With a new key file, a small file
is an ordinary changed one.

`VaultState.shrinking` holds what the user agreed to. At the next start, the job goes on with the
videos that are left. `tests/crash.py` ends the process at each of these steps.

## Making room

The search runs beside the queue, so it works during a long upload. The page only sends back the ids
of the items it was shown. `make_room` then adds ordinary jobs: `RemoveHere` for files that are in
Drive, `ShrinkVideos`, and for folders `Upload` followed by `RemoveHere`, which makes its own proof.
Only files that were there during the search are deleted. If Burrow is closed before the last step,
the upload goes on at the next start and the files here simply stay.

## Folders that are kept

`jobs/keep.py` is an ordinary upload with another beginning. It looks at the kept folders, takes the
files that the list shows as new or changed, and hands them to the same `Uploader`.

- **The folders are only read.** Nothing is deleted in Drive because it is gone there. A changed file
  never replaces its older version at once, see below.
- **A folder that cannot be reached is not an empty one.** It is reported and tried again after ten
  minutes, and its files are listed as "disk not connected".
- **A file saved in the last three minutes waits.** So a file that changes during its upload always
  has another time afterwards. Its content is then compared, and it goes up again if it differs.
- **Everything the user starts comes first.** The job stops at once (`Worker.interrupt`), which takes
  nothing back, and goes on when the queue is empty. Locking the vault stops it in the same way.
- **What is left needs no note**, because the next look finds it. `VaultState.unfinished` stays
  empty, or an interrupted night would go on by day and at full speed.
- **Unusually many changes stop a folder.** If at least 25 files and at least a fifth of those that
  are here and in Drive have changed, nothing goes up from it before the user agrees. Malware and
  broken disks look like this. Files of which only the time differs are compared first.

The hours are in `settings.json`, because the lock screen has to know whether a backup is waiting.
The names of the folders are in the vault. The password is never stored: if the vault was locked
all night, the backup starts when it is opened. The user can choose that Burrow does not lock itself
before the night's backup is done.

## Earlier versions

A version that was replaced by hand is deleted as soon as the new one is verified; the user was told
so. A backup that runs by itself cannot ask, so its snapshots carry the tag `keeps-replaced`, and what
they replace stays for 30 days (`versions.py`). The tag is in Drive, so a list that is built anew
tells the versions apart as well.

- **The clock is not trusted.** A version goes when the clock says 30 days *and* Burrow has seen 30
  days pass. A step of more than a week counts as one day of those. So neither a clock that jumps nor
  a vault that was locked for weeks takes away the time to notice a damaged file.
- **Versions go in their order**, and only while the latest one is verified. `PruneOldVersions`
  deletes them like every other old version.
- **A new upload always counts as the newest**, even if the clock was ahead during an earlier one
  (`Uploader._time_arguments`).
- **A moved file keeps its old record** until its earlier versions have gone.

## Playing a video

Videos are uploaded in an order and piece size that suits reading them back. `vault/part_map.py`
notes where each part of a video lies inside the objects in Drive. `player/stream.py` fetches the
parts ahead of the picture, compares each one with its SHA-256 and writes it to the buffer.
`player/server.py` hands them to mpv over a local address with a random token.

`player/player.py` measures the line. If it is too slow for the video, playback starts once enough
is there to reach the end without a stop.

## Texts

Python never sends finished sentences. It sends an English template with its values, and `ui/text.js`
translates and fills it in. The English template is the key in `ui/tr.json`. `tests/test_texts.py`
fails if a text has no translation.

To add a language, add its table and one line in `LANGUAGES`.

## Vaults of the first version

The program was called Kasa before version 2. `legacy.py` reads its key file, which stays unchanged,
and `recovery.py` reads its recovery codes. Such a vault keeps its old folder names in Drive.
