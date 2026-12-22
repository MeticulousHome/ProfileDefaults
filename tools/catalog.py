#!/usr/bin/env python3
"""Template catalog tool: validate the catalog, build the published tree, publish it.

    python tools/catalog.py validate              every check CI runs
    python tools/catalog.py build --out dist      write dist/v1/...
    python tools/catalog.py publish --out dist    commit dist/ on the `published` branch

README.md describes the catalog format, the rules and the published tree.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

CATALOG_FILE = "catalog.json"
CATALOG_SCHEMA = 1
PUBLISHED_SCHEMA = 1
PUBLISHED_ROOT = "v1"
BUCKETS = ("default", "community")
FALLBACK_CHANNEL = "stable"
PROFILE_SCHEMA_URL = (
    "https://raw.githubusercontent.com/MeticulousHome/espresso-profile-schema/main/schema.json"
)
SHORT_DESCRIPTION_MAX = 72
# What the Dial adds to the profiles it holds to mark the last one loaded. A
# template exported from a Dial can carry them; on a machine that never loaded a
# profile, the Dial then shows "Last" on it.
DIAL_MARKS = ("isLast", "temporary")
WAIVABLE_RULES = ("short-description-length",)

CATALOG_KEYS = {"schema", "channels", "allow_empty", "templates"}
ENTRY_KEYS = {"file", "bucket", "channels", "seed", "min_backend", "min_firmware", "waive"}
CHANNEL_NAME = re.compile(r"[a-z][a-z0-9-]*")
PROFILE_PATH = re.compile(r"profiles/[a-z0-9][a-z0-9-]*\.json")
IMAGE_FILE_NAME = re.compile(r"[a-z0-9][a-z0-9-]*\.png")
# The path the machine serves artwork at. Profiles keep it as is.
IMAGE_REFERENCE = re.compile(r"/api/v1/profile/image/([0-9a-f]{32})\.png")
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# The backend compares minimum versions number by number; anything else,
# an empty string included, hides the entry on every machine.
VERSION_STRING = re.compile(r"[0-9]+(\.[0-9]+)*")
# Clients build file names from a template id, so only this exact form is ever
# published. The profile schema asks for `format: uuid`, which not every
# validator asserts.
TEMPLATE_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# The mirror that copies the published tree into the bucket rejects anything
# beyond these, and they are tighter than what the backend accepts (2 MiB per
# manifest, 4 MiB per image, 256 images).
MAX_JSON_BYTES = 1_500_000
MAX_IMAGE_BYTES = 1_500_000
MAX_IMAGES = 200
# A Dial without the template picker creates every new profile from the first
# template of `default`, and that has to stay Simple.
SIMPLE_ID = "f5db85cc-ab0d-4c81-aee8-bcac7da77141"
SIMPLE_NAME = "Simple"
# A committer date further ahead than this is a wrong clock, and publishing it
# would force every later version above it.
MAX_CLOCK_SKEW_SECONDS = 300


class Report:
    """Errors fail the run, warnings do not."""

    def __init__(self) -> None:
        self.errors: list[tuple[str, str]] = []
        self.warnings: list[tuple[str, str]] = []

    def error(self, where: str, message: str) -> None:
        self.errors.append((where, message))

    def warn(self, where: str, message: str) -> None:
        self.warnings.append((where, message))

    def emit(self, stream=sys.stderr, warnings: bool = True) -> None:
        annotate = os.environ.get("GITHUB_ACTIONS") == "true"
        for level, items in (("warning", self.warnings if warnings else []), ("error", self.errors)):
            for where, message in items:
                print(f"{level}: {where}: {message}", file=stream)
                if annotate:
                    path = where.split(" ", 1)[0]
                    print(f"::{level} file={path}::{where}: {message}", file=stream)


@dataclasses.dataclass(frozen=True)
class Image:
    path: str
    md5: str
    data: bytes

    @property
    def name(self) -> str:
        return f"{self.md5}.png"

    def record(self) -> dict:
        return {"name": self.name, "md5": self.md5, "bytes": len(self.data)}


@dataclasses.dataclass
class Template:
    file: str
    bucket: str
    channels: list[str]
    seed: bool
    min_backend: str | None
    min_firmware: str | None
    waive: frozenset[str]
    profile: dict | None


@dataclasses.dataclass
class Catalog:
    root: Path
    channels: list[str]
    allow_empty: list[str]
    templates: list[Template]
    images: dict[str, Image]

    def in_channel(self, channel: str) -> list[Template]:
        return [t for t in self.templates if channel in t.channels]


# --- reading ---------------------------------------------------------------


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict:
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key {key!r}")
        result[key] = value
    return result


def _reject_constant(name: str) -> None:
    raise ValueError(f"{name} is not valid JSON")


def parse_json(data: bytes) -> object:
    """Strict JSON: UTF-8, no byte order mark, no duplicate keys, no NaN or Infinity."""
    return json.loads(
        data.decode("utf-8"),
        object_pairs_hook=_reject_duplicate_keys,
        parse_constant=_reject_constant,
    )


def _is_string_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def load_catalog(root: Path, report: Report) -> Catalog | None:
    """Read catalog.json, the profiles it lists and the artwork. None when the
    catalog file itself cannot be used."""
    try:
        raw = parse_json((root / CATALOG_FILE).read_bytes())
    except (OSError, ValueError) as error:
        report.error(CATALOG_FILE, f"cannot be read: {error}")
        return None
    if not isinstance(raw, dict):
        report.error(CATALOG_FILE, "must be a JSON object")
        return None
    for key in sorted(set(raw) - CATALOG_KEYS):
        report.error(CATALOG_FILE, f"unknown key {key!r}")
    if raw.get("schema") != CATALOG_SCHEMA:
        report.error(CATALOG_FILE, f'"schema" must be {CATALOG_SCHEMA}')

    channels = raw.get("channels")
    if not _is_string_list(channels) or not channels:
        report.error(CATALOG_FILE, '"channels" must be a non-empty list of channel names')
        return None
    for channel in channels:
        if not CHANNEL_NAME.fullmatch(channel):
            report.error(CATALOG_FILE, f"channel name {channel!r} must be lowercase letters, digits and dashes")
    if len(set(channels)) != len(channels):
        report.error(CATALOG_FILE, '"channels" lists a channel twice')
    if FALLBACK_CHANNEL not in channels:
        report.error(CATALOG_FILE, f'"channels" must include {FALLBACK_CHANNEL!r}: machines on an unknown channel use it')

    allow_empty = raw.get("allow_empty", [])
    if not _is_string_list(allow_empty):
        report.error(CATALOG_FILE, '"allow_empty" must be a list of channel names')
        allow_empty = []
    for channel in allow_empty:
        if channel not in channels:
            report.error(CATALOG_FILE, f'"allow_empty" names {channel!r}, which is not a channel')

    entries = raw.get("templates")
    if not isinstance(entries, list):
        report.error(CATALOG_FILE, '"templates" must be a list')
        return None

    templates: list[Template] = []
    listed: set[str] = set()
    for position, entry in enumerate(entries):
        file = entry.get("file") if isinstance(entry, dict) else None
        if isinstance(file, str):
            if file in listed:
                report.error(file, "listed twice in catalog.json")
                continue
            listed.add(file)
        template = _load_entry(root, entry, f"{CATALOG_FILE} templates[{position}]", channels, report)
        if template is not None:
            templates.append(template)

    profiles_dir = root / "profiles"
    if profiles_dir.is_dir():
        for path in sorted(profiles_dir.rglob("*")):
            relative = path.relative_to(root).as_posix()
            if path.is_file() and relative not in listed:
                report.error(relative, "is not listed in catalog.json (list it with no channels to park it)")

    return Catalog(root, channels, allow_empty, templates, _load_images(root, report))


def _load_entry(root: Path, entry: object, where: str, channels: list[str], report: Report) -> Template | None:
    if not isinstance(entry, dict):
        report.error(where, "must be a JSON object")
        return None
    file = entry.get("file")
    if not isinstance(file, str) or not PROFILE_PATH.fullmatch(file):
        report.error(where, '"file" must look like profiles/<lowercase-name>.json')
        return None
    where = file
    usable = True
    for key in sorted(set(entry) - ENTRY_KEYS):
        report.error(where, f"unknown catalog key {key!r}")

    bucket = entry.get("bucket")
    if bucket not in BUCKETS:
        report.error(where, f'"bucket" must be one of {", ".join(BUCKETS)}')
        usable = False

    entry_channels = entry.get("channels")
    if not _is_string_list(entry_channels):
        report.error(where, '"channels" must be a list of channel names (empty to park the template)')
        usable = False
        entry_channels = []
    for channel in entry_channels:
        if channel not in channels:
            report.error(where, f"unknown channel {channel!r}")
            usable = False
    if len(set(entry_channels)) != len(entry_channels):
        report.error(where, '"channels" lists a channel twice')
        usable = False

    seed = entry.get("seed")
    if not isinstance(seed, bool):
        report.error(where, '"seed" must be true or false')
        usable = False

    minimums: dict[str, str | None] = {}
    for key in ("min_backend", "min_firmware"):
        value = entry.get(key)
        if value is not None and (not isinstance(value, str) or not VERSION_STRING.fullmatch(value)):
            report.error(where, f'"{key}" must be dotted numbers such as "1.4.2", or null')
            usable = False
            value = None
        minimums[key] = value

    waive = entry.get("waive", [])
    if not _is_string_list(waive):
        report.error(where, '"waive" must be a list of rule names')
        waive = []
    for rule in waive:
        if rule not in WAIVABLE_RULES:
            report.error(where, f"rule {rule!r} cannot be waived (only: {', '.join(WAIVABLE_RULES)})")

    profile = None
    try:
        profile = parse_json((root / file).read_bytes())
    except (OSError, ValueError) as error:
        report.error(where, f"cannot be read: {error}")
    if profile is not None and not isinstance(profile, dict):
        report.error(where, "must be a JSON object")
        profile = None

    if not usable:
        return None
    return Template(
        file=file,
        bucket=bucket,
        channels=entry_channels,
        seed=seed,
        min_backend=minimums["min_backend"],
        min_firmware=minimums["min_firmware"],
        waive=frozenset(waive),
        profile=profile,
    )


def _load_images(root: Path, report: Report) -> dict[str, Image]:
    images: dict[str, Image] = {}
    images_dir = root / "images"
    if not images_dir.is_dir():
        return images
    for path in sorted(images_dir.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        if path.parent != images_dir or not IMAGE_FILE_NAME.fullmatch(path.name):
            report.error(relative, "artwork must be images/<lowercase-name>.png")
            continue
        data = path.read_bytes()
        if not data.startswith(PNG_SIGNATURE):
            report.error(relative, "is not a PNG file")
            continue
        if len(data) > MAX_IMAGE_BYTES:
            report.error(relative, f"is {len(data)} bytes, the limit is {MAX_IMAGE_BYTES}")
            continue
        image = Image(relative, hashlib.md5(data).hexdigest(), data)
        if image.md5 in images:
            report.error(relative, f"has the same content as {images[image.md5].path}")
            continue
        images[image.md5] = image
    return images


def image_md5(profile: dict) -> str | None:
    """The MD5 in a profile's display.image, or None when it has no artwork
    reference of the expected form."""
    display = profile.get("display")
    reference = display.get("image") if isinstance(display, dict) else None
    match = IMAGE_REFERENCE.fullmatch(reference) if isinstance(reference, str) else None
    return match.group(1) if match else None


# --- validation ------------------------------------------------------------


def validate(catalog: Catalog, report: Report, schema: dict | None = None, base_ref: str | None = None) -> None:
    """Every rule except reading the files, which load_catalog reports."""
    referenced: set[str] = set()
    for template in catalog.templates:
        if template.profile is None:
            continue
        if schema is not None:
            _check_schema(template, schema, report)
        _check_id(template, report)
        _check_publishable(template, catalog, report)
        md5 = image_md5(template.profile)
        if md5:
            referenced.add(md5)

    for channel in catalog.channels:
        _check_channel(channel, catalog, report)

    for md5, image in sorted(catalog.images.items(), key=lambda item: item[1].path):
        if md5 not in referenced:
            report.warn(image.path, "no profile uses this artwork")

    if base_ref:
        _check_ids_unchanged(catalog, base_ref, report)
    if not report.errors:
        _check_published_sizes(catalog, report)


def _check_id(template: Template, report: Report) -> None:
    """Every template, parked ones included."""
    identifier = template.profile.get("id")
    if not isinstance(identifier, str) or not TEMPLATE_ID.fullmatch(identifier):
        report.error(
            template.file,
            f"id must be a UUID in lowercase, like 123e4567-e89b-42d3-a456-426614174000, found {identifier!r}",
        )


def _check_schema(template: Template, schema: dict, report: Report) -> None:
    import jsonschema

    validator_class = jsonschema.validators.validator_for(schema)
    validator = validator_class(schema, format_checker=jsonschema.FormatChecker())
    for error in sorted(validator.iter_errors(template.profile), key=lambda e: list(map(str, e.absolute_path))):
        location = "/".join(str(part) for part in error.absolute_path) or "(root)"
        report.error(template.file, f"profile schema: {location}: {error.message}")


def _check_publishable(template: Template, catalog: Catalog, report: Report) -> None:
    """Rules a template must pass to be in a channel. A parked template (no
    channels) gets them as one warning, so what blocks its promotion is visible."""
    published = bool(template.channels)
    blockers: list[str] = []

    def problem(rule: str, message: str) -> None:
        if not published:
            blockers.append(message)
        elif rule in template.waive:
            report.warn(template.file, f"{message} (waived in catalog.json)")
        else:
            report.error(template.file, message)

    profile = template.profile
    display = profile.get("display")
    display = display if isinstance(display, dict) else {}

    short = display.get("shortDescription")
    if not isinstance(short, str) or not short.strip():
        problem("short-description", "display.shortDescription is missing")
    elif len(short) > SHORT_DESCRIPTION_MAX:
        problem(
            "short-description-length",
            f"display.shortDescription is {len(short)} characters, the limit is {SHORT_DESCRIPTION_MAX}",
        )

    for mark in DIAL_MARKS:
        if mark in profile:
            problem("dial-marks", f"carries {mark!r}, a mark of the Dial's own: remove it")

    stages = profile.get("stages")
    variables = _numeric_variables(profile)
    for position, stage in enumerate(stages if isinstance(stages, list) else []):
        if not isinstance(stage, dict):
            continue
        limits = stage.get("limits")
        for limit in limits if isinstance(limits, list) else []:
            if isinstance(limit, dict) and limit.get("type") == stage.get("type"):
                problem(
                    "own-type-limit",
                    f"stage {position} ({stage.get('name')!r}) is a {stage.get('type')} stage with a "
                    f"{limit.get('type')} limit: a stage cannot limit what it controls",
                )
        _check_piston_position_stage(position, stage, variables, problem)

    reference = display.get("image")
    if reference in (None, ""):
        if published:
            report.warn(template.file, "display.image is missing: the template has no artwork")
    else:
        md5 = image_md5(profile)
        if md5 is None:
            problem("image", f"display.image must be /api/v1/profile/image/<md5>.png, found {reference!r}")
        elif md5 not in catalog.images:
            problem("image", f"display.image names {md5}.png, and no file in images/ has that MD5")

    if blockers:
        report.warn(template.file, "parked, and not ready for a channel: " + "; ".join(blockers))
    if template.waive and not published:
        report.warn(template.file, '"waive" has no effect on a parked template')
    for rule in sorted(template.waive):
        if rule == "short-description-length" and isinstance(short, str) and len(short) <= SHORT_DESCRIPTION_MAX:
            report.error(template.file, f'"waive" lists {rule!r}, which this template no longer breaks: remove it')


def _numeric_variables(profile: dict) -> dict[str, float]:
    resolved: dict[str, float] = {}
    raw_vars = profile.get("variables")
    for var in raw_vars if isinstance(raw_vars, list) else []:
        if not isinstance(var, dict):
            continue
        key = var.get("key")
        value = var.get("value")
        if isinstance(key, str) and isinstance(value, (int, float)) and not isinstance(value, bool):
            resolved[key] = float(value)
    return resolved


def _resolve_point_number(value: object, variables: dict[str, float]) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str) and value.startswith("$"):
        return variables.get(value[1:])
    return None


def _check_piston_position_stage(
    position: int,
    stage: dict,
    variables: dict[str, float],
    problem,
) -> None:
    """A displacement-driven (`over: "piston_position"`) curve must start above
    zero and never increase with piston travel; an upward ramp over
    displacement can deadlock the piston whenever actual pressure exceeds the
    starting setpoint. Use a `time`-based stage beforehand for any ramp-up."""
    dynamics = stage.get("dynamics")
    if not isinstance(dynamics, dict) or dynamics.get("over") != "piston_position":
        return
    points = dynamics.get("points")
    if not isinstance(points, list) or not points:
        return
    prev_y: float | None = None
    for idx, point in enumerate(points):
        if not isinstance(point, list) or len(point) != 2:
            continue
        y = _resolve_point_number(point[1], variables)
        if y is None:
            continue
        if idx == 0 and y <= 0:
            problem(
                "piston-position-curve",
                f"stage {position} ({stage.get('name')!r}) piston_position curve must start above 0 "
                f"(point 0 has {y:g})",
            )
        if prev_y is not None and y > prev_y:
            problem(
                "piston-position-curve",
                f"stage {position} ({stage.get('name')!r}) piston_position curve must not increase "
                f"with displacement (point {idx} has {y:g} after {prev_y:g}); use a 'time' stage "
                "beforehand for a ramp-up",
            )
        prev_y = y


def _check_channel(channel: str, catalog: Catalog, report: Report) -> None:
    templates = catalog.in_channel(channel)
    if not templates and channel not in catalog.allow_empty:
        report.error(
            CATALOG_FILE,
            f'channel {channel!r} has no templates; if that is intended, add it to "allow_empty"',
        )
    if templates and channel in catalog.allow_empty:
        report.error(CATALOG_FILE, f'"allow_empty" lists {channel!r}, which has templates: remove it')

    simple = [t for t in templates if _is_simple(t)]
    first = next((t for t in templates if t.bucket == "default"), None)
    if simple and first not in simple:
        report.error(
            simple[0].file,
            f'channel {channel!r}: Simple must be the first template of "default"'
            + (f", and {first.file} comes before it" if first else ", and it is in another bucket")
            + ". A Dial without the template picker creates every new profile from that first template.",
        )

    by_id: dict[str, str] = {}
    by_name: dict[str, str] = {}
    for template in templates:
        if template.profile is None:
            continue
        identifier = template.profile.get("id")
        if isinstance(identifier, str):
            key = identifier.lower()
            if key in by_id:
                report.error(template.file, f"channel {channel!r}: same id as {by_id[key]} ({identifier})")
            by_id.setdefault(key, template.file)
        name = template.profile.get("name")
        if isinstance(name, str):
            key = " ".join(name.split()).casefold()
            if key in by_name:
                report.error(template.file, f"channel {channel!r}: same name as {by_name[key]} ({name!r})")
            by_name.setdefault(key, template.file)


def _is_simple(template: Template) -> bool:
    profile = template.profile or {}
    identifier = profile.get("id")
    return profile.get("name") == SIMPLE_NAME or (isinstance(identifier, str) and identifier.lower() == SIMPLE_ID)


def _check_published_sizes(catalog: Catalog, report: Report) -> None:
    files = build_tree(catalog, 0, "0" * 40)
    for relative, data in sorted(files.items()):
        if relative.endswith(".json") and len(data) > MAX_JSON_BYTES:
            report.error(CATALOG_FILE, f"published {relative} would be {len(data)} bytes, the limit is {MAX_JSON_BYTES}")
    images = sum(1 for relative in files if relative.startswith(f"{PUBLISHED_ROOT}/images/"))
    if images > MAX_IMAGES:
        report.error(CATALOG_FILE, f"{images} images would be published, the limit is {MAX_IMAGES}")


def _check_ids_unchanged(catalog: Catalog, base_ref: str, report: Report) -> None:
    """A template keeps its id for life: compare each file with the base branch."""
    for template in catalog.templates:
        if template.profile is None:
            continue
        shown = _git(catalog.root, "show", f"{base_ref}:{template.file}", check=False, binary=True)
        if shown is None:
            continue  # new file
        try:
            previous = parse_json(shown)
        except ValueError:
            continue
        before = previous.get("id") if isinstance(previous, dict) else None
        after = template.profile.get("id")
        if isinstance(before, str) and before != after:
            report.error(
                template.file,
                f"id changed from {before} to {after}: a template keeps its id, add a new file instead",
            )


def load_profile_schema(source: str) -> dict:
    if re.match(r"https?://", source):
        with urllib.request.urlopen(source, timeout=30) as response:
            data = response.read()
    else:
        data = Path(source).read_bytes()
    schema = parse_json(data)
    if not isinstance(schema, dict):
        raise ValueError("the profile schema must be a JSON object")
    return schema


# --- building --------------------------------------------------------------


def dump_json(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def build_tree(catalog: Catalog, version: int, source_commit: str) -> dict[str, bytes]:
    """The published tree as {path: bytes}. The same catalog, version and
    commit always give the same bytes."""
    generated_at = datetime.datetime.fromtimestamp(version, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    stamp = {"version": version, "generated_at": generated_at, "source_commit": source_commit}
    files: dict[str, bytes] = {}
    published_images: dict[str, Image] = {}

    for channel in catalog.channels:
        buckets: dict[str, list[dict]] = {bucket: [] for bucket in BUCKETS}
        channel_images: dict[str, Image] = {}
        for template in catalog.in_channel(channel):
            buckets[template.bucket].append(
                {
                    "profile": template.profile,
                    "seed": template.seed,
                    "min_backend": template.min_backend,
                    "min_firmware": template.min_firmware,
                }
            )
            md5 = image_md5(template.profile)
            if md5:
                channel_images[md5] = catalog.images[md5]
        manifest = {
            "schema": PUBLISHED_SCHEMA,
            "channel": channel,
            **stamp,
            **buckets,
            "images": [channel_images[md5].record() for md5 in sorted(channel_images)],
        }
        files[f"{PUBLISHED_ROOT}/{channel}/manifest.json"] = dump_json(manifest)
        published_images.update(channel_images)

    index = {
        "schema": PUBLISHED_SCHEMA,
        **stamp,
        "channels": catalog.channels,
        "images": [published_images[md5].record() for md5 in sorted(published_images)],
    }
    files[f"{PUBLISHED_ROOT}/index.json"] = dump_json(index)
    for md5, image in published_images.items():
        files[f"{PUBLISHED_ROOT}/images/{image.name}"] = image.data
    return files


def write_tree(files: dict[str, bytes], out: Path) -> None:
    """Write the tree so that `out` holds it and nothing else."""
    if out.exists():
        strangers = sorted(child.name for child in out.iterdir() if child.name != PUBLISHED_ROOT)
        if strangers:
            raise SystemExit(f"error: {out} holds other files ({', '.join(strangers)}); use an empty folder")
        shutil.rmtree(out / PUBLISHED_ROOT, ignore_errors=True)
    for relative, data in files.items():
        path = out / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


# --- git -------------------------------------------------------------------


def _git(root: Path, *args: str, check: bool = True, binary: bool = False, env: dict | None = None, cwd: Path | None = None):
    result = subprocess.run(["git", *args], cwd=cwd or root, env=env, capture_output=True)
    if result.returncode != 0:
        if check:
            raise SystemExit(f"error: git {' '.join(args)} failed: {result.stderr.decode('utf-8', 'replace').strip()}")
        return None
    return result.stdout if binary else result.stdout.decode("utf-8").strip()


def head_commit(root: Path) -> tuple[str, int]:
    """The commit being built and its committer time, which is the version."""
    return _git(root, "rev-parse", "HEAD"), int(_git(root, "log", "-1", "--format=%ct", "HEAD"))


def uncommitted_inputs(root: Path) -> str:
    return _git(root, "status", "--porcelain", "--", CATALOG_FILE, "profiles", "images")


# --- publishing ------------------------------------------------------------


def publish(root: Path, out: Path, remote: str, branch: str, push: bool) -> dict:
    """Commit the tree in `out` on the published branch, on top of what is
    there. Returns {"version", "commit", "changed"}."""
    index = parse_json((out / PUBLISHED_ROOT / "index.json").read_bytes())
    version, source_commit = index["version"], index["source_commit"]
    if version > time.time() + MAX_CLOCK_SKEW_SECONDS:
        raise SystemExit(f"error: version {version} is in the future: check the committer date of {source_commit}")

    tracking = f"refs/remotes/{remote}/{branch}"
    listed = subprocess.run(
        ["git", "ls-remote", "--exit-code", "--heads", remote, f"refs/heads/{branch}"], cwd=root, capture_output=True
    )
    if listed.returncode not in (0, 2):
        raise SystemExit(f"error: cannot reach {remote}: {listed.stderr.decode('utf-8', 'replace').strip()}")
    parent = None
    if listed.returncode == 0:
        _git(root, "fetch", "--quiet", "--no-tags", remote, f"+refs/heads/{branch}:{tracking}")
        parent = _git(root, "rev-parse", tracking)

    tree = _write_git_tree(root, out)
    if parent and _git(root, "rev-parse", f"{parent}^{{tree}}") == tree:
        print(f"{branch} already holds version {version}: nothing to publish")
        return {"version": version, "commit": parent, "changed": False}

    if parent:
        shown = _git(root, "show", f"{parent}:{PUBLISHED_ROOT}/index.json", check=False, binary=True)
        published = parse_json(shown).get("version") if shown else None
        if isinstance(published, int) and version <= published:
            raise SystemExit(
                f"error: {branch} holds version {published} and this build is version {version}. "
                "Clients only take a higher version: publish from a newer commit on main."
            )

    message = f"Publish catalog version {version}\n\nSource commit: {source_commit}\n"
    commit = _git(root, "commit-tree", tree, *(["-p", parent] if parent else []), "-m", message)
    _git(root, "update-ref", f"refs/heads/{branch}", commit)
    if push:
        _git(root, "push", remote, f"{commit}:refs/heads/{branch}")
        print(f"pushed version {version} to {remote}/{branch} as {commit}")
    else:
        print(f"version {version} committed locally on {branch} as {commit} (not pushed)")
    return {"version": version, "commit": commit, "changed": True}


def _write_git_tree(root: Path, out: Path) -> str:
    """A git tree with exactly the files under `out`, byte for byte."""
    git_dir = _git(root, "rev-parse", "--absolute-git-dir")
    with tempfile.TemporaryDirectory() as scratch:
        env = {**os.environ, "GIT_DIR": git_dir, "GIT_WORK_TREE": str(out), "GIT_INDEX_FILE": str(Path(scratch) / "index")}
        _git(root, "-c", "core.autocrlf=false", "-c", "core.safecrlf=false", "add", "--all", "--force", ".", env=env, cwd=out)
        tree = _git(root, "write-tree", env=env, cwd=out)
    expected = {path.relative_to(out).as_posix(): path.read_bytes() for path in out.rglob("*") if path.is_file()}
    stored = _git(root, "ls-tree", "-r", "--name-only", tree).splitlines()
    if sorted(stored) != sorted(expected):
        raise SystemExit("error: the git tree does not list the same files as the build")
    for relative, data in expected.items():
        if _git(root, "cat-file", "blob", f"{tree}:{relative}", binary=True) != data:
            raise SystemExit(f"error: git changed the bytes of {relative}")
    return tree


# --- command line ----------------------------------------------------------


def _load_or_exit(root: Path, schema_source: str | None, base_ref: str | None, warnings: bool = True) -> Catalog:
    report = Report()
    catalog = load_catalog(root, report)
    if catalog is not None:
        schema = load_profile_schema(schema_source) if schema_source else None
        validate(catalog, report, schema=schema, base_ref=base_ref)
    report.emit(warnings=warnings)
    if report.errors or catalog is None:
        raise SystemExit(f"{len(report.errors)} error(s), {len(report.warnings)} warning(s)")
    return catalog


def command_validate(args: argparse.Namespace) -> None:
    catalog = _load_or_exit(args.root, args.schema, args.base_ref)
    for channel in catalog.channels:
        names = [t.profile.get("name") for t in catalog.in_channel(channel)]
        print(f"{channel}: {len(names)} template(s): {', '.join(map(str, names))}")
    parked = [t.file for t in catalog.templates if not t.channels]
    print(f"parked: {len(parked)} template(s)")
    print("catalog is valid")


def command_build(args: argparse.Namespace) -> None:
    # The profile schema is checked by `validate`; everything else is checked
    # again here so a broken catalog never becomes a tree. `validate` is also
    # where the warnings are shown.
    catalog = _load_or_exit(args.root, None, None, warnings=False)
    if (args.version is None) != (args.source_commit is None):
        raise SystemExit("error: give --version and --source-commit together, or neither")
    if args.version is None:
        source_commit, version = head_commit(args.root)
        dirty = uncommitted_inputs(args.root)
        if dirty and args.require_clean:
            raise SystemExit(f"error: uncommitted catalog changes:\n{dirty}")
        if dirty:
            print(f"warning: uncommitted catalog changes: this tree is not what commit {source_commit} gives", file=sys.stderr)
    else:
        source_commit, version = args.source_commit, args.version
    if not re.fullmatch(r"[0-9a-f]{40}", source_commit):
        raise SystemExit("error: the source commit must be a full 40-character hash")
    files = build_tree(catalog, version, source_commit)
    write_tree(files, args.out)
    print(f"version {version} from {source_commit}")
    for relative in sorted(files):
        print(f"  {len(files[relative]):>8}  {relative}")


def command_publish(args: argparse.Namespace) -> None:
    result = publish(args.root, args.out.resolve(), args.remote, args.branch, args.push)
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            handle.write(f"version={result['version']}\n")
            handle.write(f"commit={result['commit']}\n")
            handle.write(f"changed={'true' if result['changed'] else 'false'}\n")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent, help="repository root")
    commands = parser.add_subparsers(dest="command", required=True)

    validate_parser = commands.add_parser("validate", help="check the catalog, the profiles and the artwork")
    validate_parser.add_argument("--schema", default=PROFILE_SCHEMA_URL, help="espresso profile schema: a file or a URL")
    validate_parser.add_argument("--base-ref", help="git ref to compare template ids with, for example origin/main")
    validate_parser.set_defaults(run=command_validate)

    build_parser = commands.add_parser("build", help="write the published tree")
    build_parser.add_argument("--out", type=Path, required=True, help="output folder; it will hold v1/ and nothing else")
    build_parser.add_argument("--version", type=int, help="override the version (default: committer time of HEAD)")
    build_parser.add_argument("--source-commit", help="override the source commit (default: HEAD)")
    build_parser.add_argument("--require-clean", action="store_true", help="fail when catalog files have uncommitted changes")
    build_parser.set_defaults(run=command_build)

    publish_parser = commands.add_parser("publish", help="commit a built tree on the published branch")
    publish_parser.add_argument("--out", type=Path, required=True, help="folder written by `build`")
    publish_parser.add_argument("--remote", default="origin")
    publish_parser.add_argument("--branch", default="published")
    publish_parser.add_argument("--push", action="store_true", help="push the commit (default: keep it local)")
    publish_parser.set_defaults(run=command_publish)

    args = parser.parse_args(argv)
    args.root = args.root.resolve()
    args.run(args)


if __name__ == "__main__":
    main()
