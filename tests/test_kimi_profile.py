import re
import shutil
import stat
import tomllib
from pathlib import Path

import pytest

import agentscompare.adapters.kimi_profile as kimi_profile
from agentscompare.adapters.kimi_profile import (
    KIMI_PROFILE_HASH_SCHEMA,
    KimiInvocation,
    build_kimi_invocation,
    effective_config_hash,
    load_kimi_profile,
    to_agent_profile,
)
from agentscompare.errors import AgentsCompareError

PROFILE_ROOT = Path(__file__).resolve().parents[1] / "control" / "agent-profiles" / "kimi"
MODEL = "kimi-code/k3.2-flash"
VERSION = "2.11.1"


@pytest.fixture
def profile_root(tmp_path):
    target = tmp_path / "controlled-profile"
    shutil.copytree(PROFILE_ROOT, target)
    return target


def profile_hash(root, *, model=MODEL, version=VERSION):
    return effective_config_hash(
        load_kimi_profile(root), model=model, kimi_version=version
    )


def build(profile, home, **kwargs):
    return build_kimi_invocation(
        profile,
        model=kwargs.pop("model", MODEL),
        prompt=kwargs.pop("prompt", "Write the requested file."),
        kimi_home=home,
        kimi_version=kwargs.pop("kimi_version", VERSION),
        **kwargs,
    )


def test_controlled_profile_layout_and_metadata():
    profile = load_kimi_profile()

    assert profile.name == "agentscompare-kimi"
    assert profile.root == PROFILE_ROOT
    assert profile.agent_file == PROFILE_ROOT / "agent.md"
    assert profile.skills_dir == PROFILE_ROOT / "skills"
    assert profile.config_file == PROFILE_ROOT / "config.toml"
    assert profile.tool_allowlist == ("Read", "Write", "Edit", "Grep", "Glob")
    assert profile.runtime_tools == ("select_tools",)
    assert list(profile.skills_dir.iterdir()) == [profile.skills_dir / ".gitkeep"]
    assert profile.env == {
        "KIMI_DISABLE_TELEMETRY": "1",
        "KIMI_CODE_NO_AUTO_UPDATE": "1",
        "KIMI_CODE_BUILTIN_PRODUCT_SKILLS": "0",
        "KIMI_CODE_PERSISTENCE_MINIDB_READMODEL": "0",
    }

    with profile.config_file.open("rb") as stream:
        config = tomllib.load(stream)
    assert config["providers"]["managed:kimi-code"] == {
        "type": "kimi",
        "base_url": "https://api.kimi.com/coding/v1",
        "oauth": {"storage": "file", "key": "kimi-code"},
    }
    assert config["models"][MODEL] == {
        "provider": "managed:kimi-code",
        "model": "k3.2-flash",
        "max_context_size": 1048576,
        "capabilities": ["thinking", "always_thinking", "image_in", "video_in", "tool_use"],
    }
    rules = config["permission"]["rules"]
    assert all(rule["decision"] == "deny" for rule in rules)
    assert {rule["pattern"] for rule in rules} == {"Bash", "WebSearch", "FetchURL"}


@pytest.mark.plan("A-12-AC1")
def test_effective_hash_is_stable_and_independent_of_absolute_path(tmp_path):
    first_root = tmp_path / "first" / "profile"
    second_root = tmp_path / "different" / "absolute" / "profile"
    shutil.copytree(PROFILE_ROOT, first_root)
    shutil.copytree(PROFILE_ROOT, second_root)

    first = profile_hash(first_root)
    second = profile_hash(first_root)
    relocated = profile_hash(second_root)

    assert first == second == relocated
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", first)


@pytest.mark.plan("A-12-AC1")
@pytest.mark.parametrize(
    "mutation",
    ["agent", "config", "skill", "env", "model", "kimi_version"],
)
def test_effective_hash_changes_for_each_effective_config_input(profile_root, mutation):
    before = profile_hash(profile_root)
    model = MODEL
    version = VERSION

    if mutation == "agent":
        with (profile_root / "agent.md").open("a", encoding="utf-8") as stream:
            stream.write("\nKeep the final response concise.\n")
    elif mutation == "config":
        with (profile_root / "config.toml").open("a", encoding="utf-8") as stream:
            stream.write("\n# Additional controlled restriction\n")
    elif mutation == "skill":
        (profile_root / "skills" / "new-skill.txt").write_text("controlled", encoding="utf-8")
    elif mutation == "env":
        manifest = profile_root / "profile.yaml"
        original = manifest.read_text(encoding="utf-8")
        manifest.write_text(
            original.replace('KIMI_DISABLE_TELEMETRY: "1"', 'KIMI_DISABLE_TELEMETRY: "0"'),
            encoding="utf-8",
        )
    elif mutation == "model":
        model = "kimi-code/other-model"
    elif mutation == "kimi_version":
        version = "2.12.0"

    after = profile_hash(profile_root, model=model, version=version)
    assert after != before


