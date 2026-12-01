"""
The installer: settings-file handling, profiles, answer validation and the
mapping from answers to settings. No network, no server; the database test
uses a temp folder.
"""

import json
import os

import pytest

from installer import envfile, profiles, runctl, wizard


# ── .env handling ───────────────────────────────────────────────────────────

def test_update_env_creates_a_file_with_header_and_values(tmp_path):
    path = tmp_path / ".env"
    envfile.update_env(path, {"AI_NAME": "Juniper", "WEB_PORT": "8080"}, header="# hello\n")
    text = path.read_text(encoding="utf-8")
    assert text.startswith("# hello\n")
    assert envfile.read_env(path) == {"AI_NAME": "Juniper", "WEB_PORT": "8080"}


def test_update_env_replaces_in_place_and_keeps_everything_else(tmp_path):
    path = tmp_path / ".env"
    path.write_text("# my note\nAI_NAME=Old\n\n# CUSTOM=commented\nCUSTOM_KEY=keep me\n",
                    encoding="utf-8")
    envfile.update_env(path, {"AI_NAME": "New", "ADDED": "1"})
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "# my note"
    assert lines[1] == "AI_NAME=New"          # replaced where it was
    assert "# CUSTOM=commented" in lines      # a commented line is not a setting
    assert "CUSTOM_KEY=keep me" in lines
    assert lines[-1] == "ADDED=1"


@pytest.mark.parametrize("value", [
    "Sam O'Neil", 'said "hi"', "back\\slash", "with # hash", "two  spaces", "plain", "",
    "sk-ant-api03-AbC_123-xyz", "https://pattern.example.org", "Zoë",
])
def test_values_survive_a_round_trip_through_python_dotenv(tmp_path, value):
    dotenv = pytest.importorskip("dotenv")
    path = tmp_path / ".env"
    envfile.update_env(path, {"KEY": value})
    assert envfile.read_env(path)["KEY"] == value
    assert dotenv.dotenv_values(path)["KEY"] == value


def test_a_byte_order_mark_is_detected_and_does_not_hide_the_first_key(tmp_path):
    path = tmp_path / ".env"
    path.write_bytes(b"\xef\xbb\xbfAI_NAME=Juniper\n")
    assert envfile.has_bom(path)
    assert envfile.read_env(path) == {"AI_NAME": "Juniper"}
    envfile.update_env(path, {"USER_NAME": "Sam"})
    assert not envfile.has_bom(path)          # rewritten as plain UTF-8


# ── Profiles ────────────────────────────────────────────────────────────────

def test_lean_turns_background_activity_off_and_full_turns_it_on():
    lean, full = profiles.profile_values("lean"), profiles.profile_values("full")
    assert lean["SYSTEM_PULSE_ENABLED"] == "false" and full["SYSTEM_PULSE_ENABLED"] == "true"
    assert lean["CURIOSITY_ENABLED"] == "false" and full["CURIOSITY_ENABLED"] == "true"
    assert lean[profiles.PROFILE_KEY] == "lean" and full[profiles.PROFILE_KEY] == "full"
    assert set(lean) == set(full)
    with pytest.raises(ValueError):
        profiles.profile_values("medium")


def test_profile_settings_are_real_config_settings():
    import config
    for key in profiles.PROFILE_SETTINGS["lean"]:
        assert hasattr(config, key), key


# ── Answers ─────────────────────────────────────────────────────────────────

def _answers(**overrides):
    base = dict(where="home", ai_name="Juniper", user_name="Sam", username="sam",
                password="long enough pw", api_key="sk-ant-x", timezone="Europe/Berlin",
                profile="lean")
    base.update(overrides)
    return wizard.Answers(**base)


def test_validate_accepts_a_good_set_and_names_each_problem():
    wizard.validate(_answers())
    with pytest.raises(wizard.SetupError) as e:
        wizard.validate(_answers(username="Sam!", timezone="Mars/Olympus", api_key="",
                                 password="short", profile="medium"))
    message = str(e.value)
    for field in ("username", "timezone", "api_key", "password", "profile"):
        assert field in message


@pytest.mark.parametrize("name,ok", [("sam", True), ("sam_2-x", True), ("Sam", False),
                                     ("2sam", False), ("unknown", False), ("", False),
                                     ("a" * 33, False)])
def test_username_rules(name, ok):
    assert (wizard._check_username(name) is None) is ok


def test_home_install_listens_locally_unless_the_network_is_chosen():
    assert wizard.env_values(_answers())["WEB_HOST"] == "127.0.0.1"
    assert wizard.env_values(_answers(lan=True))["WEB_HOST"] == "0.0.0.0"
    # A server always sits behind its own web server.
    vps = wizard.env_values(_answers(where="vps", lan=True, domain="pattern.example.org"))
    assert vps["WEB_HOST"] == "127.0.0.1"
    assert vps["FILE_SHARE_BASE_URL"] == "https://pattern.example.org"


