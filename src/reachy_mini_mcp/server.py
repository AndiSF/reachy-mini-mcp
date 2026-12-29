from __future__ import annotations
from collections.abc import Awaitable
from http import HTTPStatus
from typing import Any, TypedDict
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from . import __version__
from .config import SERVER_NAME, Settings
from .daemon_gateway import (
    DaemonGateway,
    DaemonPayloadError,
    DaemonResponseError,
    DaemonTimeoutError,
    DaemonUnreachableError,
    SoundValidationError,
)

READY_STATE = "running"
MOTORS_ENABLED = "enabled"
DAEMON_ERRORS = (DaemonResponseError, DaemonUnreachableError, DaemonPayloadError)


class DaemonStatusResult(TypedDict):
    is_reachable: bool
    is_ready: bool
    state: str | None
    robot_name: str | None
    version: str | None
    error: str | None


class DaemonCommandResult(TypedDict):
    """Job acceptance, not completion; None means acceptance is unknown."""

    accepted: bool | None
    job_id: str | None
    error: str | None


class SoundUploadResult(TypedDict):
    uploaded: bool | None
    file: str | None
    error: str | None


class SoundActionResult(TypedDict):
    accepted: bool | None
    error: str | None


class EmotionListResult(TypedDict):
    emotions: list[str] | None
    error: str | None


class EmotionPlayResult(TypedDict):
    """Playback start, not completion; None means the start is unconfirmed."""

    accepted: bool | None
    move_id: str | None
    error: str | None


class EmotionStopResult(TypedDict):
    accepted: bool | None
    error: str | None


def _describe_daemon_error(exc: Exception) -> str:
    if isinstance(exc, DaemonResponseError):
        error = f"Daemon returned HTTP {exc.status_code}"
        return f"{error}: Backend not running" if exc.backend_not_running else error
    return str(exc)


def _is_rejection(exc: Exception) -> bool:
    return isinstance(exc, DaemonResponseError) and (
        exc.backend_not_running
        or HTTPStatus.BAD_REQUEST <= exc.status_code < HTTPStatus.INTERNAL_SERVER_ERROR
    )


def _describe_lookup_error(exc: Exception) -> str:
    """Describe a failed read, which is always safe to repeat."""
    error = _describe_daemon_error(exc)
    if isinstance(exc, DaemonTimeoutError):
        error += (
            ". On first use the daemon downloads the emotion library and does not "
            "respond meanwhile. Wait about 15 seconds, then try again."
        )
    return error


def _find_motion_obstacle(daemon_status_payload: dict[str, Any]) -> str | None:
    """Explain why the robot cannot move, or return None if it can."""
    state = daemon_status_payload.get("state")
    if state != READY_STATE:
        return (
            f"Robot backend is not running (state: {state}). If it is stopped, "
            "start_daemon(wake_up=true) starts it and wakes the robot."
        )
    backend_status = daemon_status_payload.get("backend_status")
    motor_mode = (
        backend_status.get("motor_control_mode")
        if isinstance(backend_status, dict)
        else None
    )
    if motor_mode != MOTORS_ENABLED:
        return (
            f"Robot motors are not enabled (mode: {motor_mode}); the robot is "
            "probably asleep. To wake it, call stop_daemon(goto_sleep=false), wait "
            "for stopped, then call start_daemon(wake_up=true)."
        )
    return None


async def _find_playback_obstacle(gateway: DaemonGateway, emotion: str) -> str | None:
    """Check without side effects whether the emotion can be played.

    Listing also completes the library download, so a slow first use times out
    here, where nothing has moved yet, and not during the play request.
    """
    try:
        obstacle = _find_motion_obstacle(await gateway.get_status())
        if obstacle is not None:
            return obstacle
        emotions = await gateway.list_emotions()
    except DAEMON_ERRORS as exc:
        return f"Nothing was played: {_describe_lookup_error(exc)}"
    if emotion not in emotions:
        return f"Unknown emotion {emotion!r}. Use list_emotions for valid names."
    return None


async def _play_emotion(gateway: DaemonGateway, emotion: str) -> EmotionPlayResult:
    def result(
        accepted: bool | None, error: str | None, move_id: str | None = None
    ) -> EmotionPlayResult:
        return {"accepted": accepted, "move_id": move_id, "error": error}

    obstacle = await _find_playback_obstacle(gateway, emotion)
    if obstacle is not None:
        return result(False, obstacle)

    try:
        move_id = await gateway.play_emotion(emotion)
    except DAEMON_ERRORS as exc:
        error = _describe_daemon_error(exc)
        if _is_rejection(exc):
            return result(False, error)
        return result(
            None,
            f"Could not confirm playback: {error}. "
            "The emotion may be playing. Do not automatically retry.",
        )

    # The daemon also issues an ID for a move it ignores because another is running.
    try:
        running_move_ids = await gateway.get_running_move_ids()
    except DAEMON_ERRORS as exc:
        return result(
            None,
            f"Could not confirm playback: {_describe_daemon_error(exc)}. "
            "The emotion may be playing. Do not automatically retry.",
            move_id,
        )
    if move_id not in running_move_ids:
        return result(
            False,
            "The daemon did not start the emotion, probably because another move "
            "is running. Wait for it to finish, then try again.",
        )
    return result(True, None, move_id)