@pytest.mark.plan("A-12-AC1")
def test_effective_hash_changes_with_argv_template(profile_root, monkeypatch):
    before = profile_hash(profile_root)
    changed_template = list(kimi_profile._ARGV_TEMPLATE)
    changed_template[changed_template.index("stream-json")] = "text"
    monkeypatch.setattr(kimi_profile, "_ARGV_TEMPLATE", tuple(changed_template))

    assert profile_hash(profile_root) != before


@pytest.mark.parametrize("link_kind", ["file", "directory"])
def test_profile_symlinks_are_invalid_during_load_and_hash(profile_root, tmp_path, link_kind):
    profile = load_kimi_profile(profile_root)
    external = tmp_path / "external"
    if link_kind == "directory":
        external.mkdir()
        external.joinpath("SKILL.md").write_text("uncontrolled", encoding="utf-8")
    else:
        external.write_text("uncontrolled", encoding="utf-8")
    (profile.skills_dir / "linked").symlink_to(external)

    with pytest.raises(AgentsCompareError) as caught:
        load_kimi_profile(profile_root)
    assert caught.value.code == "kimi_profile_invalid"
    with pytest.raises(AgentsCompareError) as caught:
        effective_config_hash(profile, model=MODEL, kimi_version=VERSION)
    assert caught.value.code == "kimi_profile_invalid"


@pytest.mark.parametrize("mutation", ["agent", "config", "skill", "env"])
def test_profile_changes_after_load_are_rejected_without_mixed_hash(
    profile_root, tmp_path, mutation
):
    profile = load_kimi_profile(profile_root)
    if mutation == "agent":
        with profile.agent_file.open("a", encoding="utf-8") as stream:
            stream.write("\nChanged after loading.\n")
    elif mutation == "config":
        with profile.config_file.open("a", encoding="utf-8") as stream:
            stream.write("\n# Changed after loading\n")
    elif mutation == "skill":
        (profile.skills_dir / "new-skill.txt").write_text("changed", encoding="utf-8")
    else:
        manifest = profile_root / "profile.yaml"
        manifest.write_text(
            manifest.read_text(encoding="utf-8").replace(
                'KIMI_DISABLE_TELEMETRY: "1"', 'KIMI_DISABLE_TELEMETRY: "0"', 1
            ),
            encoding="utf-8",
        )
    home = tmp_path / "run-home"

    with pytest.raises(AgentsCompareError) as caught:
        effective_config_hash(profile, model=MODEL, kimi_version=VERSION)
    assert caught.value.code == "kimi_profile_invalid"
    with pytest.raises(AgentsCompareError) as caught:
        build(profile, home, credentials_source=tmp_path / "empty-default-data")
    assert caught.value.code == "kimi_profile_invalid"
    assert not home.exists()


def test_invocation_detects_profile_change_during_home_preparation(
    profile_root, tmp_path, monkeypatch
):
    profile = load_kimi_profile(profile_root)

    def change_profile(source, home):
        with profile.config_file.open("a", encoding="utf-8") as stream:
            stream.write("\n# Changed during preparation\n")

    monkeypatch.setattr(kimi_profile, "_copy_login_credentials", change_profile)

    with pytest.raises(AgentsCompareError) as caught:
        build(profile, tmp_path / "run-home")

    assert caught.value.code == "kimi_profile_invalid"


