"""The Higgs catalogue always supplies a usable display name."""

from unittest.mock import AsyncMock, patch

import pytest

from api.routers import languages as languages_module


@pytest.mark.asyncio
async def test_languages_falls_back_to_the_code_when_catalogue_has_no_name():
    with patch(
        "api.routers.languages.language_catalog",
        new=AsyncMock(
            return_value=[
                {"locale": "en-GB", "label": None, "default_voice": "regional_en_GB"},
                {
                    "locale": "fr-CA",
                    "label": "Français · Québec",
                    "default_voice": "regional_fr_CA",
                },
            ]
        ),
    ):
        result = await languages_module.list_languages()
    assert [(row.code, row.name) for row in result] == [
        ("en-GB", "en-GB"),
        ("fr-CA", "Français · Québec"),
    ]
