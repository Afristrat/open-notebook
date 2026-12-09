"""Shared Higgs transport and locale contract for every Diwan audio path."""

import asyncio
import contextvars
from pathlib import Path
from typing import Any

import httpx

from open_notebook.database.repository import repo_query
from open_notebook.exceptions import ConfigurationError, ExternalServiceError

LOCALES = frozenset(
    {"fr-FR", "fr-CA", "en-US", "en-GB", "en-CA", "es-ES", "es-MX", "es-AR", "ar"}
)
_ALIASES = {
    "fr": "fr-FR",
    "en": "en-US",
    "es": "es-ES",
    "ar-sa": "ar",
    "ar-001": "ar",
    "ar-xa": "ar",
}


def normalize_language(value: str | None) -> str:
    if not value:
        return "fr-FR"
    key = value.strip().replace("_", "-").lower()
    normalized = _ALIASES.get(key) or {code.lower(): code for code in LOCALES}.get(key)
    if normalized is None:
        raise ValueError(
            "Langue de l'épisode non reconnue "
            f"({value!r}). Choisissez une variante proposée par Higgs."
        )
    return normalized


# podcast-creator traduit le code de l'épisode en nom anglais dans l'état du
# graphe (« fr-FR » devient « French »), parce que les prompts en ont besoin.
# Le moteur vocal, lui, exige le code régional : le nom anglais perd la région
# (« en-GB » et « en-US » donnent tous deux « English »). La variante de
# l'épisode voyage donc hors de l'état, dans le contexte de la tâche.
_EPISODE_LOCALE: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "diwan_episode_locale", default=None
)


def use_episode_locale(locale: str | None) -> contextvars.Token:
    """Fixe la variante régionale de l'épisode pour la durée d'une génération."""
    return _EPISODE_LOCALE.set(normalize_language(locale))


def reset_episode_locale(token: contextvars.Token) -> None:
    """Rend le contexte à son état précédent (aucune fuite d'un épisode à l'autre)."""
    _EPISODE_LOCALE.reset(token)


def episode_locale(value: str | None) -> str:
    """Variante de l'épisode : le contexte d'abord, l'état du graphe en secours.

    Le secours sert aux reprises, qui transmettent déjà le code régional.
    """
    locale = _EPISODE_LOCALE.get()
    return locale if locale else normalize_language(value)


def explicit_voice(value: str | None) -> str | None:
    voice = (value or "").strip()
    return None if voice.lower() in {"", "auto", "default"} else voice


async def resolve_higgs() -> tuple[str, str, str, dict[str, Any]]:
    from open_notebook.podcasts.models import _resolve_model_config
    from open_notebook.utils.url_validation import validate_url

    rows = await repo_query(
        "SELECT id FROM model WHERE type = 'text_to_speech' AND name = 'higgs' LIMIT 1"
    )
    if not rows:
        raise ConfigurationError(
            "Le modèle Higgs doit être configuré dans les modèles vocaux."
        )
    model_id = str(rows[0]["id"])
    provider, model, config = await _resolve_model_config(model_id)
    base_url = str(config.get("base_url") or "").rstrip("/")
    if not base_url:
        raise ConfigurationError("L'adresse du moteur Higgs n'est pas configurée.")
    await validate_url(base_url, provider)
    return model_id, provider, model, {**config, "base_url": base_url}


def _headers(config: dict[str, Any]) -> dict[str, str]:
    key = config.get("api_key")
    return {"Authorization": f"Bearer {key}"} if key else {}


async def language_catalog() -> list[dict[str, Any]]:
    _, _, _, config = await resolve_higgs()
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(
                config["base_url"] + "/audio/languages", headers=_headers(config)
            )
            response.raise_for_status()
    except httpx.HTTPError as exc:
        raise ExternalServiceError(
            "Le catalogue vocal Higgs est momentanément inaccessible."
        ) from exc
    entries = response.json().get("languages", [])
    return [
        entry
        for entry in entries
        if entry.get("locale") in LOCALES and entry.get("available") is True
    ]


async def request_audio(text: str, voice: str | None, language: str | None) -> bytes:
    locale = normalize_language(language)
    _, _, model, config = await resolve_higgs()
    body: dict[str, Any] = {
        "model": model,
        "input": text,
        "language": locale,
        "tachkil": False,
    }
    selected = explicit_voice(voice)
    if selected is not None:
        body["voice"] = selected
    async with httpx.AsyncClient(timeout=600) as client:
        response = await client.post(
            config["base_url"] + "/audio/speech", json=body, headers=_headers(config)
        )
        if 400 <= response.status_code < 500 and response.status_code != 429:
            raise ValueError(
                f"Higgs refuse la requête vocale (HTTP {response.status_code})."
            )
        response.raise_for_status()
    if not response.content:
        raise ExternalServiceError("Higgs a renvoyé un fichier audio vide.")
    return response.content


async def speak(
    text: str, voice: str | None, language: str | None, output: Path
) -> None:
    content = await request_audio(text, voice, language)
    # Higgs returns WAV. Encode actual MP3 bytes rather than renaming its payload.
    process = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        "pipe:0",
        "-ar",
        "44100",
        "-ac",
        "2",
        "-c:a",
        "libmp3lame",
        "-b:a",
        "128k",
        str(output),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, error = await process.communicate(content)
    if process.returncode != 0 or not output.is_file() or output.stat().st_size < 1000:
        output.unlink(missing_ok=True)
        raise ExternalServiceError(
            "Conversion du rendu Higgs en MP3 impossible : "
            + error.decode("utf-8", "replace")[:200]
        )
