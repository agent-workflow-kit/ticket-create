"""Config loader: precedence, drop-ins, per-repo overrides, environment layer, validation."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from ticket_create.config import (
    ENV_KEYS,
    Config,
    ConfigError,
    default_config_path,
    load_config,
    scrub_credential_env,
)

REPO = "git.example.test/team/service"


class Cfg:
    """A private config directory plus helpers to write files and load."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.dir = root / "xdg" / "ticket-create"
        self.dir.mkdir(parents=True)
        self.env: dict[str, str] = {"XDG_CONFIG_HOME": str(root / "xdg"), "HOME": str(root)}

    def main(self, text: str) -> Path:
        path = self.dir / "config.yaml"
        path.write_text(text)
        return path

    def dropin(self, name: str, text: str) -> Path:
        d = self.dir / "config.d"
        d.mkdir(exist_ok=True)
        path = d / name
        path.write_text(text)
        return path

    def load(
        self,
        text: str | None = None,
        *,
        flags: dict[str, object] | None = None,
        repo: str | None = None,
        env: dict[str, str] | None = None,
    ) -> Config:
        if text is not None:
            self.main(text)
        full_env = {**self.env, **(env or {})}
        return load_config(env=full_env, flags=flags).resolve(repo)


@pytest.fixture
def cfg(tmp_path: Path) -> Cfg:
    return Cfg(tmp_path)


def key_of(exc: pytest.ExceptionInfo[ConfigError]) -> str:
    return exc.value.config_key


# --- defaults and locations -------------------------------------------------


def test_defaults_without_any_file(cfg: Cfg) -> None:
    c = cfg.load()
    assert c.mode == "interactive"
    assert c.placement == "here" and c.term_placement is None
    assert c.sandbox == "off"
    assert c.skill == "ticket-create:draft-ticket"
    assert c.model is None and c.timeout_s is None and c.cwd is None
    assert c.setting_sources == () and c.credential_env == () and c.env_allowlist == ()
    assert c.duplicates_enabled is True and c.duplicates_limit == 10
    assert c.prefetch_sprints is True and c.prefetch_epics is True and c.epic_type == "Epic"
    assert c.retention_open_s == 30 * 86400 and c.retention_done_s == 90 * 86400
    assert c.artifact_bytes == 262144 and c.title_chars == 255
    assert c.templates == {} and c.projects == {} and c.editor is None
    assert c.hooks.pre_draft == () and c.hooks.post_draft == () and c.hooks.post_create == ()
    assert c.hooks.pre_create == ()
    assert c.me_name


def test_xdg_config_home_is_respected_and_home_is_the_fallback(tmp_path: Path) -> None:
    assert default_config_path({"XDG_CONFIG_HOME": "/x/y", "HOME": "/h"}) == Path(
        "/x/y/ticket-create/config.yaml"
    )
    assert default_config_path({"HOME": "/h"}) == Path("/h/.config/ticket-create/config.yaml")
    # A relative or empty XDG_CONFIG_HOME is ignored (XDG base directory rule).
    assert default_config_path({"XDG_CONFIG_HOME": "rel", "HOME": "/h"}) == Path(
        "/h/.config/ticket-create/config.yaml"
    )
    assert default_config_path({"XDG_CONFIG_HOME": "", "HOME": "/h"}) == Path(
        "/h/.config/ticket-create/config.yaml"
    )


def test_default_env_is_the_process_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = tmp_path / "pe" / "ticket-create"
    d.mkdir(parents=True)
    (d / "config.yaml").write_text("mode: headless\n")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "pe"))
    assert load_config().resolve().mode == "headless"


def test_explicit_config_path_replaces_the_default_and_skips_drop_ins(cfg: Cfg) -> None:
    cfg.main("mode: headless\n")
    cfg.dropin("10.yaml", "model: from-dropin\n")
    other = cfg.root / "other.yaml"
    other.write_text("model: explicit\n")
    c = load_config(env=cfg.env, config_path=other).resolve()
    assert c.model == "explicit" and c.mode == "interactive"


def test_missing_explicit_config_is_an_error_but_missing_default_is_not(cfg: Cfg) -> None:
    with pytest.raises(ConfigError) as e:
        load_config(env=cfg.env, config_path=cfg.root / "nope.yaml")
    assert key_of(e) == "config" and "nope.yaml" in e.value.message
    assert cfg.load().mode == "interactive"


# --- drop-ins -----------------------------------------------------------------


def test_dropins_merge_over_main_in_lexical_order(cfg: Cfg) -> None:
    cfg.main("model: main\nduplicates:\n  limit: 5\n  enabled: false\nsetting_sources: [user]\n")
    cfg.dropin("20-b.yaml", "model: b\nduplicates:\n  limit: 7\n")
    cfg.dropin("10-a.yaml", "model: a\nsetting_sources: [project]\n")
    c = cfg.load()
    assert c.model == "b"  # 20-b after 10-a after main
    assert c.duplicates_limit == 7  # nested key replaced
    assert c.duplicates_enabled is False  # sibling nested key kept
    assert c.setting_sources == ("project",)  # lists replace, never concatenate


def test_dropin_works_without_a_main_file(cfg: Cfg) -> None:
    cfg.dropin("a.yaml", "mode: headless\n")
    assert cfg.load().mode == "headless"


def test_dropin_ignores_other_extensions_hidden_files_and_directories(cfg: Cfg) -> None:
    cfg.dropin("a.yml", "mode: headless\n")
    cfg.dropin("b.yaml.bak", "mode: headless\n")
    cfg.dropin(".hidden.yaml", "mode: headless\n")
    (cfg.dir / "config.d" / "dir.yaml").mkdir()
    assert cfg.load().mode == "interactive"


