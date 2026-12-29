"""Tests for tools/catalog.py: each rule, the shape of the published tree, publishing."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import catalog as tool  # noqa: E402

PNG = tool.PNG_SIGNATURE + b"artwork one"
PNG_MD5 = hashlib.md5(PNG).hexdigest()
COMMIT = "a" * 40
SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "type": "object",
    "properties": {"id": {"type": "string", "format": "uuid"}, "temperature": {"type": "number", "maximum": 100}},
    "required": ["name", "id", "stages"],
}


def profile(name: str, identifier: str, image: str | None = None) -> dict:
    display = {"shortDescription": f"{name} in a few words"}
    if image:
        display["image"] = f"/api/v1/profile/image/{image}.png"
    return {
        "name": name,
        "id": identifier,
        "temperature": 90,
        "display": display,
        "stages": [
            {
                "name": "Extraction",
                "type": "pressure",
                "limits": [{"type": "flow", "value": 4}],
            }
        ],
    }


class Repo:
    """A small catalog on disk that a test can break in one place."""

    def __init__(self, root: Path) -> None:
        self.root = root
        (root / "profiles").mkdir()
        (root / "images").mkdir()
        (root / "images" / "one.png").write_bytes(PNG)
        self.catalog = {"schema": 1, "channels": ["stable", "beta", "nightly"], "allow_empty": [], "templates": []}
        self.add("one", profile("One", "11111111-1111-4111-8111-111111111111", PNG_MD5), ["stable", "beta", "nightly"])
        self.add("two", profile("Two", "22222222-2222-4222-8222-222222222222"), ["beta", "nightly"], bucket="community")
        self.add("parked", profile("Parked", "33333333-3333-4333-8333-333333333333"), [])

    def add(self, slug: str, content: dict, channels: list[str], bucket: str = "default", **extra) -> None:
        self.write_profile(slug, content)
        self.catalog["templates"].append(
            {"file": f"profiles/{slug}.json", "bucket": bucket, "channels": channels, "seed": False, **extra}
        )
        self.save()

    def write_profile(self, slug: str, content: dict) -> None:
        (self.root / "profiles" / f"{slug}.json").write_text(json.dumps(content), encoding="utf-8")

    def read_profile(self, slug: str) -> dict:
        return json.loads((self.root / "profiles" / f"{slug}.json").read_text(encoding="utf-8"))

    def entry(self, slug: str) -> dict:
        return next(e for e in self.catalog["templates"] if e["file"] == f"profiles/{slug}.json")

    def save(self) -> None:
        (self.root / "catalog.json").write_text(json.dumps(self.catalog), encoding="utf-8")

    def check(self, schema: dict | None = None, base_ref: str | None = None) -> tool.Report:
        self.save()
        report = tool.Report()
        loaded = tool.load_catalog(self.root, report)
        if loaded is not None:
            tool.validate(loaded, report, schema=schema, base_ref=base_ref)
        return report

    def build(self, version: int = 1_800_000_000, commit: str = COMMIT) -> dict[str, bytes]:
        self.save()
        report = tool.Report()
        loaded = tool.load_catalog(self.root, report)
        tool.validate(loaded, report)
        assert not report.errors
        return tool.build_tree(loaded, version, commit)


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path)


def messages(items: list[tuple[str, str]]) -> str:
    return "\n".join(f"{where}: {message}" for where, message in items)


def test_valid_catalog_has_no_errors(repo: Repo) -> None:
    report = repo.check(schema=SCHEMA)
    assert report.errors == []


def test_profile_schema_is_enforced_with_formats(repo: Repo) -> None:
    broken = repo.read_profile("parked")
    broken["id"] = "not-a-uuid"
    broken["temperature"] = 140
    repo.write_profile("parked", broken)
    errors = messages(repo.check(schema=SCHEMA).errors)
    assert "profile schema: id" in errors
    assert "profile schema: temperature" in errors


@pytest.mark.parametrize(
    "identifier",
    [
        "../../x",
        "",
        None,
        17,
        "11111111-1111-4111-8111-11111111111",
        "11111111-1111-4111-8111-1111111111111",
        "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA",
        "{11111111-1111-4111-8111-111111111111}",
        "urn:uuid:11111111-1111-4111-8111-111111111111",
        "11111111111141118111111111111111",
        "11111111-1111-4111-8111-111111111111\n",
        "11111111-1111-4111-8111-111111111111/../x",
    ],
)
@pytest.mark.parametrize("slug", ["one", "parked"])
def test_id_must_be_a_lowercase_uuid(repo: Repo, slug: str, identifier: object) -> None:
    content = repo.read_profile(slug)
    content["id"] = identifier
    repo.write_profile(slug, content)
    # No schema given: the rule does not lean on the schema's `format: uuid`.
    assert f"profiles/{slug}.json: id must be a UUID in lowercase" in messages(repo.check().errors)


def test_short_description_is_required_in_a_channel(repo: Repo) -> None:
    for slug in ("one", "parked"):
        content = repo.read_profile(slug)
        del content["display"]["shortDescription"]
        repo.write_profile(slug, content)
    report = repo.check()
    assert messages(report.errors) == "profiles/one.json: display.shortDescription is missing"
    assert "profiles/parked.json: parked, and not ready for a channel" in messages(report.warnings)


def test_a_template_carries_no_mark_of_the_dial(repo: Repo) -> None:
    content = repo.read_profile("one")
    repo.write_profile("one", {**content, "isLast": True, "temporary": False})
    errors = messages(repo.check().errors)
    assert "profiles/one.json: carries 'isLast'" in errors
    assert "profiles/one.json: carries 'temporary'" in errors


def test_short_description_length_and_its_waiver(repo: Repo) -> None:
    content = repo.read_profile("one")
    content["display"]["shortDescription"] = "x" * 72
    repo.write_profile("one", content)
    assert repo.check().errors == []

    content["display"]["shortDescription"] = "x" * 73
    repo.write_profile("one", content)
    assert "is 73 characters, the limit is 72" in messages(repo.check().errors)

    repo.entry("one")["waive"] = ["short-description-length"]
    report = repo.check()
    assert report.errors == []
    assert "waived in catalog.json" in messages(report.warnings)

    content["display"]["shortDescription"] = "short again"
    repo.write_profile("one", content)
    assert "no longer breaks" in messages(repo.check().errors)


def test_only_the_length_rule_can_be_waived(repo: Repo) -> None:
    repo.entry("one")["waive"] = ["own-type-limit"]
    assert "cannot be waived" in messages(repo.check().errors)


def test_stage_cannot_carry_a_limit_of_its_own_type(repo: Repo) -> None:
    content = repo.read_profile("one")
    content["stages"][0]["limits"].append({"type": "pressure", "value": 11})
    repo.write_profile("one", content)
    assert "is a pressure stage with a pressure limit" in messages(repo.check().errors)


def test_piston_position_stage_needs_its_minimum_at_every_point(repo: Repo) -> None:
    content = repo.read_profile("one")
    stage = content["stages"][0]

    def errors(kind: str, points: list, over: str = "piston_position") -> str:
        stage.update(type=kind, limits=[])
        stage["dynamics"] = {"over": over, "interpolation": "linear", "points": points}
        repo.write_profile("one", content)
        return messages(repo.check().errors)

    assert "asks for 0 bar at point 2; it needs at least 0.1 bar" in errors("pressure", [[0, 6], [10, 0], [20, 6]])
    assert "asks for 0.09 ml/s at point 1; it needs at least 0.1 ml/s" in errors("flow", [[0, 0.09], [10, 2]])

    # The curve may rise, power may hold or retract the piston, and time goes on by itself.
    assert errors("pressure", [[0, 0.1], [1.5, 8.8], [20, 4.0]]) == ""
    assert errors("power", [[0, 50], [10, 0], [20, -20]]) == ""
    assert errors("pressure", [[0, 6], [10, 0]], over="time") == ""


def test_image_must_match_an_artwork_file(repo: Repo) -> None:
    content = repo.read_profile("one")
    content["display"]["image"] = "/api/v1/profile/image/" + "0" * 32 + ".png"
    repo.write_profile("one", content)
    assert "no file in images/ has that MD5" in messages(repo.check().errors)

    content["display"]["image"] = "data:image/png;base64,AAAA"
    repo.write_profile("one", content)
    assert "display.image must be /api/v1/profile/image/<md5>.png" in messages(repo.check().errors)


def test_artwork_must_be_png(repo: Repo) -> None:
    (repo.root / "images" / "fake.png").write_bytes(b"GIF89a")
    assert "images/fake.png: is not a PNG file" in messages(repo.check().errors)


def test_ids_and_names_are_unique_within_a_channel(repo: Repo) -> None:
    repo.add("clash", profile(" one ", "11111111-1111-4111-8111-111111111111"), ["nightly"])
    errors = messages(repo.check().errors)
    assert "channel 'nightly': same id as profiles/one.json" in errors
    assert "channel 'nightly': same name as profiles/one.json" in errors
    assert "channel 'stable'" not in errors


def test_one_id_may_live_in_two_files_on_different_channels(repo: Repo) -> None:
    repo.entry("one")["channels"] = ["stable", "beta"]
    repo.add("one-next", profile("One", "11111111-1111-4111-8111-111111111111", PNG_MD5), ["nightly"])
    assert repo.check().errors == []


def test_catalog_entries_are_checked(repo: Repo) -> None:
    repo.entry("one")["chanels"] = ["stable"]
    repo.entry("two")["channels"] = ["beta", "weekly"]
    repo.entry("parked")["seed"] = "no"
    (repo.root / "profiles" / "stray.json").write_text("{}", encoding="utf-8")
    errors = messages(repo.check().errors)
    assert "profiles/one.json: unknown catalog key 'chanels'" in errors
    assert "profiles/two.json: unknown channel 'weekly'" in errors
    assert 'profiles/parked.json: "seed" must be true or false' in errors
    assert "profiles/stray.json: is not listed in catalog.json" in errors


def test_minimum_versions_are_dotted_numbers(repo: Repo) -> None:
    repo.entry("one")["min_backend"] = "0.2"
    repo.entry("one")["min_firmware"] = "1.4.2"
    assert repo.check().errors == []
    repo.entry("one")["min_backend"] = "v0.2"
    repo.entry("two")["min_firmware"] = "1.4.2-beta"
    errors = messages(repo.check().errors)
    assert 'profiles/one.json: "min_backend" must be dotted numbers' in errors
    assert 'profiles/two.json: "min_firmware" must be dotted numbers' in errors


@pytest.mark.parametrize("key", ["min_backend", "min_firmware"])
@pytest.mark.parametrize("value", ["", " ", ".", "1.", ".1", "1..2", 2, 0.2, [], False])
def test_minimum_version_is_null_or_a_dotted_version(repo: Repo, key: str, value: object) -> None:
    repo.entry("parked")[key] = None
    assert repo.check().errors == []
    repo.entry("parked")[key] = value
    assert messages(repo.check().errors) == f'profiles/parked.json: "{key}" must be dotted numbers such as "1.4.2", or null'


def test_size_limits_of_the_mirror(repo: Repo) -> None:
    at_the_limit = tool.PNG_SIGNATURE + b"0" * (1_500_000 - len(tool.PNG_SIGNATURE))
    (repo.root / "images" / "big.png").write_bytes(at_the_limit)
    assert repo.check().errors == []
    (repo.root / "images" / "big.png").write_bytes(at_the_limit + b"0")
    assert "images/big.png: is 1500001 bytes, the limit is 1500000" in messages(repo.check().errors)
    (repo.root / "images" / "big.png").unlink()

    content = repo.read_profile("two")
    content["display"]["description"] = "x" * 1_500_000
    repo.write_profile("two", content)
    errors = messages(repo.check().errors)
    assert "published v1/beta/manifest.json would be" in errors and "the limit is 1500000" in errors
    assert "v1/stable/manifest.json" not in errors


def test_at_most_200_images_are_published(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tool, "MAX_IMAGES", 1)
    assert repo.check().errors == []
    second = tool.PNG_SIGNATURE + b"artwork two"
    (repo.root / "images" / "two.png").write_bytes(second)
    content = repo.read_profile("two")
    content["display"]["image"] = f"/api/v1/profile/image/{hashlib.md5(second).hexdigest()}.png"
    repo.write_profile("two", content)
    assert "2 images would be published, the limit is 1" in messages(repo.check().errors)


def test_simple_is_first_wherever_it_is_listed(repo: Repo) -> None:
    repo.add("simple", profile("Simple", tool.SIMPLE_ID), ["beta", "nightly"])
    errors = messages(repo.check().errors)
    assert "profiles/simple.json: channel 'beta': Simple must be the first template of \"default\"" in errors
    assert "profiles/one.json comes before it" in errors
    assert "channel 'stable'" not in errors

    repo.catalog["templates"].insert(0, repo.catalog["templates"].pop())
    assert repo.check().errors == []
    assert json.loads(repo.build()["v1/beta/manifest.json"])["default"][0]["profile"]["name"] == "Simple"

    repo.entry("simple")["bucket"] = "community"
    assert "Simple must be the first template" in messages(repo.check().errors)

    repo.entry("simple")["bucket"] = "default"
    renamed = repo.read_profile("simple")
    renamed["name"] = "Simple, renamed"
    repo.write_profile("simple", renamed)
    repo.catalog["templates"].append(repo.catalog["templates"].pop(0))
    assert "Simple must be the first template" in messages(repo.check().errors)


def test_a_file_listed_twice_is_an_error(repo: Repo) -> None:
    repo.catalog["templates"].append(dict(repo.entry("one")))
    assert messages(repo.check().errors) == "profiles/one.json: listed twice in catalog.json"


def test_duplicate_json_keys_are_rejected(repo: Repo) -> None:
    (repo.root / "profiles" / "parked.json").write_text('{"name": "A", "name": "B"}', encoding="utf-8")
    assert "duplicate key 'name'" in messages(repo.check().errors)


def test_empty_channel_needs_allow_empty(repo: Repo) -> None:
    repo.entry("one")["channels"] = ["beta", "nightly"]
    assert "channel 'stable' has no templates" in messages(repo.check().errors)

    repo.catalog["allow_empty"] = ["stable"]
    assert repo.check().errors == []
    manifest = json.loads(repo.build()["v1/stable/manifest.json"])
    assert manifest["default"] == [] and manifest["community"] == [] and manifest["images"] == []

    repo.entry("one")["channels"] = ["stable", "beta", "nightly"]
    assert '"allow_empty" lists \'stable\', which has templates' in messages(repo.check().errors)


def test_published_tree_follows_the_contract(repo: Repo) -> None:
    repo.entry("two")["min_backend"] = "2.1.0"
    files = repo.build(version=1_800_000_000)
    assert sorted(files) == [
        "v1/beta/manifest.json",
        f"v1/images/{PNG_MD5}.png",
        "v1/index.json",
        "v1/nightly/manifest.json",
        "v1/stable/manifest.json",
    ]
    image = {"name": f"{PNG_MD5}.png", "md5": PNG_MD5, "bytes": len(PNG)}
    assert files[f"v1/images/{PNG_MD5}.png"] == PNG

    index = json.loads(files["v1/index.json"])
    assert index == {
        "schema": 1,
        "version": 1_800_000_000,
        "generated_at": "2027-01-15T08:00:00Z",
        "source_commit": COMMIT,
        "channels": ["stable", "beta", "nightly"],
        "images": [image],
    }

    beta = json.loads(files["v1/beta/manifest.json"])
    assert list(beta) == ["schema", "channel", "version", "generated_at", "source_commit", "default", "community", "images"]
    assert (beta["channel"], beta["version"], beta["source_commit"]) == ("beta", 1_800_000_000, COMMIT)
    assert beta["default"] == [
        {"profile": repo.read_profile("one"), "seed": False, "min_backend": None, "min_firmware": None}
    ]
    assert beta["community"] == [
        {"profile": repo.read_profile("two"), "seed": False, "min_backend": "2.1.0", "min_firmware": None}
    ]
    assert beta["images"] == [image]

    stable = json.loads(files["v1/stable/manifest.json"])
    assert [entry["profile"]["name"] for entry in stable["default"]] == ["One"]
    assert stable["community"] == []


def test_templates_keep_catalog_order_and_parked_ones_stay_out(repo: Repo) -> None:
    repo.add("zero", profile("Zero", "44444444-4444-4444-8444-444444444444"), ["beta"])
    repo.catalog["templates"].insert(0, repo.catalog["templates"].pop())
    beta = json.loads(repo.build()["v1/beta/manifest.json"])
    assert [entry["profile"]["name"] for entry in beta["default"]] == ["Zero", "One"]
    assert "Parked" not in json.dumps(beta)


def test_build_is_deterministic_and_keeps_values(repo: Repo) -> None:
    content = repo.read_profile("one")
    content["temperature"] = 92.0
    content["name"] = "Café → 9 bar"
    repo.write_profile("one", content)
    first, second = repo.build(), repo.build()
    assert first == second
    text = first["v1/stable/manifest.json"].decode("utf-8")
    assert '"temperature": 92.0' in text and "Café → 9 bar" in text
    assert text.endswith("}\n") and "\r" not in text


# --- git: ids against the base branch, publishing ---------------------------


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def git_repo(repo: Repo, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Repo:
    for key, value in {
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }.items():
        monkeypatch.setenv(key, value)
    remote = tmp_path_factory.mktemp("remote")
    git(remote, "init", "--quiet", "--bare")
    git(repo.root, "init", "--quiet", "--initial-branch=main")
    git(repo.root, "config", "core.autocrlf", "false")
    git(repo.root, "remote", "add", "origin", str(remote))
    git(repo.root, "add", "--all")
    git(repo.root, "commit", "--quiet", "--message", "catalog")
    return repo


def test_template_id_cannot_change(git_repo: Repo) -> None:
    assert git_repo.check(base_ref="HEAD").errors == []
    content = git_repo.read_profile("one")
    content["id"] = "99999999-9999-4999-8999-999999999999"
    git_repo.write_profile("one", content)
    git_repo.add("fresh", profile("Fresh", "55555555-5555-4555-8555-555555555555"), [])
    assert messages(git_repo.check(base_ref="HEAD").errors).startswith("profiles/one.json: id changed from 11111111")


def test_publish_replaces_the_branch_and_only_moves_forward(git_repo: Repo, tmp_path_factory: pytest.TempPathFactory) -> None:
    root = git_repo.root
    out = tmp_path_factory.mktemp("out")

    def publish(version: int) -> dict:
        files = git_repo.build(version=version)
        tool.write_tree(files, out)
        return tool.publish(root, out, "origin", "published", push=True)

    first = publish(1_700_000_000)
    assert first["changed"] and first["version"] == 1_700_000_000
    assert git(root, "ls-remote", "--heads", "origin", "published").split()[0] == first["commit"]

    again = publish(1_700_000_000)
    assert not again["changed"] and again["commit"] == first["commit"]

    with pytest.raises(SystemExit, match="holds version 1700000000"):
        publish(1_600_000_000)

    git_repo.entry("two")["channels"] = []
    second = publish(1_700_000_100)
    assert second["changed"]
    assert git(root, "rev-parse", f"{second['commit']}^") == first["commit"]
    stored = git(root, "ls-tree", "-r", "--name-only", second["commit"]).splitlines()
    assert sorted(stored) == sorted(path.relative_to(out).as_posix() for path in out.rglob("*") if path.is_file())
    blob = subprocess.run(
        ["git", "cat-file", "blob", f"{second['commit']}:v1/images/{PNG_MD5}.png"], cwd=root, capture_output=True, check=True
    ).stdout
    assert blob == PNG

    with pytest.raises(SystemExit, match="in the future"):
        publish(4_000_000_000)


def test_write_tree_refuses_a_folder_with_other_files(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    (out / "notes.txt").write_text("mine", encoding="utf-8")
    with pytest.raises(SystemExit, match="holds other files"):
        tool.write_tree({"v1/index.json": b"{}\n"}, out)
