from pathlib import Path
from typing import List, Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse, Response
from loguru import logger
from pydantic import BaseModel

from api import feed_service
from api.podcast_service import (
    PodcastGenerationRequest,
    PodcastGenerationResponse,
    PodcastService,
)
from open_notebook.ai.models import Model
from open_notebook.exceptions import OpenNotebookError
from open_notebook.podcasts.audio_paths import resolve_contained_audio_path
from open_notebook.podcasts.models import PodcastEpisode
from open_notebook.podcasts.progress import compute_episode_progress
from open_notebook.veille import renvoi

router = APIRouter()

# Model reference fields stored in the denormalized profile snapshots on an
# episode, mapped to the resolved display fields the frontend renders
# ("provider / name" rows in EpisodeCard). Mirrors the speaker_config ->
# speaker_config_name precedent in api/routers/episode_profiles.py.
_EPISODE_PROFILE_MODEL_FIELDS = {
    "outline_llm": ("outline_model_provider", "outline_model_name"),
    "transcript_llm": ("transcript_model_provider", "transcript_model_name"),
}
_SPEAKER_PROFILE_MODEL_FIELDS = {
    "voice_model": ("voice_model_provider", "voice_model_name"),
}


def _collect_snapshot_model_ids(episodes: List[PodcastEpisode]) -> List[str]:
    """Collect the distinct model record IDs referenced by episode snapshots."""
    ids = set()
    for episode in episodes:
        for field in _EPISODE_PROFILE_MODEL_FIELDS:
            ref = (episode.episode_profile or {}).get(field)
            if ref:
                ids.add(str(ref))
        for field in _SPEAKER_PROFILE_MODEL_FIELDS:
            ref = (episode.speaker_profile or {}).get(field)
            if ref:
                ids.add(str(ref))
    return sorted(ids)


def _with_resolved_model_fields(
    snapshot: dict,
    field_map: dict,
    models_by_id: dict,
) -> dict:
    """Return a copy of a profile snapshot with resolved model display fields.

    Only sets the display fields when the reference resolves; unresolvable
    references (deleted model) and legacy snapshots without references are
    left untouched so the frontend can fall back to the historical
    provider/model strings, then to a placeholder.
    """
    enriched = dict(snapshot or {})
    for ref_field, (provider_field, name_field) in field_map.items():
        ref = enriched.get(ref_field)
        info = models_by_id.get(str(ref)) if ref else None
        if info:
            enriched[provider_field] = info["provider"]
            enriched[name_field] = info["name"]
    return enriched


async def _resolve_snapshot_models(
    episodes: List[PodcastEpisode],
) -> dict:
    """Batch-resolve every model reference in the episodes' snapshots.

    One query for the whole list (see Model.get_display_info_for_ids) - a
    failure degrades to no resolved fields rather than failing the request.
    """
    try:
        return await Model.get_display_info_for_ids(
            _collect_snapshot_model_ids(episodes)
        )
    except Exception as e:
        logger.warning(f"Error batch-resolving snapshot model references: {str(e)}")
        return {}


def _delete_episode_audio(episode: PodcastEpisode, episode_id: str) -> None:
    """Best-effort unlink of an episode's audio file, refusing invalid paths.

    Shared by the delete and retry endpoints. Legacy/escaping audio_file
    values (resolve_contained_audio_path -> None) are logged and skipped.
    """
    if not episode.audio_file:
        return
    audio_path = resolve_contained_audio_path(episode.audio_file)
    if audio_path is None:
        logger.warning(
            f"Refusing to delete audio file outside podcasts directory "
            f"for episode {episode_id}: {episode.audio_file}"
        )
    elif audio_path.exists():
        try:
            audio_path.unlink()
            logger.info(f"Deleted audio file: {audio_path}")
        except Exception as e:
            logger.warning(f"Failed to delete audio file {audio_path}: {e}")


class PodcastEpisodeResponse(BaseModel):
    id: str
    name: str
    episode_profile: dict
    speaker_profile: dict
    briefing: str
    audio_file: Optional[str] = None
    audio_url: Optional[str] = None
    transcript: Optional[dict] = None
    outline: Optional[dict] = None
    created: Optional[str] = None
    job_status: Optional[str] = None
    error_message: Optional[str] = None
    published: bool = False
    published_at: Optional[str] = None
    description: Optional[str] = None
    image_url: Optional[str] = None