def test_invocation_matches_d04_and_prepares_clean_home(profile_root, tmp_path):
    profile = load_kimi_profile(profile_root)
    home = tmp_path / "run-home"
    empty_credentials = tmp_path / "empty-default-data"

    invocation = build(
        profile,
        home,
        prompt="Create result.txt with the requested content.",
        base_env={"CUSTOM": "preserved", "KIMI_DISABLE_TELEMETRY": "0"},
        credentials_source=empty_credentials,
    )

    assert invocation.argv == (
        "kimi",
        "-m",
        MODEL,
        "-p",
        "Create result.txt with the requested content.",
        "--output-format",
        "stream-json",
        "--agent-file",
        str(profile.agent_file),
        "--skills-dir",
        str(profile.skills_dir),
    )
    assert not {"--yolo", "--auto", "--plan", "-c", "-S", "-r"} & set(invocation.argv)
    assert invocation.env["CUSTOM"] == "preserved"
    assert invocation.env["KIMI_DISABLE_TELEMETRY"] == "1"
    assert invocation.env["KIMI_CODE_HOME"] == str(home)
    assert all(invocation.env[key] == value for key, value in profile.env.items())
    assert stat.S_IMODE(home.stat().st_mode) == 0o700
    assert (home / "config.toml").read_bytes() == profile.config_file.read_bytes()
    assert not (home / "skills").exists()
    assert not (home / "plugins").exists()
    assert not (home / "mcp.json").exists()
    assert invocation.effective_config_hash == effective_config_hash(
        profile, model=MODEL, kimi_version=VERSION
    )


def test_invocation_accepts_an_existing_empty_home(profile_root, tmp_path):
    home = tmp_path / "run-home"
    home.mkdir()

    invocation = build(
        load_kimi_profile(profile_root),
        home,
        credentials_source=tmp_path / "empty-default-data",
    )

    assert invocation.kimi_home == home
    assert (home / "config.toml").is_file()


@pytest.mark.parametrize("entry_name", ["mcp.json", "plugins"])
def test_invocation_rejects_nonempty_home_without_modifying_it(
    profile_root, tmp_path, entry_name
):
    profile = load_kimi_profile(profile_root)
    home = tmp_path / "run-home"
    entry = home / entry_name
    if entry_name == "plugins":
        entry.mkdir(parents=True)
        entry.joinpath("installed.json").write_text("marker", encoding="utf-8")
    else:
        home.mkdir()
        entry.write_text("marker", encoding="utf-8")

    with pytest.raises(AgentsCompareError) as caught:
        build(profile, home, credentials_source=tmp_path / "empty-default-data")

    assert caught.value.code == "kimi_profile_invalid"
    assert not (home / "config.toml").exists()
    if entry.is_dir():
        assert entry.joinpath("installed.json").read_text(encoding="utf-8") == "marker"
    else:
        assert entry.read_text(encoding="utf-8") == "marker"


