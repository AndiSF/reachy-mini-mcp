from __future__ import annotations
import asyncio
import os
import stat
from contextlib import suppress
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote
import httpx
from .config import Settings

STATUS_PATH = "/api/daemon/status"
START_PATH = "/api/daemon/start"
STOP_PATH = "/api/daemon/stop"
RESTART_PATH = "/api/daemon/restart"
UPLOAD_SOUND_PATH = "/api/media/sounds/upload"
PLAY_SOUND_PATH = "/api/media/play_sound"
STOP_SOUND_PATH = "/api/media/stop_sound"
EMOTIONS_DATASET = "pollen-robotics/reachy-mini-emotions-library"
LIST_EMOTIONS_PATH = f"/api/move/recorded-move-datasets/list/{EMOTIONS_DATASET}"
PLAY_EMOTION_PATH = f"/api/move/play/recorded-move-dataset/{EMOTIONS_DATASET}"
RUNNING_MOVES_PATH = "/api/move/running"
STOP_MOVE_PATH = "/api/move/stop"
HEAD_POSE_PATH = "/api/state/present_head_pose"
SET_TARGET_PATH = "/api/move/set_target"
START_TRACKING_PATH = "/api/media/tracking/enable"
STOP_TRACKING_PATH = "/api/media/tracking/disable"
TRACKED_FACE_PATH = "/api/media/tracking/face"
# These recordings start in the sleep pose. The daemon starts a move without a
# transition, so an awake robot would jump into it.
SLEEP_POSE_MOVES = frozenset(
    {"mini-deep-sleep", "toc-toc-toc", "waiting", "wake-mini-up"}
)
ALLOWED_SOUND_EXTENSIONS = frozenset(
    {".wav", ".mp3", ".ogg", ".oga", ".opus", ".flac", ".m4a", ".aac"}
)
MAX_SOUND_UPLOAD_BYTES = 25 * 1024 * 1024


# These endpoints answer 503 "Backend not running" before they change anything.
BACKEND_CHECKED_PATHS = frozenset(
    {
        PLAY_SOUND_PATH,
        STOP_SOUND_PATH,
        START_TRACKING_PATH,
        STOP_TRACKING_PATH,
        TRACKED_FACE_PATH,
    }
)


@dataclass(frozen=True)
class TrackedFace:
    """The face tracker's latest observation.

    observed_at is a daemon-side clock reading. It is None while no camera image
    has been analyzed, which includes tracking being off.
    """

    is_detected: bool
    observed_at: float | None


class DaemonUnreachableError(Exception):
    pass


class DaemonTimeoutError(DaemonUnreachableError):
    """The request was sent, but no response arrived in time."""


class DaemonResponseError(Exception):
    def __init__(self, status_code: int, *, backend_not_running: bool = False) -> None:
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code
        self.backend_not_running = backend_not_running


class DaemonPayloadError(Exception):
    pass


class SoundValidationError(Exception):
    pass


def _read_sound_file(file_path: str) -> tuple[str, bytes]:
    """Read at most the upload limit plus one byte, outside the event loop."""
    path = Path(file_path)
    if not path.is_absolute():
        raise SoundValidationError("file_path must be an absolute path on the MCP host")
    if path.suffix.lower() not in ALLOWED_SOUND_EXTENSIONS:
        raise SoundValidationError("Unsupported audio extension")
    try:
        if not path.is_file():
            raise SoundValidationError("Audio source must be a readable regular file")
        with path.open("rb") as source:
            metadata = os.fstat(source.fileno())
            if not stat.S_ISREG(metadata.st_mode):
                raise SoundValidationError("Audio source must be a regular file")
            if metadata.st_size > MAX_SOUND_UPLOAD_BYTES:
                raise SoundValidationError(
                    "Audio source exceeds the 25 MiB upload limit"
                )
            content = source.read(MAX_SOUND_UPLOAD_BYTES + 1)
    except (OSError, ValueError) as exc:
        raise SoundValidationError("Could not read the local audio file") from exc
    if len(content) > MAX_SOUND_UPLOAD_BYTES:
        raise SoundValidationError("Audio source exceeds the 25 MiB upload limit")
    return path.name, content


def _validate_audio_response(payload: dict[str, Any]) -> None:
    if payload.get("status") != "ok":
        raise DaemonPayloadError("Daemon audio response has no valid status: ok")