class PodcastProgressResponse(BaseModel):
    status: Optional[str] = None
    phase: str
    done: int
    total: int
    percent: int


@router.post("/podcasts/generate", response_model=PodcastGenerationResponse)
async def generate_podcast(request: PodcastGenerationRequest):
    """
    Generate a podcast episode using Episode Profiles.
    Returns immediately with job ID for status tracking.
    """
    try:
        job_id = await PodcastService.submit_generation_job(
            episode_profile_name=request.episode_profile,
            speaker_profile_name=request.speaker_profile,
            episode_name=request.episode_name,
            notebook_id=request.notebook_id,
            content=request.content,
            briefing_suffix=request.briefing_suffix,
        )

        return PodcastGenerationResponse(
            job_id=job_id,
            status="submitted",
            message=f"Podcast generation started for episode '{request.episode_name}'",
            episode_profile=request.episode_profile,
            episode_name=request.episode_name,
        )

    except HTTPException:
        raise
    except OpenNotebookError:
        raise
    except Exception as e:
        logger.error(f"Error generating podcast: {str(e)}")
        raise OpenNotebookError("Failed to generate podcast") from e


@router.get("/podcasts/jobs/{job_id}")
async def get_podcast_job_status(job_id: str):
    """Get the status of a podcast generation job"""
    try:
        status_data = await PodcastService.get_job_status(job_id)
        return status_data

    except HTTPException:
        raise
    except OpenNotebookError:
        raise
    except Exception as e:
        logger.error(f"Error fetching podcast job status: {str(e)}")
        raise OpenNotebookError("Failed to fetch job status") from e


async def _to_responses(
    episodes: List[PodcastEpisode],
) -> List[PodcastEpisodeResponse]:
    """Build the API view of episodes (job status, resolved models, audio URL) with batched lookups."""
    # Batch-fetch job status for every episode with a command in one
    # query instead of one round trip per episode (see
    # PodcastEpisode.get_job_details_for_commands docstring).
    try:
        details_by_command = await PodcastEpisode.get_job_details_for_commands(
            [episode.command for episode in episodes if episode.command]
        )
    except Exception as e:
        logger.warning(f"Error batch-fetching podcast job statuses: {str(e)}")
        details_by_command = {}

    # Batch-resolve the snapshots' model references (outline_llm,
    # transcript_llm, voice_model) to display fields in one query
    # instead of one lookup per episode.
    models_by_id = await _resolve_snapshot_models(episodes)

    response_episodes = []
    for episode in episodes:
        # Skip incomplete episodes without command or audio
        if not episode.command and not episode.audio_file:
            continue

        # Get job status and error message if available
        job_status = None
        error_message = None
        if episode.command:
            detail = details_by_command.get(str(episode.command))
            if detail is not None:
                job_status = detail["status"]
                error_message = detail["error_message"]
            else:
                job_status = "unknown"
        else:
            # No command but has audio file = completed import
            job_status = "completed"

        audio_url = None
        audio_path = resolve_contained_audio_path(episode.audio_file)
        if audio_path is not None and audio_path.exists():
            audio_url = f"/api/podcasts/episodes/{episode.id}/audio"

        response_episodes.append(
            PodcastEpisodeResponse(
                id=str(episode.id),
                name=episode.name,
                episode_profile=_with_resolved_model_fields(
                    episode.episode_profile,
                    _EPISODE_PROFILE_MODEL_FIELDS,
                    models_by_id,
                ),
                speaker_profile=_with_resolved_model_fields(
                    episode.speaker_profile,
                    _SPEAKER_PROFILE_MODEL_FIELDS,
                    models_by_id,
                ),
                briefing=episode.briefing,
                audio_file=episode.audio_file,
                audio_url=audio_url,
                transcript=episode.transcript,
                outline=episode.outline,
                created=str(episode.created) if episode.created else None,
                job_status=job_status,
                error_message=error_message,
                published=bool(getattr(episode, "published", False)),
                published_at=(
                    str(episode.published_at) if episode.published_at else None
                ),
                description=episode.description,
                image_url=episode.image_url,
            )
        )

    return response_episodes