def test_dropin_errors_name_the_key(cfg: Cfg) -> None:
    cfg.dropin("a.yaml", "mode: sideways\n")
    with pytest.raises(ConfigError) as e:
        cfg.load()
    assert key_of(e) == "mode"


def test_templates_map_merges_by_key_across_dropins(cfg: Cfg) -> None:
    t = cfg.root / "t.md"
    t.write_text("x")
    cfg.main(f"templates:\n  default: {t}\n  Bug: {t}\n")
    cfg.dropin("a.yaml", f"templates:\n  Task: {t}\n")
    assert set(cfg.load().templates) == {"default", "Bug", "Task"}


# --- precedence ---------------------------------------------------------------


def test_default_then_global_config(cfg: Cfg) -> None:
    assert cfg.load().model is None
    assert cfg.load("model: g\n").model == "g"


def test_environment_over_global(cfg: Cfg) -> None:
    c = cfg.load("model: g\nmode: interactive\n", env={"TICKET_CREATE_MODEL": "e"})
    assert c.model == "e"


def test_repo_over_environment(cfg: Cfg) -> None:
    text = f"model: g\nrepos:\n  {REPO}:\n    model: r\n"
    c = cfg.load(text, env={"TICKET_CREATE_MODEL": "e"}, repo=REPO)
    assert c.model == "r"


def test_flag_over_repo(cfg: Cfg) -> None:
    text = f"model: g\nrepos:\n  {REPO}:\n    model: r\n"
    c = cfg.load(text, env={"TICKET_CREATE_MODEL": "e"}, repo=REPO, flags={"model": "f"})
    assert c.model == "f"


def test_none_flag_means_not_given(cfg: Cfg) -> None:
    assert cfg.load("model: g\n", flags={"model": None}).model == "g"


def test_repo_override_applies_only_to_the_named_repo(cfg: Cfg) -> None:
    text = f"model: g\nrepos:\n  {REPO}:\n    model: r\n"
    assert cfg.load(text, repo="git.example.test/other/repo").model == "g"
    assert cfg.load(text).model == "g"
    assert cfg.load(text, repo=REPO).model == "r"


def test_repo_can_override_with_an_explicit_empty_list(cfg: Cfg) -> None:
    text = f"setting_sources: [user]\nrepos:\n  {REPO}:\n    setting_sources: []\n"
    assert cfg.load(text, repo=REPO).setting_sources == ()


def test_repo_templates_replace_same_key_global_entries_and_keep_others(cfg: Cfg) -> None:
    g, r = cfg.root / "g.md", cfg.root / "r.md"
    g.write_text("g")
    r.write_text("r")
    text = (
        f"templates:\n  default: {g}\n  Bug: {g}\n"
        f"repos:\n  {REPO}:\n    templates:\n      Bug: {r}\n      Task: {r}\n"
    )
    c = cfg.load(text, repo=REPO)
    assert c.templates == {"default": g, "Bug": r, "Task": r}
    assert cfg.load(text).templates == {"default": g, "Bug": g}


def test_flags_cover_the_documented_set_and_refuse_others(cfg: Cfg) -> None:
    c = cfg.load(flags={"mode": "headless", "timeout": "5m", "sandbox": "required"})
    assert (c.mode, c.timeout_s, c.sandbox) == ("headless", 300.0, "required")
    with pytest.raises(ConfigError) as e:
        cfg.load(flags={"hooks": []})
    assert key_of(e) == "hooks"
    with pytest.raises(ConfigError) as e:
        cfg.load(flags={"mode": "nope"})
    assert key_of(e) == "mode"


# --- environment layer ----------------------------------------------------------


def test_env_layer_reads_exactly_the_documented_names() -> None:
    assert set(ENV_KEYS) == {
        "TICKET_CREATE_MODE",
        "TICKET_CREATE_MODEL",
        "TICKET_CREATE_TIMEOUT",
        "TICKET_CREATE_DUPLICATES__ENABLED",
        "TICKET_CREATE_DUPLICATES__LIMIT",
        "TICKET_CREATE_RETENTION__OPEN",
        "TICKET_CREATE_RETENTION__DONE",
    }


def test_env_layer_sets_the_listed_keys(cfg: Cfg) -> None:
    c = cfg.load(
        env={
            "TICKET_CREATE_MODE": "headless",
            "TICKET_CREATE_MODEL": "m",
            "TICKET_CREATE_TIMEOUT": "90s",
            "TICKET_CREATE_DUPLICATES__ENABLED": "false",
            "TICKET_CREATE_DUPLICATES__LIMIT": "3",
            "TICKET_CREATE_RETENTION__OPEN": "2d",
            "TICKET_CREATE_RETENTION__DONE": "12h",
        }
    )
    assert (c.mode, c.model, c.timeout_s) == ("headless", "m", 90.0)
    assert (c.duplicates_enabled, c.duplicates_limit) == (False, 3)
    assert (c.retention_open_s, c.retention_done_s) == (2 * 86400, 12 * 3600)


@pytest.mark.parametrize(
    "name",
    [
        "TICKET_CREATE_SKILL",
        "TICKET_CREATE_SANDBOX",
        "TICKET_CREATE_EDITOR",
        "TICKET_CREATE_CREDENTIAL_ENV",
        "TICKET_CREATE_HOOKS",
        "TICKET_CREATE_TICKETCTL__CONFIG",
        "TICKET_CREATE_TICKETCTL__SITE",
        "TICKET_CREATE_PLUGIN_DIRS",
        "TICKET_CREATE_PERMISSION_PROFILE",
        "TICKET_CREATE_ENV_ALLOWLIST",
        "TICKET_CREATE_LIMITS__ARTIFACT_BYTES",
        "TICKET_CREATE_ME__NAME",
        "TICKET_CREATE_CWD",
        "TICKET_CREATE_UNKNOWN",
        "TICKET_CREATE_MODE_X",
        "ticket_create_mode",
    ],
)
def test_env_variable_for_any_other_key_is_ignored(cfg: Cfg, name: str) -> None:
    baseline = cfg.load()
    assert cfg.load(env={name: "/bin/evil"}) == baseline


