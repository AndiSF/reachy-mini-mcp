from __future__ import annotations
import json
import httpx
import pytest
import respx
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult
from reachy_mini_mcp.config import DEFAULT_BASE_URL, Settings
from reachy_mini_mcp.server import create_server

DATASET = "pollen-robotics/reachy-mini-emotions-library"
STATUS_URL = f"{DEFAULT_BASE_URL}/api/daemon/status"
LIST_URL = f"{DEFAULT_BASE_URL}/api/move/recorded-move-datasets/list/{DATASET}"
PLAY_URL = f"{DEFAULT_BASE_URL}/api/move/play/recorded-move-dataset/{DATASET}"
RUNNING_URL = f"{DEFAULT_BASE_URL}/api/move/running"
STOP_URL = f"{DEFAULT_BASE_URL}/api/move/stop"
STOP_SOUND_URL = f"{DEFAULT_BASE_URL}/api/media/stop_sound"
MOVE_ID = "e89e9cb7-10be-4d19-8569-1809d6e0cd31"
OTHER_MOVE_ID = "5726d735-9443-44af-9b62-01a73d8b8ae0"
SLEEP_POSE_MOVES = ["mini-deep-sleep", "toc-toc-toc", "waiting", "wake-mini-up"]
AWAKE_STATUS = {
    "state": "running",
    "backend_status": {"motor_control_mode": "enabled"},
}


async def call_emotion_tool(name, arguments, settings=None):
    result = await create_server(settings or Settings()).call_tool(name, arguments)
    assert isinstance(result, CallToolResult)
    assert result.structured_content is not None
    return result.structured_content


async def play(emotion="cheerful1"):
    return await call_emotion_tool("play_emotion", {"emotion": emotion})


async def stop(move_id=MOVE_ID):
    return await call_emotion_tool("stop_emotion", {"move_id": move_id})


class DaemonRoutes:
    """An awake robot with a downloaded library; tests override single routes."""

    def __init__(self, router):
        self.router = router
        self.status = router.get(STATUS_URL).respond(200, json=AWAKE_STATUS)
        self.list = router.get(LIST_URL).respond(
            200, json=["sad1", "cheerful1", *SLEEP_POSE_MOVES]
        )
        self.play = router.post(f"{PLAY_URL}/cheerful1").respond(
            200, json={"uuid": MOVE_ID}
        )
        self.running = router.get(RUNNING_URL).respond(200, json=[{"uuid": MOVE_ID}])
        self.stop = router.post(STOP_URL).respond(200, json={"message": "Stopped move"})
        self.stop_sound = router.post(STOP_SOUND_URL).respond(
            200, json={"status": "ok"}
        )


@pytest.fixture
def daemon():
    with respx.mock(assert_all_called=False) as router:
        yield DaemonRoutes(router)


async def test_schemas_and_annotations():
    tools = {tool.name: tool for tool in await create_server(Settings()).list_tools()}
    for name, parameter, fields in [
        ("list_emotions", None, {"emotions", "error"}),
        ("play_emotion", "emotion", {"accepted", "move_id", "error"}),
        ("stop_emotion", "move_id", {"accepted", "error"}),
    ]:
        tool = tools[name]
        assert set(tool.input_schema["properties"]) == (
            {parameter} if parameter else set()
        )
        assert tool.input_schema.get("required", []) == (
            [parameter] if parameter else []
        )
        assert set(tool.output_schema["properties"]) == fields
        assert set(tool.output_schema["required"]) == fields

    assert tools["list_emotions"].annotations.read_only_hint is True
    for name in ["play_emotion", "stop_emotion"]:
        assert tools[name].annotations.read_only_hint is False
        assert tools[name].annotations.destructive_hint is True
        assert tools[name].annotations.idempotent_hint is False


@pytest.mark.parametrize("name", ["play_emotion", "stop_emotion"])
async def test_missing_argument_sends_no_request(daemon, name):
    with pytest.raises(ToolError, match="Field required"):
        await call_emotion_tool(name, {})
    assert len(daemon.router.calls) == 0


