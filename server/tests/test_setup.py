"""First run: .env.example, the setup questions, the configuration check, the model downloader, the bundled wake word."""

from __future__ import annotations

import re
from pathlib import Path

import httpx
import pytest

from server import config, config_check, fetch_models, setup_wizard
from server.config import ENV_OVERRIDES, PROJECT_ROOT, Settings, load_runtime_config, not_set_up, place_search

EXAMPLE = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")


def test_env_example_names_every_setting() -> None:
    listed = set(re.findall(r"^(?:# )?([A-Z][A-Z0-9_]+)=", EXAMPLE, re.M))
    known = set(ENV_OVERRIDES) | {name.upper() for name in Settings.model_fields}
    # config.yaml decides these: audio.stt wins over the environment, and TORVA_DATA_DIR is the name for the folder.
    in_yaml = {f"WHISPER_{name.upper()}" for name in load_runtime_config()["audio"]["stt"]} | {"DATA_DIR"}
    assert known - listed - in_yaml == set()


def test_env_example_holds_no_values_of_anyones_home() -> None:
    values = dict(re.findall(r"^([A-Z][A-Z0-9_]+)=(.*)$", EXAMPLE, re.M))
    private = [k for k in values if re.search(r"KEY|TOKEN|_IP$|_MAC$|_URL$|LATITUDE|LONGITUDE|LOCATION|SSH|NODES", k)]
    assert private and {k: values[k] for k in private if values[k]} == {}


@pytest.mark.parametrize(
    ("name", "value", "says"),
    [
        ("TORVA_LATITUDE", "north", "TORVA_LATITUDE should be a number, not 'north'"),
        ("HOMELAB_NODES", "nas", "HOMELAB_NODES: 'nas' should look like name=192.168.1.20:22"),
        ("NEWS_LOCAL_FEED", "example.com/rss", "NEWS_LOCAL_FEED should look like Name=https://example.com/rss"),
        ("SERVER_PORT", "abc", "SERVER_PORT should be a whole number, not 'abc'"),
    ],
)
def test_a_wrong_value_is_named_in_plain_words(monkeypatch: pytest.MonkeyPatch, name: str, value: str, says: str) -> None:
    monkeypatch.setenv(name, value)
    problems, _notes = config_check.check()
    assert says in problems