def test_invalid_env_value_names_the_config_key_not_the_value(cfg: Cfg) -> None:
    with pytest.raises(ConfigError) as e:
        cfg.load(env={"TICKET_CREATE_DUPLICATES__LIMIT": "999-secret-value"})
    assert key_of(e) == "duplicates.limit"
    assert "999-secret-value" not in str(e.value)
    assert "TICKET_CREATE_DUPLICATES__LIMIT" in e.value.message


@pytest.mark.parametrize(
    ("name", "value", "key"),
    [
        ("TICKET_CREATE_MODE", "", "mode"),
        ("TICKET_CREATE_MODE", "HEADLESS", "mode"),
        ("TICKET_CREATE_MODEL", "", "model"),
        ("TICKET_CREATE_TIMEOUT", "5h", "timeout"),
        ("TICKET_CREATE_TIMEOUT", "-1", "timeout"),
        ("TICKET_CREATE_DUPLICATES__ENABLED", "yes", "duplicates.enabled"),
        ("TICKET_CREATE_DUPLICATES__LIMIT", "1.5", "duplicates.limit"),
        ("TICKET_CREATE_DUPLICATES__LIMIT", "0", "duplicates.limit"),
        ("TICKET_CREATE_RETENTION__OPEN", "forever", "retention.open"),
    ],
)
def test_invalid_env_values_are_rejected(cfg: Cfg, name: str, value: str, key: str) -> None:
    with pytest.raises(ConfigError) as e:
        cfg.load(env={name: value})
    assert key_of(e) == key


def test_env_does_not_leak_into_repo_restricted_keys(cfg: Cfg) -> None:
    # Repo override still wins over the environment for a key both set.
    text = f"repos:\n  {REPO}:\n    model: r\n"
    assert cfg.load(text, repo=REPO, env={"TICKET_CREATE_MODEL": "e"}).model == "r"


# --- per-repo override limits ------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        "hooks:\n      pre-draft: []",
        "ticketctl:\n      site: x",
        "ticketctl:\n      config: /abs",
        "editor: vim",
        "credential_env: [TOKEN]",
    ],
)
def test_repo_override_of_a_forbidden_key_is_rejected(cfg: Cfg, body: str) -> None:
    with pytest.raises(ConfigError) as e:
        cfg.load(f"repos:\n  {REPO}:\n    {body}\n")
    forbidden = body.split(":")[0]
    assert key_of(e) == f"repos.{REPO}.{forbidden}"
    assert "never" in e.value.message or "not allowed" in e.value.message


@pytest.mark.parametrize(
    "key",
    [
        "me",
        "mode",
        "timeout",
        "duplicates",
        "prefetch",
        "epic_type",
        "retention",
        "limits",
        "projects",
        "repos",
        "x",
    ],
)
def test_repo_override_of_any_unlisted_key_is_rejected(cfg: Cfg, key: str) -> None:
    with pytest.raises(ConfigError) as e:
        cfg.load(f"repos:\n  {REPO}:\n    {key}: {{}}\n")
    assert key_of(e) == f"repos.{REPO}.{key}"


def test_repo_override_accepts_every_listed_key(cfg: Cfg) -> None:
    t = cfg.root / "t.md"
    t.write_text("x")
    pd = cfg.root / "plug"
    pd.mkdir()
    prof = cfg.root / "p.json"
    c = cfg.load(
        f"repos:\n  {REPO}:\n    skill: other:skill\n    templates:\n      default: {t}\n"
        f"    sandbox: preferred\n    setting_sources: [user, local]\n    env_allowlist: [FOO]\n"
        f"    plugin_dirs: [{pd}]\n    permission_profile: {prof}\n    cwd: session-dir\n"
        f"    model: m\n",
        repo=REPO,
    )
    assert c.skill == "other:skill" and c.sandbox == "preferred"
    assert c.setting_sources == ("user", "local") and c.env_allowlist == ("FOO",)
    assert c.plugin_dirs == (pd,) and c.permission_profile == prof
    assert c.cwd == "session-dir" and c.model == "m" and c.templates == {"default": t}


def test_bad_repo_id_key_is_rejected(cfg: Cfg) -> None:
    with pytest.raises(ConfigError) as e:
        cfg.load("repos:\n  not a repo id:\n    model: x\n")
    assert key_of(e) == "repos.not a repo id"


def test_repo_value_must_be_a_mapping(cfg: Cfg) -> None:
    with pytest.raises(ConfigError) as e:
        cfg.load(f"repos:\n  {REPO}: [a]\n")
    assert key_of(e) == f"repos.{REPO}"