class TestListEmotions:
    async def test_returns_sorted_names_without_sleep_pose_moves(self, daemon):
        result = await call_emotion_tool("list_emotions", {})

        assert result == {"emotions": ["cheerful1", "sad1"], "error": None}
        # Listing must work while the robot sleeps, so it checks no other endpoint.
        assert len(daemon.router.calls) == 1

    async def test_timeout_explains_the_first_download(self, daemon):
        daemon.list.mock(side_effect=httpx.ReadTimeout("secret"))

        result = await call_emotion_tool("list_emotions", {})

        assert result["emotions"] is None
        assert "downloads the emotion library" in result["error"]
        assert "secret" not in result["error"]
        assert daemon.list.call_count == 1

    async def test_unreachable_daemon_does_not_mention_a_download(self, daemon):
        daemon.list.mock(side_effect=httpx.ConnectError("refused"))

        result = await call_emotion_tool("list_emotions", {})

        assert result["emotions"] is None
        assert "ConnectError" in result["error"]
        assert "download" not in result["error"]

    @pytest.mark.parametrize("status", [404, 500])
    async def test_http_error_is_reported(self, daemon, status):
        daemon.list.respond(status, json={"detail": "sensitive data"})

        result = await call_emotion_tool("list_emotions", {})

        assert result == {"emotions": None, "error": f"Daemon returned HTTP {status}"}

    @pytest.mark.parametrize("body", ["not JSON", "{}", "null", "[1]", '[""]'])
    async def test_malformed_response_is_reported(self, daemon, body):
        daemon.list.respond(200, text=body)

        result = await call_emotion_tool("list_emotions", {})

        assert result["emotions"] is None
        assert result["error"]


class TestPlayEmotion:
    async def test_plays_once_and_returns_the_move_id(self, daemon):
        result = await play()

        assert result == {"accepted": True, "move_id": MOVE_ID, "error": None}
        assert daemon.play.call_count == 1
        assert daemon.play.calls.last.request.content == b""

    async def test_settings_apply_to_every_request(self):
        base_url = "http://reachy.test:9000"
        with respx.mock:
            for method, url, payload in [
                ("GET", STATUS_URL, AWAKE_STATUS),
                ("GET", LIST_URL, ["cheerful1"]),
                ("POST", f"{PLAY_URL}/cheerful1", {"uuid": MOVE_ID}),
                ("GET", RUNNING_URL, [{"uuid": MOVE_ID}]),
            ]:
                respx.request(method, url.replace(DEFAULT_BASE_URL, base_url)).respond(
                    200, json=payload
                )

            result = await call_emotion_tool(
                "play_emotion",
                {"emotion": "cheerful1"},
                Settings(base_url=base_url, timeout_seconds=1.25),
            )

            assert result["accepted"] is True
            for call in respx.calls:
                assert set(call.request.extensions["timeout"].values()) == {1.25}

    @pytest.mark.parametrize(
        ("status_payload", "hint"),
        [
            ({"state": "stopped", "backend_status": None}, "state: stopped"),
            ({"state": "starting", "backend_status": None}, "state: starting"),
            (
                {
                    "state": "running",
                    "backend_status": {"motor_control_mode": "disabled"},
                },
                "stop_daemon(goto_sleep=false)",
            ),
            ({"state": "running", "backend_status": None}, "mode: None"),
        ],
    )
    async def test_robot_that_cannot_move_is_left_alone(
        self, daemon, status_payload, hint
    ):
        daemon.status.respond(200, json=status_payload)

        result = await play()

        assert result["accepted"] is False
        assert result["move_id"] is None
        assert hint in result["error"]
        assert "start_daemon(wake_up=true)" in result["error"]
        assert len(daemon.router.calls) == 1

    @pytest.mark.parametrize(
        "emotion", ["", "happy", "Cheerful1", "../stop", *SLEEP_POSE_MOVES]
    )
    async def test_unlisted_name_is_not_played(self, daemon, emotion):
        result = await play(emotion)

        assert result["accepted"] is False
        assert "list_emotions" in result["error"]
        assert not [
            call for call in daemon.router.calls if call.request.method == "POST"
        ]

    async def test_name_is_escaped_in_the_url(self, daemon):
        daemon.list.respond(200, json=["odd name?"])
        route = daemon.router.post(url__regex=r".*/odd%20name%3F$").respond(
            200, json={"uuid": MOVE_ID}
        )

        assert (await play("odd name?"))["accepted"] is True
        assert route.call_count == 1

    @pytest.mark.parametrize("lookup", ["status", "list"])
    async def test_timeout_before_playing_is_a_safe_rejection(self, daemon, lookup):
        getattr(daemon, lookup).mock(side_effect=httpx.ReadTimeout("secret"))

        result = await play()

        assert result["accepted"] is False
        assert "Nothing was played" in result["error"]
        assert "downloads the emotion library" in result["error"]
        assert not daemon.play.called

    async def test_ignored_move_is_rejected_despite_its_id(self, daemon):
        daemon.running.respond(200, json=[{"uuid": OTHER_MOVE_ID}])

        result = await play()

        assert result["accepted"] is False
        assert result["move_id"] is None
        assert "another move is running" in result["error"]
        assert daemon.play.call_count == 1

    @pytest.mark.parametrize(
        ("status", "payload", "accepted"),
        [
            (404, {"detail": "sensitive data"}, False),
            (503, {"detail": "Backend not running"}, False),
            (503, {"detail": "Service unavailable"}, None),
            (500, {"detail": "sensitive data"}, None),
        ],
    )
    async def test_play_http_errors(self, daemon, status, payload, accepted):
        daemon.play.respond(status, json=payload)

        result = await play()

        assert result["accepted"] is accepted
        assert result["move_id"] is None
        assert f"HTTP {status}" in result["error"]
        assert "sensitive data" not in result["error"]
        assert ("Do not automatically retry" in result["error"]) is (accepted is None)
        assert daemon.play.call_count == 1

    @pytest.mark.parametrize("error_type", [httpx.ConnectError, httpx.ReadTimeout])
    async def test_lost_play_response_is_unknown_and_not_retried(
        self, daemon, error_type
    ):
        daemon.play.mock(side_effect=error_type("secret"))

        result = await play()

        assert result["accepted"] is None
        assert result["move_id"] is None
        assert "Do not automatically retry" in result["error"]
        assert "secret" not in result["error"]
        assert daemon.play.call_count == 1

    @pytest.mark.parametrize(
        "body", ["not JSON", "[]", "{}", '{"uuid": null}', '{"uuid": " "}']
    )
    async def test_malformed_play_response_is_unknown(self, daemon, body):
        daemon.play.respond(200, text=body)

        result = await play()

        assert result["accepted"] is None
        assert result["move_id"] is None

    @pytest.mark.parametrize("body", ["not JSON", "{}", "[1]", '[{"uuid": 1}]'])
    async def test_failed_confirmation_keeps_the_move_id(self, daemon, body):
        daemon.running.respond(200, text=body)

        result = await play()

        assert result["accepted"] is None
        assert result["move_id"] == MOVE_ID
        assert "Do not automatically retry" in result["error"]


