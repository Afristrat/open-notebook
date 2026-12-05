from typing import List

from fastapi import APIRouter
from pydantic import BaseModel

from open_notebook.podcasts.higgs import language_catalog

router = APIRouter()


class LanguageResponse(BaseModel):
    code: str
    name: str
    default_voice: str
    accent_validation: str


@router.get("/languages", response_model=List[LanguageResponse])
async def list_languages():
    """Expose only the available Higgs locales, excluding the abandoned Darija trial."""
    return [
        LanguageResponse(
            code=row["locale"],
            name=row.get("label") or row["locale"],
            default_voice=row["default_voice"],
            accent_validation=row.get("accent_validation", "pending"),
        )
        for row in await language_catalog()
    ]