def test_invocation_resolves_relative_home(profile_root, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    invocation = build(
        load_kimi_profile(profile_root),
        Path("run-home"),
        credentials_source=tmp_path / "empty-default-data",
    )

    assert invocation.kimi_home == tmp_path / "run-home"
    assert invocation.env["KIMI_CODE_HOME"] == str(tmp_path / "run-home")


def test_invocation_rejects_explicit_credentials_source_as_home(profile_root, tmp_path):
    source = tmp_path / "default-data"
    source.mkdir()

    with pytest.raises(AgentsCompareError) as caught:
        build(load_kimi_profile(profile_root), source, credentials_source=source)

    assert caught.value.code == "kimi_profile_invalid"
    assert list(source.iterdir()) == []


def test_invocation_rejects_default_user_data_root_as_home(
    profile_root, tmp_path, monkeypatch
):
    fake_os_home = tmp_path / "os-home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_os_home))

    with pytest.raises(AgentsCompareError) as caught:
        build(load_kimi_profile(profile_root), fake_os_home / ".kimi-code")

    assert caught.value.code == "kimi_profile_invalid"
    assert not (fake_os_home / ".kimi-code").exists()


def test_invocation_uses_base_env_data_root_for_default_credentials(profile_root, tmp_path):
    source = tmp_path / "custom-default-data"
    credentials = source / "credentials"
    credentials.mkdir(parents=True)
    credentials.joinpath("managed.json").write_text(
        '{"token":"fixture-only"}', encoding="utf-8"
    )

    invocation = build(
        load_kimi_profile(profile_root),
        tmp_path / "run-home",
        base_env={"KIMI_CODE_HOME": str(source)},
    )

    copied = invocation.kimi_home / "credentials" / "managed.json"
    assert copied.read_text(encoding="utf-8") == '{"token":"fixture-only"}'
    assert stat.S_IMODE(copied.stat().st_mode) == 0o600


def test_invocation_copies_only_login_credentials_with_private_modes(profile_root, tmp_path):
    source = tmp_path / "default-data"
    credentials = source / "credentials"
    credentials.mkdir(parents=True)
    (credentials / "managed.json").write_text('{"token":"fixture-only"}', encoding="utf-8")
    (credentials / "notes.txt").write_text("not a credential", encoding="utf-8")
    (credentials / "mcp").mkdir()
    (credentials / "mcp" / "server.json").write_text("{}", encoding="utf-8")
    (source / "config.toml").write_text("user config", encoding="utf-8")
    (source / "mcp.json").write_text("{}", encoding="utf-8")
    (source / "skills").mkdir()
    (source / "plugins").mkdir()
    home = tmp_path / "run-home"

    invocation = build(load_kimi_profile(profile_root), home, credentials_source=source)

    copied = home / "credentials" / "managed.json"
    assert copied.read_text(encoding="utf-8") == '{"token":"fixture-only"}'
    assert stat.S_IMODE(copied.stat().st_mode) == 0o600
    assert stat.S_IMODE((home / "credentials").stat().st_mode) == 0o700
    assert not (home / "credentials" / "notes.txt").exists()
    assert not (home / "credentials" / "mcp").exists()
    assert not (home / "mcp.json").exists()
    assert not (home / "skills").exists()
    assert not (home / "plugins").exists()
    assert (home / "config.toml").read_bytes() == profile_root.joinpath("config.toml").read_bytes()
    assert isinstance(invocation, KimiInvocation)


@pytest.mark.parametrize("missing", ["profile.yaml", "agent.md", "config.toml", "skills"])
def test_missing_profile_files_raise_not_found(profile_root, missing):
    target = profile_root / missing
    if target.is_dir():
        shutil.rmtree(target)
    else:
        target.unlink()

    with pytest.raises(AgentsCompareError) as caught:
        load_kimi_profile(profile_root)

    assert caught.value.code == "kimi_profile_not_found"


def test_missing_profile_root_raises_not_found(tmp_path):
    with pytest.raises(AgentsCompareError) as caught:
        load_kimi_profile(tmp_path / "missing")

    assert caught.value.code == "kimi_profile_not_found"


def test_mismatched_agent_name_raises_invalid(profile_root):
    manifest = profile_root / "profile.yaml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8").replace(
            "name: agentscompare-kimi", "name: another-profile", 1
        ),
        encoding="utf-8",
    )

    with pytest.raises(AgentsCompareError) as caught:
        load_kimi_profile(profile_root)

    assert caught.value.code == "kimi_profile_invalid"


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("tools:\n  - Read\n  - Write\n  - Edit\n  - Grep\n  - Glob\n", ""),
        ("subagents: []", "subagents: [coder]"),
        ("description: Controlled coding agent for AgentsCompare repository tasks\n", ""),
    ],
)
def test_invalid_agent_fields_raise_invalid(profile_root, old, new):
    agent_file = profile_root / "agent.md"
    agent_file.write_text(
        agent_file.read_text(encoding="utf-8").replace(old, new, 1), encoding="utf-8"
    )

    with pytest.raises(AgentsCompareError) as caught:
        load_kimi_profile(profile_root)

    assert caught.value.code == "kimi_profile_invalid"


@pytest.mark.parametrize("model", ["", " ", "\n"])
def test_empty_model_raises_required(profile_root, tmp_path, model):
    profile = load_kimi_profile(profile_root)

    with pytest.raises(AgentsCompareError) as caught:
        build(profile, tmp_path / "home", model=model, credentials_source=tmp_path / "empty")

    assert caught.value.code == "kimi_model_required"
    with pytest.raises(AgentsCompareError) as caught:
        effective_config_hash(profile, model=model, kimi_version=VERSION)
    assert caught.value.code == "kimi_model_required"


def test_to_agent_profile_preserves_name_root_and_hash(profile_root):
    profile = load_kimi_profile(profile_root)
    config_hash = effective_config_hash(profile, model=MODEL, kimi_version=VERSION)

    converted = to_agent_profile(profile, config_hash)

    assert converted.name == profile.name
    assert converted.path == profile.root
    assert converted.effective_config_hash == config_hash
    assert KIMI_PROFILE_HASH_SCHEMA == "kimi-effective-config/1"