def test_check_reports_a_missing_model_and_unused_features(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("LLM_BASE_URL", "HA_URL", "HA_TOKEN"):
        monkeypatch.setenv(name, "")
    monkeypatch.setattr(config_check, "load_runtime_config", lambda: {"location": {}})
    problems, notes = config_check.check()
    assert any(p.startswith("LLM_BASE_URL is empty") for p in problems)
    assert any("HA_URL and HA_TOKEN not set" in n for n in notes)
    assert any("TORVA_LATITUDE" in n for n in notes)
    assert config_check.main() == 1
    assert "PROBLEM  LLM_BASE_URL is empty" in capsys.readouterr().out


def test_a_blank_tool_says_it_is_not_set_up() -> None:
    blank = Settings(ha_url="", ha_token="")
    reply = not_set_up("home_assistant", blank)
    assert reply is not None and "isn't set up yet" in reply["summary"]
    assert reply["not_set_up"] == ["HA_URL", "HA_TOKEN"]
    assert not_set_up("home_assistant", Settings(ha_url="http://ha.example:8123", ha_token="t")) is None
    assert not_set_up("weather", blank) is None


def test_place_search_uses_the_country_and_stays_near_home() -> None:
    cfg = {"location": {"latitude": 40.0, "longitude": -105.0, "country": "US"}}
    assert place_search("the airport", cfg)["countrycodes"] == "us"
    assert "viewbox" not in place_search("the airport", cfg)
    assert place_search("the airport", cfg, near_home=True)["viewbox"] == "-106.000,41.000,-104.000,39.000"
    assert set(place_search("Paris", {}, near_home=True)) == {"q", "format", "limit"}


def test_answers_replace_lines_in_place() -> None:
    text = "# comment\nA=1\n# B=example\nC=\n"
    assert setup_wizard.set_values(text, {"A": "2", "B": "x", "D": "New York"}) == "# comment\nA=2\nB=x\nC=\nD='New York'\n"
    with pytest.raises(ValueError, match="quote"):
        setup_wizard.set_values(text, {"A": "it's"})


def test_an_answer_with_backslashes_is_written_as_typed() -> None:
    assert setup_wizard.set_values("A=\n", {"A": r"\1$x"}) == "A='\\1$x'\n"


@pytest.mark.parametrize(
    ("typed", "in_docker", "address"),
    [
        ("192.168.1.20:11434", True, "http://192.168.1.20:11434"),
        ("http://localhost:11434/", True, "http://host.docker.internal:11434"),
        ("http://localhost:11434", False, "http://localhost:11434"),
        ("https://llm.example.com/api", True, "https://llm.example.com/api"),
    ],
)
def test_addresses_are_completed(typed: str, in_docker: bool, address: str) -> None:
    assert setup_wizard.reachable_from_here(typed, in_docker) == address


def test_llm_address_adds_v1_only_without_a_path() -> None:
    assert setup_wizard.llm_address("http://a:1") == "http://a:1/v1"
    assert setup_wizard.llm_address("http://a:1/openai") == "http://a:1/openai"


def test_find_places_prefers_the_named_region(monkeypatch: pytest.MonkeyPatch) -> None:
    places = [
        {"name": "Portland", "admin1": "Oregon", "country": "United States", "country_code": "US"},
        {"name": "Portland", "admin1": "Maine", "country": "United States", "country_code": "US"},
    ]
    reply = httpx.Response(200, json={"results": places}, request=httpx.Request("GET", "http://x"))
    monkeypatch.setattr(setup_wizard.httpx, "get", lambda *_a, **_k: reply)
    assert [p["admin1"] for p in setup_wizard.find_places("Portland, Maine")] == ["Maine"]
    assert len(setup_wizard.find_places("Portland")) == 2


def test_setup_with_only_enter_uses_the_bundled_model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".env.example").write_text(EXAMPLE, encoding="utf-8")
    monkeypatch.setattr("builtins.input", lambda _q: "")
    env = tmp_path / ".env"
    setup_wizard.run(env, tmp_path / ".env.example", in_docker=True)
    values = setup_wizard.dotenv_values(env)
    assert values["LLM_BASE_URL"] == setup_wizard.BUNDLED_URL and values["COMPOSE_PROFILES"] == "llm"
    before = env.read_text(encoding="utf-8")
    setup_wizard.run(env, tmp_path / ".env.example", in_docker=True)
    assert env.read_text(encoding="utf-8") == before


def test_a_failed_download_is_reported_and_the_rest_still_runs(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    done = []

    def fake_fetch(file: object, _root: Path) -> None:
        if file is fetch_models.KOKORO_FILES[0]:
            raise OSError("no route to host")
        done.append(file)

    monkeypatch.setattr(fetch_models, "fetch", fake_fetch)
    monkeypatch.setattr(fetch_models, "_whisper", done.append)
    assert fetch_models.main() == 1
    assert len(done) == 2 + len(fetch_models.FILES)
    out = capsys.readouterr().out
    assert "PROBLEM  could not get voice (Kokoro kokoro-v1.0.onnx): no route to host" in out


def test_the_bundled_wake_word_works_until_you_enroll_your_own(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TORVA_WAKEWORD_DIR", str(tmp_path))
    state = config.read_wake_state()
    assert state["phrase"] == "torva" and Path(state["active_model"]).is_file()
    assert 0.3 <= state["threshold"] <= 0.99
    config.write_wake_state({"phrase": "hey nova", "active_model": "models/nova.onnx"})
    assert config.read_wake_state()["phrase"] == "hey nova"