@router.get("/podcasts/episodes", response_model=List[PodcastEpisodeResponse])
async def list_podcast_episodes():
    """List all podcast episodes"""
    try:
        return await _to_responses(await PodcastService.list_episodes())

    except HTTPException:
        raise
    except OpenNotebookError:
        raise
    except Exception as e:
        logger.error(f"Error listing podcast episodes: {str(e)}")
        raise OpenNotebookError("Failed to list podcast episodes") from e


EPISODES_PAGE_SIZE = 5


class PodcastEpisodeCounts(BaseModel):
    total: int
    running: int
    completed: int
    failed: int
    pending: int


class PodcastEpisodePage(BaseModel):
    items: List[PodcastEpisodeResponse]
    counts: PodcastEpisodeCounts


def _status_group(job_status: str) -> str:
    """Same grouping as the frontend's groupEpisodesByStatus."""
    if job_status in ("running", "processing"):
        return "running"
    if job_status == "completed":
        return "completed"
    if job_status in ("failed", "error"):
        return "failed"
    return "pending"


@router.get("/podcasts/episodes/page", response_model=PodcastEpisodePage)
async def list_podcast_episodes_page(
    limit: int = Query(EPISODES_PAGE_SIZE, ge=1, le=50),
    offset: int = Query(0, ge=0),
):
    """One page of episodes, newest first, with counts over all of them.

    Only ids, commands and audio paths of every episode are read; the heavy
    fields (transcript, outline, briefing) are loaded for the page alone. The
    full list loaded every transcript at once and got the API killed for lack
    of memory (14/10/2026).
    """
    try:
        stubs = [
            stub
            for stub in await PodcastService.list_episode_stubs()
            if stub.get("command") or stub.get("audio_file")
        ]
        details = await PodcastEpisode.get_job_details_for_commands(
            [stub["command"] for stub in stubs if stub.get("command")]
        )
        counts = {"running": 0, "completed": 0, "failed": 0, "pending": 0}
        for stub in stubs:
            if stub.get("command"):
                detail = details.get(str(stub["command"]))
                status = detail["status"] if detail else "unknown"
            else:
                status = "completed"
            counts[_status_group(str(status))] += 1

        page_ids = [stub["id"] for stub in stubs[offset : offset + limit]]
        by_id = {
            str(episode.id): episode
            for episode in await PodcastService.get_episodes(page_ids)
        }
        page = [by_id[str(i)] for i in page_ids if str(i) in by_id]
        return PodcastEpisodePage(
            items=await _to_responses(page),
            counts=PodcastEpisodeCounts(total=len(stubs), **counts),
        )

    except HTTPException:
        raise
    except OpenNotebookError:
        raise
    except Exception as e:
        logger.error(f"Error listing podcast episodes page: {str(e)}")
        raise HTTPException(status_code=500, detail="Failed to list podcast episodes")


@router.get("/podcasts/episodes/{episode_id}", response_model=PodcastEpisodeResponse)
async def get_podcast_episode(episode_id: str):
    """Get a specific podcast episode"""
    try:
        episode = await PodcastService.get_episode(episode_id)

        # Get job status and error message if available
        job_status = None
        error_message = None
        if episode.command:
            try:
                detail = await episode.get_job_detail()
                job_status = detail["status"]
                error_message = detail["error_message"]
            except Exception:
                job_status = "unknown"
        else:
            # No command but has audio file = completed import
            job_status = "completed" if episode.audio_file else "unknown"

        audio_url = None
        audio_path = resolve_contained_audio_path(episode.audio_file)
        if audio_path is not None and audio_path.exists():
            audio_url = f"/api/podcasts/episodes/{episode.id}/audio"

        models_by_id = await _resolve_snapshot_models([episode])

        return PodcastEpisodeResponse(
            id=str(episode.id),
            name=episode.name,
            episode_profile=_with_resolved_model_fields(
                episode.episode_profile,
                _EPISODE_PROFILE_MODEL_FIELDS,
                models_by_id,
            ),
            speaker_profile=_with_resolved_model_fields(
                episode.speaker_profile,
                _SPEAKER_PROFILE_MODEL_FIELDS,
                models_by_id,
            ),
            briefing=episode.briefing,
            audio_file=episode.audio_file,
            audio_url=audio_url,
            transcript=episode.transcript,
            outline=episode.outline,
            created=str(episode.created) if episode.created else None,
            job_status=job_status,
            error_message=error_message,
            published=bool(getattr(episode, "published", False)),
            published_at=(str(episode.published_at) if episode.published_at else None),
            description=episode.description,
            image_url=episode.image_url,
        )

    except HTTPException:
        raise
    except OpenNotebookError:
        raise
    except Exception as e:
        logger.error(f"Error fetching podcast episode: {str(e)}")
        raise HTTPException(status_code=404, detail="Episode not found")