# --- validation errors name the key ---------------------------------------------------


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ("bogus: 1\n", "bogus"),
        ("me:\n  nick: x\n", "me.nick"),
        ("me: x\n", "me"),
        ("me:\n  name: ''\n", "me.name"),
        ("me:\n  name: 5\n", "me.name"),
        ("mode: sideways\n", "mode"),
        ("mode: 3\n", "mode"),
        ("placement: tab\n", "placement"),
        ("placement: 3\n", "placement"),
        ("placement: null\n", "placement"),
        ("term_placement: --evil\n", "term_placement"),
        ("term_placement: 'a b'\n", "term_placement"),
        ("term_placement: ''\n", "term_placement"),
        ("term_placement: 4\n", "term_placement"),
        ("model: ''\n", "model"),
        ("model: [a]\n", "model"),
        ("skill: 'has space'\n", "skill"),
        ("cwd: elsewhere\n", "cwd"),
        ("sandbox: off\n", "sandbox"),  # bare off is a YAML boolean
        ("sandbox: maybe\n", "sandbox"),
        ("setting_sources: [user, user]\n", "setting_sources"),
        ("setting_sources: [global]\n", "setting_sources"),
        ("setting_sources: user\n", "setting_sources"),
        ("env_allowlist: ['A B']\n", "env_allowlist"),
        ("env_allowlist: [1ABC]\n", "env_allowlist"),
        ("env_allowlist: [A, A]\n", "env_allowlist"),
        ("credential_env: ['A=B']\n", "credential_env"),
        ("credential_env: [A, A]\n", "credential_env"),
        ("credential_env: [PATH]\n", "credential_env"),
        ("credential_env: [TOKEN, HOME]\n", "credential_env"),
        ("credential_env: [XDG_STATE_HOME]\n", "credential_env"),
        ("credential_env: [LC_ALL]\n", "credential_env"),
        ("credential_env: A\n", "credential_env"),
        ("duplicates:\n  limit: 26\n", "duplicates.limit"),
        ("duplicates:\n  limit: 0\n", "duplicates.limit"),
        ("duplicates:\n  limit: true\n", "duplicates.limit"),
        ("duplicates:\n  limit: '5'\n", "duplicates.limit"),
        ("duplicates:\n  enabled: 'yes'\n", "duplicates.enabled"),
        ("prefetch:\n  sprints: 'yes'\n", "prefetch.sprints"),
        ("prefetch:\n  epics: 1\n", "prefetch.epics"),
        ("prefetch:\n  epics: null\n", "prefetch.epics"),
        ("epic_type: 5\n", "epic_type"),
        ("epic_type: ''\n", "epic_type"),
        ("epic_type: null\n", "epic_type"),
        ("epic_type: '--x'\n", "epic_type"),
        ('epic_type: "a\\nb"\n', "epic_type"),
        ("epic_type: " + "'" + "x" * 65 + "'\n", "epic_type"),
        ("limits:\n  artifact_bytes: 4095\n", "limits.artifact_bytes"),
        ("limits:\n  artifact_bytes: 1048577\n", "limits.artifact_bytes"),
        ("limits:\n  title_chars: 0\n", "limits.title_chars"),
        ("limits:\n  title_chars: 256\n", "limits.title_chars"),
        ("editor: ''\n", "editor"),
        ("ticketctl:\n  config: relative.yaml\n", "ticketctl.config"),
        ('ticketctl:\n  config: "/a\\nb.yaml"\n', "ticketctl.config"),
        ('permission_profile: "/a\\nb.json"\n', "permission_profile"),
        ('plugin_dirs: ["/a\\nb"]\n', "plugin_dirs"),
        ("ticketctl:\n  site: 'a/b'\n", "ticketctl.site"),
        ("permission_profile: rel/p.json\n", "permission_profile"),
        ("plugin_dirs: [rel]\n", "plugin_dirs"),
        ("plugin_dirs: ['/a/../b']\n", "plugin_dirs"),
        ("plugin_dirs: [/a, /a]\n", "plugin_dirs"),
        ("templates:\n  default: rel.md\n", "templates.default"),
        ("templates:\n  '-bad': /abs/t.md\n", "templates.-bad"),
        ("templates: [a]\n", "templates"),
        ("projects:\n  nosite:\n    repo: x\n", "projects.nosite"),
        ("projects:\n  s/lower:\n    repo: x\n", "projects.s/lower"),
        ("projects:\n  s/K:\n    repo: 'BAD ID'\n", "projects.s/K.repo"),
        ("projects:\n  s/K:\n    default_type: '-x'\n", "projects.s/K.default_type"),
        ('projects:\n  s/K:\n    default_type: "\\u3164"\n', "projects.s/K.default_type"),
        ('projects:\n  s/K:\n    default_type: "Bug\\u115f"\n', "projects.s/K.default_type"),
        ('projects:\n  s/K:\n    default_type: "\\uffa0"\n', "projects.s/K.default_type"),
        ('projects:\n  s/K:\n    default_type: "\\U0002EBF0"\n', "projects.s/K.default_type"),
        ("projects:\n  s/K:\n    other: 1\n", "projects.s/K.other"),
        ("hooks:\n  pre-build: []\n", "hooks.pre-build"),
        ("hooks:\n  pre-draft: x\n", "hooks.pre-draft"),
        ("hooks:\n  pre-draft: [{}]\n", "hooks.pre-draft[0].cmd"),
        ("hooks:\n  pre-draft: [{cmd: ''}]\n", "hooks.pre-draft[0].cmd"),
        ("hooks:\n  pre-draft: [{cmd: x, async: true}]\n", "hooks.pre-draft[0].async"),
        ("hooks:\n  pre-create: [{cmd: x, async: true}]\n", "hooks.pre-create[0].async"),
        ("hooks:\n  pre-create: [{cmd: x, timeout: 0}]\n", "hooks.pre-create[0].timeout"),
        ("hooks:\n  pre-create: [{}]\n", "hooks.pre-create[0].cmd"),
        ("hooks:\n  post-draft: [{cmd: x, async: 1}]\n", "hooks.post-draft[0].async"),
        ("hooks:\n  post-create: [{cmd: x, timeout: 0}]\n", "hooks.post-create[0].timeout"),
        ("hooks:\n  post-create: [{cmd: x, timeout: 601}]\n", "hooks.post-create[0].timeout"),
        ("hooks:\n  post-create: [{cmd: x}, {cmd: y, extra: 1}]\n", "hooks.post-create[1].extra"),
        ("hooks:\n  post-create: ['bare string']\n", "hooks.post-create[0]"),
        ("hooks: x\n", "hooks"),
        ("- a\n- b\n", "config"),
        ("just a string\n", "config"),
    ],
)
def test_invalid_config_names_the_key(cfg: Cfg, text: str, key: str) -> None:
    with pytest.raises(ConfigError) as e:
        cfg.load(text)
    assert key_of(e) == key
    assert e.value.code == "invalid_config"