async def _stop_emotion(gateway: DaemonGateway, move_id: str) -> EmotionStopResult:
    # The daemon answers HTTP 500 for a move that is not running, so look first.
    try:
        running_move_ids = await gateway.get_running_move_ids()
    except DAEMON_ERRORS as exc:
        error = _describe_daemon_error(exc)
        return {"accepted": False, "error": f"Nothing was stopped: {error}"}
    if move_id not in running_move_ids:
        return {
            "accepted": False,
            "error": "No running move has this move_id; it may have finished already.",
        }

    try:
        await gateway.stop_move(move_id)
    except DAEMON_ERRORS as exc:
        error = _describe_daemon_error(exc)
        if _is_rejection(exc):
            return {"accepted": False, "error": error}
        return {
            "accepted": None,
            "error": f"Could not confirm the stop: {error}. "
            "The emotion may still be moving or audible.",
        }

    try:
        await gateway.stop_sound()
    except DAEMON_ERRORS as exc:
        return {
            "accepted": None,
            "error": "The motion was stopped, but stopping its sound could not be "
            f"confirmed: {_describe_daemon_error(exc)}. Use stop_sound if it is "
            "still audible.",
        }
    return {"accepted": True, "error": None}


async def _run_audio_operation(
    operation: Awaitable[str | None],
) -> tuple[bool | None, str | None, str | None]:
    """Return confirmation, optional uploaded reference, and a safe error."""
    try:
        file = await operation
    except SoundValidationError as exc:
        return False, None, str(exc)
    except DaemonResponseError as exc:
        error = f"Daemon returned HTTP {exc.status_code}"
        if exc.backend_not_running:
            return False, None, f"{error}: Backend not running"
        if HTTPStatus.BAD_REQUEST <= exc.status_code < HTTPStatus.INTERNAL_SERVER_ERROR:
            return False, None, error
    except (DaemonUnreachableError, DaemonPayloadError) as exc:
        error = str(exc)
    else:
        return True, file, None
    return (
        None,
        None,
        f"Could not confirm audio operation: {error}. "
        "The operation may already have occurred. Do not automatically retry.",
    )


async def _run_daemon_command(command: Awaitable[str]) -> DaemonCommandResult:
    try:
        job_id = await command
    except DaemonResponseError as exc:
        if exc.status_code == HTTPStatus.CONFLICT:
            error = "Daemon is busy (HTTP 409); command was not accepted."
        else:
            error = f"Daemon returned HTTP {exc.status_code}"
        if HTTPStatus.BAD_REQUEST <= exc.status_code < HTTPStatus.INTERNAL_SERVER_ERROR:
            return {"accepted": False, "job_id": None, "error": error}
    except (DaemonUnreachableError, DaemonPayloadError) as exc:
        error = str(exc)
    else:
        return {"accepted": True, "job_id": job_id, "error": None}

    return {
        "accepted": None,
        "job_id": None,
        "error": f"Could not confirm command acceptance: {error}. "
        "Check get_daemon_status before retrying.",
    }


def _build_status_result(
    daemon_status_payload: dict[str, Any],
) -> DaemonStatusResult:
    state = daemon_status_payload.get("state")
    return {
        "is_reachable": True,
        "is_ready": state == READY_STATE,
        "state": state,
        "robot_name": daemon_status_payload.get("robot_name"),
        "version": daemon_status_payload.get("version"),
        "error": daemon_status_payload.get("error"),
    }


def _build_error_result(*, is_reachable: bool, error: str) -> DaemonStatusResult:
    return {
        "is_reachable": is_reachable,
        "is_ready": False,
        "state": None,
        "robot_name": None,
        "version": None,
        "error": error,
    }