@router.get(
    "/podcasts/episodes/{episode_id}/progress",
    response_model=PodcastProgressResponse,
)
async def get_podcast_episode_progress(episode_id: str):
    """Return live generation progress computed from on-disk artifacts."""
    try:
        episode = await PodcastService.get_episode(episode_id)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching podcast episode for progress: {str(e)}")
        raise HTTPException(status_code=404, detail="Episode not found")

    job_status: Optional[str] = None
    if episode.command:
        try:
            detail = await episode.get_job_detail()
            job_status = detail["status"]
        except Exception:
            job_status = "unknown"
    elif episode.audio_file:
        job_status = "completed"

    data = compute_episode_progress(
        getattr(episode, "output_dir", None),
        episode.audio_file,
        job_status,
    )
    return PodcastProgressResponse(**data)


@router.get("/podcasts/episodes/{episode_id}/audio")
async def stream_podcast_episode_audio(episode_id: str):
    """Stream the audio file associated with a podcast episode"""
    try:
        episode = await PodcastService.get_episode(episode_id)
    except HTTPException:
        raise
    except OpenNotebookError:
        raise
    except Exception as e:
        logger.error(f"Error fetching podcast episode for audio: {str(e)}")
        raise HTTPException(status_code=404, detail="Episode not found")

    if not episode.audio_file:
        raise HTTPException(status_code=404, detail="Episode has no audio file")

    audio_path = resolve_contained_audio_path(episode.audio_file)
    if audio_path is None:
        logger.warning(
            f"Blocked audio access outside podcasts directory for episode "
            f"{episode_id}: {episode.audio_file}"
        )
        raise HTTPException(status_code=403, detail="Access to file denied")

    if not audio_path.exists():
        raise HTTPException(status_code=404, detail="Audio file not found on disk")

    return FileResponse(
        audio_path,
        media_type="audio/mpeg",
        filename=audio_path.name,
    )


@router.post("/podcasts/episodes/{episode_id}/retry")
async def retry_podcast_episode(episode_id: str):
    """Retry a failed podcast episode, or re-check the clips of a completed one.

    When the transcript already exists on disk, the episode is kept and the new
    job resumes at the audio stage (missing or defective clips are redone, the
    others are reused). A completed episode can only be resumed this way: it is
    never deleted and regenerated. Otherwise a failed episode is deleted and a
    new job is submitted.
    """
    try:
        episode = await PodcastService.get_episode(episode_id)

        can_resume = bool(
            episode.output_dir
            and (Path(episode.output_dir) / "transcript.json").exists()
        )

        # Validate episode is in a failed state (or completed and resumable)
        detail = await episode.get_job_detail()
        status = detail["status"]
        if status not in ("failed", "error") and not (
            status == "completed" and can_resume
        ):
            raise HTTPException(
                status_code=400,
                detail=f"Episode is not in a failed state (current: {status})",
            )

        # Extract params for re-submission
        ep_profile_name = episode.episode_profile.get("name")
        sp_profile_name = episode.speaker_profile.get("name")
        episode_name = episode.name
        content = episode.content

        if not ep_profile_name or not sp_profile_name:
            raise HTTPException(
                status_code=400,
                detail="Cannot retry: episode or speaker profile name missing from stored data",
            )

        if can_resume:
            job_id = await PodcastService.submit_generation_job(
                episode_profile_name=ep_profile_name,
                speaker_profile_name=sp_profile_name,
                episode_name=episode_name,
                content=content,
                resume_episode_id=episode_id,
            )
            return {
                "job_id": job_id,
                "message": "Resume submitted successfully",
                "resumed": True,
            }

        # Submit first: if the profiles are still incomplete the request is
        # rejected and the failed episode stays visible instead of vanishing.
        job_id = await PodcastService.submit_generation_job(
            episode_profile_name=ep_profile_name,
            speaker_profile_name=sp_profile_name,
            episode_name=episode_name,
            content=content,
        )

        # The new job is already queued, so a failed cleanup must not turn
        # this into an error: the old failed episode just stays in the list.
        try:
            _delete_episode_audio(episode, episode_id)
            await episode.delete()
        except Exception as e:
            logger.warning(f"Retry queued but failed episode {episode_id} kept: {e}")

        return {"job_id": job_id, "message": "Retry submitted successfully"}

    except HTTPException:
        raise
    except OpenNotebookError:
        raise
    except Exception as e:
        logger.error(f"Error retrying podcast episode: {str(e)}")
        raise OpenNotebookError("Failed to retry episode") from e