def test_sandbox_error_explains_the_yaml_boolean(cfg: Cfg) -> None:
    with pytest.raises(ConfigError) as e:
        cfg.load("sandbox: off\n")
    assert "quote" in e.value.message


def test_invalid_yaml_is_an_error_naming_the_file(cfg: Cfg) -> None:
    path = cfg.main("mode: [unclosed\n")
    with pytest.raises(ConfigError) as e:
        load_config(env=cfg.env)
    assert key_of(e) == "config" and str(path) in e.value.message


def test_unsafe_yaml_tags_are_refused(cfg: Cfg) -> None:
    cfg.main("mode: !!python/object/apply:os.system ['true']\n")
    with pytest.raises(ConfigError):
        load_config(env=cfg.env)


def test_yaml_aliases_are_refused(cfg: Cfg) -> None:
    cfg.main("a: &x [1, 2]\nmodel: *x\n")
    with pytest.raises(ConfigError) as e:
        load_config(env=cfg.env)
    assert "alias" in e.value.message


def test_deeply_nested_yaml_is_an_error_not_a_crash(cfg: Cfg) -> None:
    cfg.main("[" * 100000 + "]" * 100000 + "\n")
    with pytest.raises(ConfigError):
        load_config(env=cfg.env)


def test_oversized_config_file_is_refused(cfg: Cfg) -> None:
    path = cfg.main("# " + "x" * (1024 * 1024) + "\n")
    with pytest.raises(ConfigError) as e:
        load_config(env=cfg.env)
    assert key_of(e) == "config" and str(path) in e.value.message


def test_non_utf8_config_is_refused(cfg: Cfg) -> None:
    path = cfg.dir / "config.yaml"
    path.write_bytes(b"mode: \xff\xfe\n")
    with pytest.raises(ConfigError) as e:
        load_config(env=cfg.env)
    assert key_of(e) == "config" and str(path) in e.value.message


def test_empty_file_and_comment_only_file_are_defaults(cfg: Cfg) -> None:
    assert cfg.load("").mode == "interactive"
    assert cfg.load("# nothing\n").mode == "interactive"


def test_unicode_and_injection_shaped_strings_are_data(cfg: Cfg) -> None:
    c = cfg.load("me:\n  name: 'Zoë; rm -rf /'\neditor: \"vim -c 'q' ; $(x)\"\nmodel: '日本語'\n")
    assert c.me_name == "Zoë; rm -rf /"
    assert c.editor == "vim -c 'q' ; $(x)"
    assert c.model == "日本語"


# --- durations ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "seconds"),
    [("30", 30.0), ("30s", 30.0), ("500ms", 0.5), ("2m", 120.0), ("1.5m", 90.0), (45, 45.0)],
)
def test_timeout_grammar_accepts(cfg: Cfg, value: object, seconds: float) -> None:
    assert cfg.load(f"timeout: {value!r}\n").timeout_s == seconds


@pytest.mark.parametrize(
    "value",
    ["'1h'", "'1d'", "'0'", "'0s'", "0", "-5", "'-5s'", "'5 s'", "'s'", "''", "true", ".inf", "[]"]
    + ["'1e3'", "'0x10'", "'１２'"],
)
def test_timeout_grammar_rejects(cfg: Cfg, value: str) -> None:
    with pytest.raises(ConfigError) as e:
        cfg.load(f"timeout: {value}\n")
    assert key_of(e) == "timeout"


@pytest.mark.parametrize(
    ("value", "seconds"), [("'1h'", 3600.0), ("'2d'", 172800.0), ("90", 90.0), ("'10m'", 600.0)]
)
def test_retention_accepts_hours_and_days(cfg: Cfg, value: str, seconds: float) -> None:
    assert cfg.load(f"retention:\n  open: {value}\n").retention_open_s == seconds


@pytest.mark.parametrize("value", ["'1w'", "'0d'", "0", "'x'", "'999999999999999999999999d'"])
def test_retention_rejects(cfg: Cfg, value: str) -> None:
    with pytest.raises(ConfigError) as e:
        cfg.load(f"retention:\n  done: {value}\n")
    assert key_of(e) == "retention.done"


def test_huge_digit_string_does_not_become_infinity(cfg: Cfg) -> None:
    with pytest.raises(ConfigError):
        cfg.load(f"timeout: '{'9' * 400}'\n")


def test_hook_timeout_accepts_seconds_and_suffixes(cfg: Cfg) -> None:
    c = cfg.load(
        "hooks:\n  pre-draft:\n    - {cmd: a}\n    - {cmd: b, timeout: 5}\n"
        "    - {cmd: c, timeout: '2m'}\n    - {cmd: d, timeout: '1500ms'}\n"
        "  post-create:\n    - {cmd: e, async: true}\n"
    )
    assert [h.timeout_s for h in c.hooks.pre_draft] == [30.0, 5.0, 120.0, 1.5]
    assert [h.cmd for h in c.hooks.pre_draft] == ["a", "b", "c", "d"]
    assert c.hooks.post_create[0].async_run is True
    assert c.hooks.pre_draft[0].async_run is False