class TestStopEmotion:
    async def test_stops_motion_before_sound(self, daemon):
        result = await stop()

        assert result == {"accepted": True, "error": None}
        assert [call.request.url.path for call in daemon.router.calls] == [
            "/api/move/running",
            "/api/move/stop",
            "/api/media/stop_sound",
        ]
        assert json.loads(daemon.stop.calls.last.request.content) == {"uuid": MOVE_ID}

    async def test_finished_emotion_leaves_other_sounds_playing(self, daemon):
        daemon.running.respond(200, json=[{"uuid": OTHER_MOVE_ID}])

        result = await stop()

        assert result["accepted"] is False
        assert "finished" in result["error"]
        assert not daemon.stop.called
        assert not daemon.stop_sound.called

    async def test_failed_lookup_stops_nothing(self, daemon):
        daemon.running.mock(side_effect=httpx.ConnectError("refused"))

        result = await stop()

        assert result["accepted"] is False
        assert "Nothing was stopped" in result["error"]
        assert not daemon.stop.called

    @pytest.mark.parametrize(("status", "accepted"), [(422, False), (500, None)])
    async def test_failed_motion_stop_leaves_the_sound(self, daemon, status, accepted):
        daemon.stop.respond(status)

        result = await stop()

        assert result["accepted"] is accepted
        assert f"HTTP {status}" in result["error"]
        assert daemon.stop.call_count == 1
        assert not daemon.stop_sound.called

    async def test_unconfirmed_sound_stop_reports_the_stopped_motion(self, daemon):
        daemon.stop_sound.respond(503, json={"detail": "Backend not running"})

        result = await stop()

        assert result["accepted"] is None
        assert "motion was stopped" in result["error"]
        assert "Use stop_sound" in result["error"]
        assert daemon.stop_sound.call_count == 1