def create_server(settings: Settings) -> MCPServer:
    mcp_server = MCPServer(SERVER_NAME, version=__version__)
    gateway = DaemonGateway(settings)

    @mcp_server.tool()
    async def get_daemon_status() -> DaemonStatusResult:
        """Check Reachy Mini daemon reachability and robot backend readiness."""
        try:
            daemon_status_payload = await gateway.get_status()
        except DaemonUnreachableError as exc:
            return _build_error_result(
                is_reachable=False,
                error=f"Daemon is not reachable: {exc}",
            )
        except DaemonResponseError as exc:
            return _build_error_result(
                is_reachable=True,
                error=f"Daemon returned HTTP {exc.status_code}",
            )
        except DaemonPayloadError as exc:
            return _build_error_result(is_reachable=True, error=str(exc))

        return _build_status_result(daemon_status_payload)

    command_annotations = ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=False
    )

    @mcp_server.tool(annotations=command_annotations)
    async def start_daemon(wake_up: bool) -> DaemonCommandResult:
        """Start the robot backend; wake_up explicitly opts into the wake-up motion.

        Returns job acceptance, not completion. Use get_daemon_status to check
        for running or error. Do not automatically retry an uncertain result.
        """
        return await _run_daemon_command(gateway.start(wake_up=wake_up))

    @mcp_server.tool(annotations=command_annotations)
    async def stop_daemon(goto_sleep: bool) -> DaemonCommandResult:
        """Stop the robot backend; goto_sleep opts into the sleep motion.

        The HTTP API stays available. Returns job acceptance, not completion.
        Use get_daemon_status to check for stopped or error. Do not automatically
        retry an uncertain result.
        """
        return await _run_daemon_command(gateway.stop(goto_sleep=goto_sleep))

    @mcp_server.tool(annotations=command_annotations)
    async def restart_daemon() -> DaemonCommandResult:
        """Reinitialize the robot backend using its previous start settings.

        Does not restart the HTTP server or computer, or request sleep/wake-up
        motions. This does not guarantee no physical movement. In daemon v1.9.0,
        a stopped backend stays stopped; use start_daemon to start it.
        Returns job acceptance, not completion. Use get_daemon_status to check
        the state. Do not automatically retry an uncertain result.
        """
        return await _run_daemon_command(gateway.restart())

    @mcp_server.tool(annotations=command_annotations)
    async def upload_sound(file_path: str) -> SoundUploadResult:
        """Upload an absolute MCP-host audio path, at most 25 MiB, to the daemon.

        Returns file only on confirmed success; pass it to play_sound. The source
        is preserved. Daemon storage is temporary; matching basenames overwrite
        earlier uploads, so use unique filenames. TTS is external. An unknown
        outcome must not be automatically retried.
        """
        uploaded, file, error = await _run_audio_operation(
            gateway.upload_sound(file_path)
        )
        return {"uploaded": uploaded, "file": file, "error": error}

    @mcp_server.tool(annotations=command_annotations)
    async def play_sound(file: str) -> SoundActionResult:
        """Request speaker playback using a daemon-side file reference.

        Prefer file from upload_sound; daemon-local paths, built-in names and
        uploaded filenames also work. Requires a ready backend. Acceptance does
        not confirm audible playback or completion. No automatic retries.
        """
        accepted, _, error = await _run_audio_operation(gateway.play_sound(file))
        return {"accepted": accepted, "error": error}

    @mcp_server.tool(annotations=command_annotations)
    async def stop_sound() -> SoundActionResult:
        """Request stopping sound-file playback on a ready backend.

        Does not stop the backend or clear streaming-audio queues. Acceptance
        does not confirm completion. No automatic retries.
        """
        accepted, _, error = await _run_audio_operation(gateway.stop_sound())
        return {"accepted": accepted, "error": error}

    @mcp_server.tool(annotations=ToolAnnotations(read_only_hint=True))
    async def list_emotions() -> EmotionListResult:
        """List the emotion names that play_emotion accepts.

        Names are English words with a variant number, such as cheerful1 or sad1.
        Also works while the robot sleeps. The first call can time out while the
        daemon downloads the library; wait about 15 seconds, then try again.
        """
        try:
            emotions = await gateway.list_emotions()
        except DAEMON_ERRORS as exc:
            return {"emotions": None, "error": _describe_lookup_error(exc)}
        return {"emotions": emotions, "error": None}

    @mcp_server.tool(annotations=command_annotations)
    async def play_emotion(emotion: str) -> EmotionPlayResult:
        """Express an emotion through a recorded robot motion, usually with sound.

        Use a name from list_emotions. Requires an awake robot and never wakes it.
        Only one move runs at a time; a second one is rejected, not queued.
        Emotions take about 2 to 20 seconds; accepted means started, not finished.
        The robot plays one sound at a time: an emotion's sound cuts off speech
        from play_sound, and the other way round. Keep move_id for stop_emotion.
        Do not automatically retry an unknown outcome.
        """
        return await _play_emotion(gateway, emotion)

    @mcp_server.tool(annotations=command_annotations)
    async def stop_emotion(move_id: str) -> EmotionStopResult:
        """Stop a running emotion, both motion and sound, by its move_id.

        The robot holds the pose it has reached. This also stops any other sound
        file playing at that moment. An emotion that already finished is reported
        as not accepted and leaves the sound alone.
        """
        return await _stop_emotion(gateway, move_id)

    return mcp_server