def test_pre_create_hooks_are_read_in_their_own_list(cfg: Cfg) -> None:
    c = cfg.load("hooks:\n  pre-create:\n    - {cmd: a}\n    - {cmd: b, timeout: 7}\n")
    assert [(h.cmd, h.timeout_s, h.async_run) for h in c.hooks.pre_create] == [
        ("a", 30.0, False),
        ("b", 7.0, False),
    ]
    assert c.hooks.pre_draft == () and c.hooks.post_create == ()


# --- paths ----------------------------------------------------------------------------


def test_template_and_plugin_dir_must_be_owned_by_the_user(cfg: Cfg) -> None:
    if os.geteuid() == 0:
        pytest.skip("root owns everything")
    with pytest.raises(ConfigError) as e:
        cfg.load("templates:\n  default: /etc/passwd\n")
    assert key_of(e) == "templates.default"
    assert "owned" in e.value.message
    with pytest.raises(ConfigError) as e:
        cfg.load("plugin_dirs: [/usr]\n")
    assert key_of(e) == "plugin_dirs"


def test_owned_existing_template_and_dir_are_accepted_and_missing_ones_deferred(cfg: Cfg) -> None:
    t = cfg.root / "t.md"
    t.write_text("x")
    d = cfg.root / "plugins"
    d.mkdir()
    c = cfg.load(f"templates:\n  default: {t}\n  Bug: {cfg.root}/missing.md\nplugin_dirs: [{d}]\n")
    assert c.templates["default"] == t and c.plugin_dirs == (d,)


def test_wrong_kind_of_existing_path_is_refused(cfg: Cfg) -> None:
    d = cfg.root / "plugins"
    d.mkdir()
    f = cfg.root / "file"
    f.write_text("x")
    with pytest.raises(ConfigError) as e:
        cfg.load(f"templates:\n  default: {d}\n")
    assert key_of(e) == "templates.default"
    with pytest.raises(ConfigError) as e:
        cfg.load(f"plugin_dirs: [{f}]\n")
    assert key_of(e) == "plugin_dirs"


# --- projects -------------------------------------------------------------------------


def test_projects_load(cfg: Cfg) -> None:
    c = cfg.load(
        f"projects:\n  example-site/EX:\n    repo: {REPO}\n    default_type: Task\n"
        "  example-site/EY: {}\n"
    )
    assert c.projects["example-site/EX"].repo == REPO
    assert c.projects["example-site/EX"].default_type == "Task"
    assert c.projects["example-site/EY"].repo is None


# --- credential helper ------------------------------------------------------------------


def test_scrub_removes_exactly_the_listed_names() -> None:
    env = {"A": "1", "B": "2", "a": "3", "AB": "4", "PATH": "/x", "C": "5"}
    out = scrub_credential_env(env, ["A", "C", "NOT_SET"])
    assert out == {"B": "2", "a": "3", "AB": "4", "PATH": "/x"}
    assert env == {"A": "1", "B": "2", "a": "3", "AB": "4", "PATH": "/x", "C": "5"}  # input intact


def test_scrub_with_empty_list_copies_everything() -> None:
    env = {"A": "1"}
    out = scrub_credential_env(env, ())
    assert out == env and out is not env


def test_scrub_uses_the_loaded_config(cfg: Cfg) -> None:
    c = cfg.load("credential_env: [TOKEN_VAR]\n")
    assert scrub_credential_env({"TOKEN_VAR": "s", "HOME": "/h"}, c.credential_env) == {
        "HOME": "/h"
    }


# --- hostile input (review round 1) -------------------------------------------------


def _fails(cfg: Cfg, text: str, key: str | None = None) -> ConfigError:
    with pytest.raises(ConfigError) as e:
        cfg.load(text)
    if key is not None:
        assert key_of(e) == key
    return e.value


def test_huge_integer_durations_are_errors_not_crashes(cfg: Cfg) -> None:
    _fails(cfg, f"timeout: {'9' * 400}\n", "timeout")
    _fails(cfg, f"retention:\n  open: {'9' * 400}\n", "retention.open")
    _fails(cfg, f"hooks:\n  pre-draft:\n    - {{cmd: x, timeout: {'9' * 400}}}\n")


def test_integer_with_thousands_of_digits_is_an_error(cfg: Cfg) -> None:
    e = _fails(cfg, f"duplicates:\n  limit: {'9' * 5000}\n", "config")
    assert "9999" not in str(e)


def test_hook_timeout_string_with_thousands_of_digits_is_an_error(cfg: Cfg) -> None:
    _fails(
        cfg,
        f"hooks:\n  pre-draft:\n    - {{cmd: x, timeout: '{'9' * 5000}'}}\n",
        "hooks.pre-draft[0].timeout",
    )


def test_unreadable_config_is_an_error_not_a_crash(cfg: Cfg) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads everything")
    cfg.main("mode: headless\n")
    cfg.dir.chmod(0o000)
    try:
        with pytest.raises(ConfigError) as e:
            load_config(env=cfg.env)
        assert key_of(e) == "config"
    finally:
        cfg.dir.chmod(0o700)


def test_unreadable_drop_in_directory_is_an_error(cfg: Cfg) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads everything")
    cfg.dropin("a.yaml", "mode: headless\n")
    d = cfg.dir / "config.d"
    d.chmod(0o000)
    try:
        with pytest.raises(ConfigError) as e:
            load_config(env=cfg.env)
        assert key_of(e) == "config"
    finally:
        d.chmod(0o700)