@router.post("/podcasts/episodes/{episode_id}/renvoyer-saqr")
async def resend_podcast_episode_to_saqr(episode_id: str):
    """Announce a "Veille Saqr" episode as ready to Saqr, with the revision of Saqr's own request.

    For an episode produced outside the API circuit (studio, manual retry), which never notifies Saqr.
    """
    try:
        return await renvoi.resend(episode_id)
    except renvoi.RenvoiRefused as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))


@router.delete("/podcasts/episodes/{episode_id}")
async def delete_podcast_episode(episode_id: str):
    """Delete a podcast episode and its associated audio file"""
    try:
        # Get the episode first to check if it exists and get the audio file path
        episode = await PodcastService.get_episode(episode_id)

        # Delete the physical audio file if it exists
        _delete_episode_audio(episode, episode_id)

        # Delete the episode from the database
        await episode.delete()

        logger.info(f"Deleted podcast episode: {episode_id}")
        return {"message": "Episode deleted successfully", "episode_id": episode_id}

    except HTTPException:
        raise
    except OpenNotebookError:
        raise
    except Exception as e:
        logger.error(f"Error deleting podcast episode: {str(e)}")
        raise OpenNotebookError("Failed to delete episode") from e


# --- Distribution: publication + RSS feeds ----------------------------------


class PublishRequest(BaseModel):
    description: Optional[str] = None
    image_url: Optional[str] = None


@router.post("/podcasts/episodes/{episode_id}/publish")
async def publish_podcast_episode(
    episode_id: str, request: Optional[PublishRequest] = None
):
    """Publish an episode so it appears in its series' RSS feed."""
    episode = await PodcastService.get_episode(episode_id)
    if not episode.audio_file:
        raise HTTPException(
            status_code=409, detail="Cannot publish an episode without audio"
        )
    try:
        req = request or PublishRequest()
        updated = await feed_service.set_published(
            episode_id, True, req.description, req.image_url
        )
        return {
            "episode_id": episode_id,
            "published": True,
            "published_at": str(updated.get("published_at")),
        }
    except Exception as e:
        logger.error(f"Error publishing episode {episode_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to publish episode")


@router.post("/podcasts/episodes/{episode_id}/unpublish")
async def unpublish_podcast_episode(episode_id: str):
    """Remove an episode from its series' RSS feed."""
    try:
        await feed_service.set_published(episode_id, False)
        return {"episode_id": episode_id, "published": False}
    except Exception as e:
        logger.error(f"Error unpublishing episode {episode_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to unpublish episode")


@router.get("/podcasts/feeds")
async def list_podcast_feeds():
    """List shows (series) and their feed URLs / readiness for submission."""
    try:
        return await feed_service.list_series()
    except Exception as e:
        logger.error(f"Error listing podcast feeds: {e}")
        raise HTTPException(status_code=500, detail="Failed to list feeds")


@router.get("/podcasts/feed/{slug}.xml")
async def get_podcast_feed(slug: str):
    """Serve the RSS 2.0 (+iTunes) feed for a series."""
    try:
        xml = await feed_service.build_feed(slug)
    except Exception as e:
        logger.error(f"Error building feed {slug}: {e}")
        raise HTTPException(status_code=500, detail="Failed to build feed")
    if xml is None:
        raise HTTPException(status_code=404, detail="Feed not found")
    return Response(content=xml, media_type="application/rss+xml; charset=utf-8")