class DaemonGateway:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def get_status(self) -> dict[str, Any]:
        return await self._request("GET", STATUS_PATH)

    async def start(self, *, wake_up: bool) -> str:
        return await self._submit_command(START_PATH, params={"wake_up": wake_up})

    async def stop(self, *, goto_sleep: bool) -> str:
        return await self._submit_command(STOP_PATH, params={"goto_sleep": goto_sleep})

    async def restart(self) -> str:
        return await self._submit_command(RESTART_PATH)

    async def upload_sound(self, file_path: str) -> str:
        filename, content = await asyncio.to_thread(_read_sound_file, file_path)
        payload = await self._request(
            "POST",
            UPLOAD_SOUND_PATH,
            files={"file": (filename, content, "application/octet-stream")},
        )
        _validate_audio_response(payload)
        file = payload.get("path")
        if not isinstance(file, str) or not file.strip() or "\x00" in file:
            raise DaemonPayloadError("Daemon upload response has no valid path")
        return file

    async def play_sound(self, file: str) -> None:
        if not file.strip():
            raise SoundValidationError("file must be a nonempty daemon-side reference")
        payload = await self._request("POST", PLAY_SOUND_PATH, json={"file": file})
        _validate_audio_response(payload)

    async def stop_sound(self) -> None:
        payload = await self._request("POST", STOP_SOUND_PATH)
        _validate_audio_response(payload)

    async def list_emotions(self) -> list[str]:
        """Return playable names; the first call makes the daemon download them."""
        payload = await self._request_json("GET", LIST_EMOTIONS_PATH)
        if not isinstance(payload, list) or not all(
            isinstance(name, str) and name for name in payload
        ):
            raise DaemonPayloadError("Daemon response is not a list of move names")
        return sorted(set(payload) - SLEEP_POSE_MOVES)

    async def play_emotion(self, emotion: str) -> str:
        """Return the move ID, which the daemon issues even for an ignored move."""
        payload = await self._request(
            "POST", f"{PLAY_EMOTION_PATH}/{quote(emotion, safe='')}"
        )
        move_id = payload.get("uuid")
        if not isinstance(move_id, str) or not move_id.strip():
            raise DaemonPayloadError("Daemon response has no valid move uuid")
        return move_id

    async def get_running_move_ids(self) -> set[str]:
        payload = await self._request_json("GET", RUNNING_MOVES_PATH)
        if not isinstance(payload, list) or not all(
            isinstance(move, dict) and isinstance(move.get("uuid"), str)
            for move in payload
        ):
            raise DaemonPayloadError("Daemon response is not a list of running moves")
        return {move["uuid"] for move in payload}

    async def stop_move(self, move_id: str) -> None:
        """Stop the motion only; the daemon keeps playing the move's sound."""
        await self._request("POST", STOP_MOVE_PATH, json={"uuid": move_id})

    async def start_face_tracking(self) -> bool:
        """Return False if the daemon has no camera to track with."""
        return await self._switch_face_tracking(START_TRACKING_PATH)

    async def stop_face_tracking(self) -> None:
        """Turn tracking off; the head jumps to the last commanded pose."""
        if await self._switch_face_tracking(STOP_TRACKING_PATH):
            raise DaemonPayloadError("Daemon reports that face tracking is still on")

    async def get_tracked_face(self) -> TrackedFace:
        face = (await self._request("GET", TRACKED_FACE_PATH)).get("face_target")
        if not isinstance(face, dict) or not isinstance(face.get("detected"), bool):
            raise DaemonPayloadError("Daemon response has no valid face_target")
        observed_at = face.get("ts")
        if observed_at is not None and not isinstance(observed_at, (int, float)):
            raise DaemonPayloadError("Daemon response has no valid face_target")
        return TrackedFace(is_detected=face["detected"], observed_at=observed_at)

    async def hold_head_pose(self) -> None:
        """Command the pose the head is in; the daemon ignores this during a move."""
        pose = await self._request("GET", HEAD_POSE_PATH)
        await self._request("POST", SET_TARGET_PATH, json={"target_head_pose": pose})

    async def _switch_face_tracking(self, path: str) -> bool:
        is_enabled = (await self._request("POST", path)).get("enabled")
        if not isinstance(is_enabled, bool):
            raise DaemonPayloadError("Daemon tracking response has no valid enabled")
        return is_enabled

    async def _submit_command(
        self, path: str, *, params: dict[str, bool] | None = None
    ) -> str:
        payload = await self._request("POST", path, params=params)
        job_id = payload.get("job_id")
        if not isinstance(job_id, str) or not job_id.strip():
            raise DaemonPayloadError("Daemon response has no valid job_id")
        return job_id

    async def _request(
        self,
        method: Literal["GET", "POST"],
        path: str,
        *,
        params: dict[str, bool] | None = None,
        json: dict[str, Any] | None = None,
        files: dict[str, tuple[str, bytes, str]] | None = None,
    ) -> dict[str, Any]:
        payload = await self._request_json(
            method, path, params=params, json=json, files=files
        )
        if not isinstance(payload, dict):
            raise DaemonPayloadError("Daemon response is not a JSON object")
        return payload

    async def _request_json(
        self,
        method: Literal["GET", "POST"],
        path: str,
        *,
        params: dict[str, bool] | None = None,
        json: dict[str, Any] | None = None,
        files: dict[str, tuple[str, bytes, str]] | None = None,
    ) -> object:
        async with httpx.AsyncClient(
            base_url=self._settings.base_url,
            timeout=self._settings.timeout_seconds,
        ) as client:
            try:
                response = await client.request(
                    method, path, params=params, json=json, files=files
                )
            except httpx.ReadTimeout as exc:
                raise DaemonTimeoutError(
                    f"Daemon request failed ({type(exc).__name__})"
                ) from exc
            except httpx.RequestError as exc:
                raise DaemonUnreachableError(
                    f"Daemon request failed ({type(exc).__name__})"
                ) from exc

            try:
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                backend_not_running = False
                if response.status_code == HTTPStatus.SERVICE_UNAVAILABLE and (
                    path in BACKEND_CHECKED_PATHS or path.startswith(PLAY_EMOTION_PATH)
                ):
                    with suppress(ValueError):
                        backend_not_running = response.json() == {
                            "detail": "Backend not running"
                        }
                raise DaemonResponseError(
                    response.status_code, backend_not_running=backend_not_running
                ) from exc

            try:
                return response.json()
            except ValueError as exc:
                raise DaemonPayloadError("Daemon response is not valid JSON") from exc