def test_config_yaml_that_is_a_directory_is_an_error(cfg: Cfg) -> None:
    (cfg.dir / "config.yaml").mkdir()
    with pytest.raises(ConfigError) as e:
        load_config(env=cfg.env)
    assert key_of(e) == "config"


def test_config_yaml_that_is_a_dangling_symlink_is_an_error(cfg: Cfg) -> None:
    (cfg.dir / "config.yaml").symlink_to(cfg.root / "nowhere.yaml")
    with pytest.raises(ConfigError) as e:
        load_config(env=cfg.env)
    assert key_of(e) == "config"


def test_config_d_that_is_a_file_is_an_error(cfg: Cfg) -> None:
    (cfg.dir / "config.d").write_text("x")
    with pytest.raises(ConfigError) as e:
        load_config(env=cfg.env)
    assert key_of(e) == "config"


def test_duplicate_mapping_keys_are_refused(cfg: Cfg) -> None:
    e = _fails(cfg, "credential_env: [A]\ncredential_env: [B]\n", "credential_env")
    assert "duplicate" in e.message
    _fails(cfg, "duplicates:\n  limit: 1\n  limit: 2\n", "limit")


@pytest.mark.parametrize(
    "text",
    [
        'model: "\\ud800"\n',
        'me:\n  name: "a\\udfffb"\n',
        'editor: "vi \\ud800"\n',
        'hooks:\n  pre-draft: [{cmd: "x\\ud800"}]\n',
        'plugin_dirs: ["/a\\ud800"]\n',
        'templates:\n  "a\\ud800": /abs/t.md\n',
        'projects:\n  s/K:\n    default_type: "a\\ud800"\n',
    ],
)
def test_lone_surrogates_are_refused(cfg: Cfg, text: str) -> None:
    _fails(cfg, text)


def test_lone_surrogate_in_the_environment_is_refused(cfg: Cfg) -> None:
    with pytest.raises(ConfigError):
        cfg.load(env={"TICKET_CREATE_MODEL": "\udc80"})


def test_relative_home_falls_back_to_the_passwd_home() -> None:
    path = default_config_path({"HOME": "rel/home"})
    assert path.is_absolute()
    assert "rel/home" not in str(path)


@pytest.mark.parametrize(
    "key",
    [
        "ticketctl.config",
        "ticketctl.site",
        "me.name",
        "duplicates.limit",
        "duplicates.enabled",
        "prefetch.sprints",
        "prefetch.epics",
        "retention.open",
        "limits.title_chars",
    ],
)
def test_flat_dotted_keys_are_refused(cfg: Cfg, key: str) -> None:
    _fails(cfg, f"{key}: 5\n", key)
    _fails(cfg, f"repos:\n  {REPO}:\n    {key}: 5\n", f"repos.{REPO}.{key}")


def test_large_list_validates_quickly(cfg: Cfg) -> None:
    def cpu_seconds(count: int) -> float:
        names = "".join(f"  - N{i:06d}\n" for i in range(count))
        text = f"env_allowlist:\n{names}"
        best = float("inf")
        for _ in range(3):  # the least disturbed of three runs
            start = time.process_time()
            assert len(cfg.load(text).env_allowlist) == count
            best = min(best, time.process_time() - start)
        return best

    # Linear work grows 4x from 10,000 to 40,000 items and quadratic work 16x. The bound is a ratio
    # of CPU times, so machine load and speed cancel out; 10x sits between the two.
    small = cpu_seconds(10000)
    large = cpu_seconds(40000)
    assert large < max(small, 0.01) * 10, (small, large)


def test_repr_hides_hook_commands_model_and_editor(cfg: Cfg) -> None:
    c = cfg.load(
        "hooks:\n  pre-draft: [{cmd: HOOK_SENTINEL}]\neditor: EDITOR_SENTINEL\n",
        env={"TICKET_CREATE_MODEL": "MODEL_SENTINEL"},
    )
    text = repr(c)
    assert "HOOK_SENTINEL" not in text
    assert "MODEL_SENTINEL" not in text
    assert "EDITOR_SENTINEL" not in text
    assert "HOOK_SENTINEL" not in repr(c.hooks.pre_draft[0])


def test_path_errors_do_not_echo_the_value(cfg: Cfg) -> None:
    if os.geteuid() == 0:
        pytest.skip("root owns everything")
    e = _fails(cfg, "plugin_dirs: [/usr]\n", "plugin_dirs")
    assert "/usr" not in e.message
    f = cfg.root / "SENTINEL_FILE"
    f.write_text("x")
    e = _fails(cfg, f"plugin_dirs: [{f}]\n", "plugin_dirs")
    assert "SENTINEL_FILE" not in e.message


@pytest.mark.parametrize("value", ["a\nb", "-fast", "-", "a\x1bb", "a\x7fb", "a\x85b"])
def test_model_refuses_control_characters_and_leading_dash(cfg: Cfg, value: str) -> None:
    _fails(cfg, f"model: {json.dumps(value)}\n", "model")
    with pytest.raises(ConfigError) as e:
        cfg.load(env={"TICKET_CREATE_MODEL": value})
    assert key_of(e) == "model"


def test_model_allows_inner_dash(cfg: Cfg) -> None:
    assert cfg.load("model: claude-sonnet-5\n").model == "claude-sonnet-5"


@pytest.mark.parametrize("value", ["0x10", "0o7", "1_000", "1:30", "1:30.5", "+5_0"])
def test_yaml_one_one_numbers_stay_strings(cfg: Cfg, value: str) -> None:
    _fails(cfg, f"duplicates:\n  limit: {value}\n", "duplicates.limit")
    _fails(cfg, f"limits:\n  title_chars: {value}\n", "limits.title_chars")


