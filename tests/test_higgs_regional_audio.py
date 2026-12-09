import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from podcast_creator.core import Dialogue

from open_notebook.podcasts import higgs
from open_notebook.podcasts import resilient_audio as audio
from open_notebook.podcasts.tts_text import tts_text_variants
from open_notebook.podcasts.voice_treatments import treatment_for


@pytest.mark.parametrize(
    "raw,expected",
    [("EN_ca", "en-CA"), ("fr-CA", "fr-CA"), ("ar-SA", "ar"), (None, "fr-FR")],
)
def test_regional_codes_keep_the_region_and_legacy_standard_arabic(raw, expected):
    assert higgs.normalize_language(raw) == expected


def test_darija_is_not_enabled():
    with pytest.raises(ValueError):
        higgs.normalize_language("ar-MA")


def test_episode_locale_survives_the_english_name_and_keeps_the_region():
    token = higgs.use_episode_locale("en-GB")
    try:
        # Le graphe de podcast-creator ne transporte plus que « English ».
        assert higgs.episode_locale("English") == "en-GB"
    finally:
        higgs.reset_episode_locale(token)
    # Sans contexte, un nom anglais reste refusé : pas de repli silencieux qui
    # ramènerait en-GB vers en-US.
    with pytest.raises(ValueError):
        higgs.episode_locale("English")


@pytest.mark.asyncio
async def test_episode_locale_reaches_a_child_task():
    """Le nœud audio tourne dans une tâche du graphe : le contexte la traverse."""
    token = higgs.use_episode_locale("fr-CA")
    try:
        seen = await asyncio.create_task(_read_locale())
    finally:
        higgs.reset_episode_locale(token)
    assert seen == "fr-CA"


async def _read_locale() -> str:
    return higgs.episode_locale("French")


@pytest.mark.parametrize(
    "locale", ["en-US", "en-GB", "en-CA", "es-ES", "es-MX", "es-AR", "ar"]
)
def test_foreign_text_and_names_are_not_rewritten_as_french(locale):
    text = "API dashboard arXiv Younes Mehdi challenge."
    assert tts_text_variants(text, locale) == [text]
    treatment = treatment_for("rim", locale)
    assert treatment.language is None
    assert not treatment.respelling


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "voice,expected",
    [
        ("auto", None),
        ("", None),
        ("hanae", "hanae"),
        ("regional_en_GB", "regional_en_GB"),
    ],
)
async def test_http_payload_uses_regional_language_and_omits_automatic_voice(
    tmp_path, monkeypatch, voice, expected
):
    requests = []

    def transport(request):
        requests.append(request)
        return httpx.Response(200, content=b"waveform")

    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        higgs.httpx,
        "AsyncClient",
        lambda **kw: client_type(transport=httpx.MockTransport(transport), **kw),
    )
    monkeypatch.setattr(
        higgs,
        "resolve_higgs",
        AsyncMock(
            return_value=(
                "model:higgs",
                "openai_compatible",
                "higgs",
                {"base_url": "https://speech.example/v1", "api_key": "test-only"},
            )
        ),
    )
    output = tmp_path / "speech.mp3"

    async def communicate(_data):
        output.write_bytes(b"x" * 2000)
        return None, b""

    monkeypatch.setattr(
        higgs.asyncio,
        "create_subprocess_exec",
        AsyncMock(return_value=SimpleNamespace(returncode=0, communicate=communicate)),
    )
    await higgs.speak("Good morning.", voice, "en-GB", output)
    payload = json.loads(requests[0].content)
    assert payload["language"] == "en-GB"
    assert payload["model"] == "higgs"
    assert payload.get("voice") == expected
    if expected is None:
        assert "voice" not in payload
    assert requests[0].headers["authorization"] == "Bearer test-only"


@pytest.mark.asyncio
async def test_catalog_comes_from_higgs_and_excludes_unavailable_and_darija(
    monkeypatch,
):
    monkeypatch.setattr(
        higgs,
        "resolve_higgs",
        AsyncMock(
            return_value=(
                "model:higgs",
                "openai_compatible",
                "higgs",
                {"base_url": "https://speech.example/v1"},
            )
        ),
    )
    rows = [{"locale": code, "available": True} for code in ["fr-CA", "en-CA", "ar-MA"]]
    rows.append({"locale": "es-MX", "available": False})
    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        higgs.httpx,
        "AsyncClient",
        lambda **kw: client_type(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json={"languages": rows})
            ),
            **kw,
        ),
    )
    assert [row["locale"] for row in await higgs.language_catalog()] == [
        "fr-CA",
        "en-CA",
    ]


@pytest.mark.asyncio
async def test_language_and_voice_are_persisted_and_cannot_change_during_resume(
    tmp_path, monkeypatch
):
    seen = []

    async def generate(info):
        seen.append(info)
        path = Path(info["output_dir"]) / "clips/0000.mp3"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"x" * 2000)
        return path

    speaker = SimpleNamespace(tts_provider=None, tts_model=None, tts_config=None)
    profile = SimpleNamespace(
        tts_provider="openai_compatible",
        tts_model="higgs",
        tts_config={},
        get_voice_mapping=lambda: {"Host": "auto"},
        get_speaker_by_name=lambda _: speaker,
    )
    state = {
        "transcript": [Dialogue(speaker="Host", dialogue="API dashboard challenge.")],
        "output_dir": tmp_path,
        "speaker_profile": profile,
        "language": "en-CA",
    }
    monkeypatch.setattr(audio, "generate_single_audio_clip", generate)
    monkeypatch.setattr(audio, "_longest_silence", AsyncMock(return_value=0))
    await audio.resilient_generate_all_audio_node(state)
    assert seen[0]["language"] == "en-CA"
    assert seen[0]["dialogue"].dialogue == "API dashboard challenge."
    assert json.loads((tmp_path / "speech-settings.json").read_text())["voices"] == {
        "Host": "auto"
    }
    with pytest.raises(ValueError, match="paramètres vocaux"):
        await audio.resilient_generate_all_audio_node({**state, "language": "en-US"})


@pytest.mark.asyncio
async def test_audio_node_uses_the_episode_locale_not_the_english_name(
    tmp_path, monkeypatch
):
    """Régression du 05/12 : l'état du graphe porte « English », le moteur veut en-GB."""
    seen = []

    async def generate(info):
        seen.append(info)
        path = Path(info["output_dir"]) / "clips/0000.mp3"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"x" * 2000)
        return path

    speaker = SimpleNamespace(tts_provider=None, tts_model=None, tts_config=None)
    profile = SimpleNamespace(
        tts_provider="openai_compatible",
        tts_model="higgs",
        tts_config={},
        get_voice_mapping=lambda: {"Host": "auto"},
        get_speaker_by_name=lambda _: speaker,
    )
    state = {
        "transcript": [Dialogue(speaker="Host", dialogue="Good morning.")],
        "output_dir": tmp_path,
        "speaker_profile": profile,
        "language": "English",
    }
    monkeypatch.setattr(audio, "generate_single_audio_clip", generate)
    monkeypatch.setattr(audio, "_longest_silence", AsyncMock(return_value=0))
    token = higgs.use_episode_locale("en-GB")
    try:
        await audio.resilient_generate_all_audio_node(state)
    finally:
        higgs.reset_episode_locale(token)
    assert seen[0]["language"] == "en-GB"
    settings = json.loads((tmp_path / "speech-settings.json").read_text())
    assert settings["language"] == "en-GB"