def test_extras_are_off_unless_chosen_and_secrets_only_written_when_given():
    plain = wizard.env_values(_answers())
    assert plain["TELEGRAM_ENABLED"] == plain["BLOG_ENABLED"] == plain["NEWSPAPER_ENABLED"] == "false"
    assert "GEMINI_API_KEY" not in plain and "TELEGRAM_BOT_TOKEN" not in plain
    chosen = wizard.env_values(_answers(voice=True, gemini_key="g-key", telegram=True,
                                        telegram_token="123:abc", blog=True, newspaper=True))
    assert chosen["GEMINI_API_KEY"] == "g-key" and chosen["TELEGRAM_BOT_TOKEN"] == "123:abc"
    assert chosen["BLOG_ENABLED"] == chosen["DISPATCH_ENABLED"] == "true"
    assert chosen["NEWSPAPER_ENABLED"] == chosen["FEEDS_ENABLED"] == "true"


def test_every_setting_the_wizard_writes_is_read_by_config():
    import config
    written = wizard.env_values(_answers(voice=True, gemini_key="k", telegram=True,
                                         telegram_token="t", where="vps",
                                         domain="pattern.example.org"))
    for key in written:
        if key != profiles.PROFILE_KEY:
            assert hasattr(config, key), key


def test_answers_file_rejects_unknown_keys(tmp_path):
    path = tmp_path / "answers.json"
    path.write_text(json.dumps({"ai_name": "Juniper", "favourite_colour": "green"}),
                    encoding="utf-8")
    with pytest.raises(wizard.SetupError):
        wizard.Answers.from_file(path)


def test_timezone_check():
    assert wizard.check_timezone("Europe/Berlin") is None
    assert wizard.check_timezone("UTC") is None
    assert wizard.check_timezone("Not/AZone") is not None


# ── Run control ─────────────────────────────────────────────────────────────

def test_pid_alive_for_this_process_and_not_for_nonsense():
    assert runctl.pid_alive(os.getpid())
    assert not runctl.pid_alive(None)
    assert not runctl.pid_alive(0)
    assert not runctl.pid_alive(-5)


# ── Google setup ────────────────────────────────────────────────────────────

def test_google_services_match_the_gateways_and_config():
    """The scopes, token files and switches must be the ones the app uses."""
    import config
    from communication.calendar_gateway import CalendarGateway
    from communication.drive_backup_gateway import DriveBackupGateway
    from communication.gmail_gateway import GmailGateway
    from installer import google_setup as g

    assert [g.SERVICES["gmail"]["scope"]] == GmailGateway.SCOPES
    assert [g.SERVICES["calendar"]["scope"]] == CalendarGateway.SCOPES
    assert [g.SERVICES["drive"]["scope"]] == DriveBackupGateway.SCOPES
    assert config.GMAIL_TOKEN_PATH.endswith(g.SERVICES["gmail"]["token"])
    assert config.GOOGLE_CALENDAR_TOKEN_PATH.endswith(g.SERVICES["calendar"]["token"])
    assert config.GOOGLE_DRIVE_BACKUP_TOKEN_PATH.endswith(g.SERVICES["drive"]["token"])
    for path in (config.GMAIL_CREDENTIALS_PATH, config.GOOGLE_CALENDAR_CREDENTIALS_PATH,
                 config.GOOGLE_DRIVE_BACKUP_CREDENTIALS_PATH):
        assert path.endswith(g.CREDENTIALS_NAME)
    for service in g.SERVICES.values():
        assert hasattr(config, service["flag"])


def test_google_credentials_file_must_be_a_desktop_client(tmp_path):
    from installer import google_setup as g
    good = tmp_path / "good.json"
    good.write_text(json.dumps({"installed": {"client_id": "x"}}), encoding="utf-8")
    g.check_credentials_file(good)
    web = tmp_path / "web.json"
    web.write_text(json.dumps({"web": {"client_id": "x"}}), encoding="utf-8")
    with pytest.raises(wizard.SetupError, match="Desktop app"):
        g.check_credentials_file(web)
    junk = tmp_path / "junk.json"
    junk.write_text("not json", encoding="utf-8")
    with pytest.raises(wizard.SetupError):
        g.check_credentials_file(junk)


def test_google_connect_saves_tokens_and_reports_failures(tmp_path, monkeypatch):
    from installer import google_setup as g, paths

    monkeypatch.setattr(paths, "DATA_DIR", tmp_path)

    class _Creds:
        def to_json(self):
            return '{"token": "t"}'

    def fake_consent(scope, no_browser, port):
        if "calendar" in scope:
            raise RuntimeError("access_denied")
        return _Creds()

    monkeypatch.setattr(g, "_consent", fake_consent)
    assert g.connect(["gmail", "calendar"]) == ["gmail"]
    assert (tmp_path / "Gmail_Google_Token.json").read_text(encoding="utf-8") == '{"token": "t"}'
    assert not (tmp_path / "Calendar_Google_Token.json").exists()