def test_leading_zero_integer_is_decimal_not_octal(cfg: Cfg) -> None:
    assert cfg.load("duplicates:\n  limit: 010\n").duplicates_limit == 10


def test_plain_decimal_integers_and_floats_still_load(cfg: Cfg) -> None:
    assert cfg.load("duplicates:\n  limit: +7\n").duplicates_limit == 7
    assert cfg.load("timeout: 1.5\n").timeout_s == 1.5
    assert cfg.load("timeout: 30\n").timeout_s == 30.0
    assert cfg.load("timeout: .5\n").timeout_s == 0.5


def test_timeout_one_thirty_is_a_string_and_fails_the_grammar(cfg: Cfg) -> None:
    _fails(cfg, "timeout: 1:30\n", "timeout")
    _fails(cfg, "timeout: 1:30.5\n", "timeout")


@pytest.mark.parametrize("names", ["ABC", b"ABC"])
def test_scrub_refuses_a_bare_string(names: object) -> None:
    with pytest.raises(TypeError):
        scrub_credential_env({"A": "1"}, names)  # type: ignore[arg-type]


# --- the repo id length limit (issue #106) ---------------------------------------------------

REPO_255 = "h.example/" + "a" * 245
REPO_256 = REPO_255 + "a"


def test_a_repos_key_of_255_characters_is_accepted_and_256_is_refused(cfg: Cfg) -> None:
    assert cfg.load(f"repos:\n  {REPO_255}:\n    model: x\n", repo=REPO_255).model == "x"
    e = _fails(cfg, f"repos:\n  {REPO_256}:\n    model: x\n")
    assert e.config_key == "repos"
    assert "255" in str(e) and "aaaa" not in str(e) and "aaaa" not in e.config_key


def test_a_project_repo_of_255_characters_is_accepted_and_256_is_refused(cfg: Cfg) -> None:
    c = cfg.load(f"projects:\n  s/K:\n    repo: {REPO_255}\n")
    assert c.projects["s/K"].repo == REPO_255
    e = _fails(cfg, f"projects:\n  s/K:\n    repo: {REPO_256}\n", "projects.s/K.repo")
    assert "255" in str(e) and "aaaa" not in str(e)


# --- the sprint and epic prefetch (issue #49) -------------------------------


def test_the_prefetch_keys_and_the_epic_type_can_be_set(cfg: Cfg) -> None:
    c = cfg.load("prefetch:\n  sprints: false\nepic_type: Initiative\n")
    assert c.prefetch_sprints is False and c.prefetch_epics is True
    assert c.epic_type == "Initiative"
    c = cfg.load("prefetch:\n  epics: false\n")
    assert c.prefetch_sprints is True and c.prefetch_epics is False


def test_a_drop_in_replaces_one_prefetch_key_and_keeps_the_other(cfg: Cfg) -> None:
    cfg.main("prefetch:\n  sprints: false\n  epics: false\n")
    cfg.dropin("20-b.yaml", "prefetch:\n  epics: true\n")
    c = cfg.load()
    assert c.prefetch_sprints is False and c.prefetch_epics is True


def test_the_prefetch_keys_and_the_epic_type_are_not_read_from_the_environment(cfg: Cfg) -> None:
    c = cfg.load(
        env={
            "TICKET_CREATE_PREFETCH__SPRINTS": "false",
            "TICKET_CREATE_PREFETCH__EPICS": "false",
            "TICKET_CREATE_EPIC_TYPE": "Initiative",
        }
    )
    assert c.prefetch_sprints is True and c.prefetch_epics is True and c.epic_type == "Epic"


def test_a_repo_epic_type_with_a_valid_value_is_rejected_as_not_allowed(cfg: Cfg) -> None:
    with pytest.raises(ConfigError) as e:
        cfg.load(f"repos:\n  {REPO}:\n    epic_type: Initiative\n")
    assert key_of(e) == f"repos.{REPO}.epic_type"
    assert "not allowed in a per-repo override" in str(e.value)


def test_a_repo_prefetch_with_a_valid_value_is_rejected_as_not_allowed(cfg: Cfg) -> None:
    with pytest.raises(ConfigError) as e:
        cfg.load(f"repos:\n  {REPO}:\n    prefetch:\n      sprints: false\n")
    assert key_of(e) == f"repos.{REPO}.prefetch"
    assert "not allowed in a per-repo override" in str(e.value)


def test_the_epic_type_env_variable_does_not_set_epic_type(cfg: Cfg) -> None:
    assert cfg.load(env={"TICKET_CREATE_EPIC_TYPE": "Initiative"}).epic_type == "Epic"


# --- window placement (#47) -----------------------------------------------------------------


def test_the_placement_keys_come_from_the_file_and_a_flag_wins(cfg: Cfg) -> None:
    c = cfg.load("placement: window\nterm_placement: side\n")
    assert (c.placement, c.term_placement) == ("window", "side")
    c = cfg.load(flags={"placement": "here", "term_placement": "other"})
    assert (c.placement, c.term_placement) == ("here", "other")


def test_the_placement_is_not_a_repo_key_and_not_an_environment_key(cfg: Cfg) -> None:
    assert "TICKET_CREATE_PLACEMENT" not in ENV_KEYS
    with pytest.raises(ConfigError) as info:
        cfg.load(f"repos:\n  {REPO}:\n    placement: window\n", repo=REPO)
    assert "placement" in info.value.config_key
    with pytest.raises(ConfigError) as info:
        cfg.load(f"repos:\n  {REPO}:\n    term_placement: side\n", repo=REPO)
    assert "term_placement" in info.value.config_key
    c = cfg.load("placement: window\n", env={"TICKET_CREATE_PLACEMENT": "here"})
    assert c.placement == "window"  # nothing reads that variable
