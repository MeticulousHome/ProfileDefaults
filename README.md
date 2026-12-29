# Profile Defaults

The templates a user can create a profile from: the list behind the `+` on the Dial and in the
app, which the machine serves at `GET /api/v1/profile/defaults` as
`{"default": [...], "community": [...]}`.

This repository is where those templates are written. Every change goes through a pull request.
CI validates it and, once it is on `main`, publishes one versioned manifest per release channel.
Machines and apps read the published copy, never this branch.

A template only affects profiles created from it afterwards. A profile a user already created
from a template is theirs: no change or removal here ever touches it.

## Layout

| Path | What it is |
| --- | --- |
| `catalog.json` | The index: which templates exist, in which order, on which channels. |
| `profiles/<name>.json` | One template per file, a complete profile that passes the [espresso profile schema](https://github.com/MeticulousHome/espresso-profile-schema). |
| `images/<name>.png` | Artwork. A profile points at its artwork by the MD5 of the file. |
| `tools/catalog.py` | Validates the catalog and builds the published tree. |
| `tests/` | Tests for the tool. |

File names are lowercase letters, digits and dashes.

## `catalog.json`

```json
{
  "schema": 1,
  "channels": ["stable", "beta", "nightly"],
  "allow_empty": [],
  "templates": [
    {
      "file": "profiles/simple.json",
      "bucket": "default",
      "channels": ["stable", "beta", "nightly"],
      "seed": false
    }
  ]
}
```

The order of `templates` is the order the user sees, within each bucket. Simple stays first: see
[Rules that never bend](#rules-that-never-bend).

| Field | Meaning |
| --- | --- |
| `file` | The profile file. Every file in `profiles/` must be listed exactly once. |
| `bucket` | `default` or `community`: the list of the `+` screen the template appears in. |
| `channels` | The release channels that get the template. An empty list parks it: the file stays in the repository and is published nowhere. |
| `seed` | `true` also places the template in the profile list of a new machine, in this order, the first one selected. See [Choose what a new machine starts with](#choose-what-a-new-machine-starts-with). |
| `min_backend` | Optional. Lowest backend version that may show the template, as dotted numbers (`"0.2"`). Older machines skip the entry. Leave it out, or `null`, for no requirement. Anything else fails, an empty string included: the backend would hide the entry on every machine. |
| `min_firmware` | Optional. Same, for the ESP32 firmware version (`"1.4.2"`). |
| `waive` | Optional. Rules this entry is excused from. Only `short-description-length` can be waived. No template uses it today; do not use it for a new template. |

Top level:

- `channels`: the channels a manifest is published for. A machine on any other channel uses
  `stable`. A new channel needs two things outside this repository. Before the merge, the mirror
  has to accept the name: it refuses an index that lists a channel it does not know, and then
  no channel gets the publish. Before a machine can read it, the backend and the app have to know
  the name: until they do, they use `stable` for it.
- `allow_empty`: channels that are allowed to have no templates at all. Normally empty; see
  [Retire a template](#retire-a-template).

## Common changes

### Add a template

1. Save the profile as `profiles/<name>.json`. Give it a new `id` (a UUID, in lowercase) and a `name` that no
   other template on the same channels has. Fill `display.shortDescription` (72 characters at
   most) and `display.description`.
2. Put the artwork in `images/<name>.png` and set `display.image` to
   `/api/v1/profile/image/<md5>.png`, where `<md5>` is the MD5 of the PNG file
   (`md5sum images/<name>.png`, or `Get-FileHash -Algorithm MD5` in PowerShell). The path is the
   one the machine serves the picture at; keep it exactly like that.
3. Add an entry to `catalog.json` at the position it should appear, after Simple. Start with
   `"channels": ["nightly"]`.
4. Run `python tools/catalog.py validate` and open a pull request.

### Change a template

Edit the profile file and keep its `id`. The next publish delivers the new content to every
channel the template is on. If the artwork changes, `display.image` changes with it, because the
MD5 is different.

To try a change on `nightly` while `beta` and `stable` keep the current content: copy the file
under a new name with the same `id`, list the copy on `nightly` only, and take `nightly` off the
original entry. An `id` may appear in two files as long as they never share a channel. To promote
the change, move the copy's content into the original file, restore its channels and delete the
copy.

### Choose what a new machine starts with

Set `"seed": true` on the templates a new machine opens with. On its first start, a machine that
has no profile and never loaded one saves them as the user's profiles, in catalog order. It
happens once: a machine already in use never gets them, one the user deletes does not come back,
and a factory reset starts over.

- A new machine has not been online yet, so it seeds the snapshot of this catalog that its OS
  image ships. A change here reaches new machines when meticulous-backend refreshes that snapshot
  (`packaging/refresh_profile_catalog.py`) and an image is built with it.
- Do not put `min_firmware` on a seeded template: the machine may not know its firmware yet when
  it seeds, and then leaves the template out.

### Promote between channels

Add the channel to the entry's `channels`. The usual path is `nightly`, then `beta`, then
`stable`. Before `stable`, check whether the template needs a backend or firmware that not every
machine has, and set `min_backend` or `min_firmware` if so.

### Retire a template

Remove the channels from its entry (`"channels": []`) to park it, or delete the file and its
entry. Machines on those channels drop it from the `+` list on their next update. Profiles users
created from it stay as they are.

To leave a channel with no templates at all, also add the channel to `allow_empty`. Without
that, CI fails, so a channel is never emptied by accident. The manifest then carries
`"default": []` and `"community": []`, which is how a machine tells "nothing" from "no answer".
The backend keeps a built-in Simple as last resort for that case.

### Rules that never bend

- A template keeps its `id` for life. To replace a template, retire it and add a new file with a
  new `id`. CI compares every file with `main` and fails when an `id` changes.
- Do not put a safety cap in a template. A limit users must never exceed belongs in firmware,
  where a profile cannot remove it.
- Simple is also compiled into the backend as the last resort. `profiles/simple.json` is the copy
  that can be corrected without an OS release; keep the two in step.
- Simple is the first template of `default` on every channel that has it. A Dial without the
  template picker does not show the list: it creates every new profile from the first template
  of `default`. With anything else first, those machines would start new profiles from that
  template instead of Simple. CI fails when a channel lists Simple anywhere else.
- Keep Simple on every channel, named exactly `Simple`. The Dial's integration tests build their
  test profile from it, by name.

## What CI checks

Every pull request runs `python tools/catalog.py validate`, which fails on any of these:

- A profile that does not pass the espresso profile schema.
- A template `id` that is not a UUID in its usual lowercase form
  (`123e4567-e89b-42d3-a456-426614174000`). Clients build file names from the `id`, so nothing
  else is ever published.
- A template on a channel without `display.shortDescription`, or with one longer than 72
  characters.
- A template on a channel with `isLast` or `temporary`, the marks the Dial puts on the last profile
  loaded. A profile exported from a Dial can carry them.
- A stage that carries a limit of its own type (a pressure stage with a pressure limit, a flow
  stage with a flow limit). The app drops such a limit, so the profile would not do what its file
  says.
- A `display.image` that is not `/api/v1/profile/image/<md5>.png`, or whose MD5 matches no file in
  `images/`. Artwork must be PNG, 1,500,000 bytes at most.
- Two templates on the same channel with the same `id` or the same `name` (ignoring case and
  spacing), across both buckets.
- A channel that has Simple anywhere but first in `default`.
- A template whose `id` differs from the same file on `main`.
- A file in `profiles/` that the catalog does not list, an unknown key or channel in the catalog,
  `min_backend` or `min_firmware` that is neither `null` nor dotted numbers (an empty string
  fails).
- A channel with no templates that is not in `allow_empty`.
- A published JSON file above 1,500,000 bytes, or more than 200 images in the published tree.

The size limits are the ones of the mirror that copies the published tree into the bucket, so a
file that is too large fails on the pull request and not after the merge.

Parked templates must pass the schema and the `id` rule. The other rules are reported for them
as warnings, so it is visible what a parked template still needs before it can go on a channel.

CI then builds the published tree and uploads it as the `catalog` artifact of the run, so a
reviewer can read exactly what the merge would publish.

## The published tree

`python tools/catalog.py build --out dist` writes:

```
dist/v1/index.json
dist/v1/<channel>/manifest.json
dist/v1/images/<md5>.png
```

`v1/index.json`:

```json
{
  "schema": 1,
  "version": 1797554313,
  "generated_at": "2026-12-18T00:38:33Z",
  "source_commit": "<40 hex>",
  "channels": ["stable", "beta", "nightly"],
  "images": [{"name": "<md5>.png", "md5": "<md5>", "bytes": 129926}]
}
```

`v1/<channel>/manifest.json`:

```json
{
  "schema": 1,
  "channel": "beta",
  "version": 1797554313,
  "generated_at": "2026-12-18T00:38:33Z",
  "source_commit": "<40 hex>",
  "default": [
    {"profile": {"...": "the full profile"}, "seed": false, "min_backend": null, "min_firmware": null}
  ],
  "community": [],
  "images": [{"name": "<md5>.png", "md5": "<md5>", "bytes": 129926}]
}
```

A manifest's `images` lists only the artwork its own profiles use; the index lists every file in
`v1/images/`. Artwork is published only while a template on some channel uses it.

The tree lives on the `published` branch of this repository, which holds `v1/` and nothing else.
Nobody commits to that branch by hand: CI replaces its content on every publish.

## How the version works

`version` is the committer time, in Unix seconds, of the commit on `main` the tree was built
from. It is the same number in the index and in every manifest of one publish, and it grows with
every publish. `generated_at` is the same instant as text and `source_commit` is that commit, so
building a commit twice gives the same bytes.

A client takes a manifest only when it is valid and its version is higher than the one it has. A
failed, missing or empty answer changes nothing on the machine.

Consequences:

- To undo a change, revert it on `main`. The revert is a new commit, so it gets a higher version
  and reaches the machines. Re-running an old publish does not roll anything back: CI refuses to
  publish a version that is not higher than the one on `published`.
- A push to `main` that does not touch `catalog.json`, `profiles/`, `images/`, `tools/` or the
  workflow does not publish, so a README fix does not make machines reload their list.

## Publishing

On a push to `main` that touches the catalog, the `Catalog` workflow:

1. Validates and builds, as on a pull request.
2. Commits the tree on `published`, on top of the previous publish, with the workflow's own
   token.
3. If the repository variable `CATALOG_SYNC_URL` is set, sends it one `POST` with a JSON body
   (`repository`, `branch`, `commit`, `version`, `source_commit`) and fails on any answer outside
   2xx. That URL is the mirror that copies `published` into the public bucket machines read.
   Without the variable the step is skipped. Re-running the job repeats the request, which is how
   to retry a sync that failed.

## Running the tool

```
python -m pip install -r requirements.txt
python tools/catalog.py validate
python tools/catalog.py build --out dist
python -m pytest tests
```

`validate` downloads the profile schema; `--schema <file>` uses a local copy instead.
