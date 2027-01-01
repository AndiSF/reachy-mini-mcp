from __future__ import annotations
import json
import httpx
import pytest
import respx
from mcp.types import CallToolResult
from reachy_mini_mcp import server
from reachy_mini_mcp.config import DEFAULT_BASE_URL, Settings
from reachy_mini_mcp.server import create_server

STATUS_URL = f"{DEFAULT_BASE_URL}/api/daemon/status"
ENABLE_URL = f"{DEFAULT_BASE_URL}/api/media/tracking/enable"
DISABLE_URL = f"{DEFAULT_BASE_URL}/api/media/tracking/disable"
FACE_URL = f"{DEFAULT_BASE_URL}/api/media/tracking/face"
POSE_URL = f"{DEFAULT_BASE_URL}/api/state/present_head_pose"
SET_TARGET_URL = f"{DEFAULT_BASE_URL}/api/move/set_target"
AWAKE_STATUS = {
    "state": "running",
    "backend_status": {"motor_control_mode": "enabled"},
}
HEAD_POSE = {"x": 0.0, "y": 0.0, "z": 0.0, "roll": 0.1, "pitch": -0.1, "yaw": 0.5}
BACKEND_NOT_RUNNING = {"detail": "Backend not running"}


async def call_tracking_tool(name):
    result = await create_server(Settings()).call_tool(name, {})
    assert isinstance(result, CallToolResult)
    assert result.structured_content is not None
    return result.structured_content


def face_response(observed_at, *, detected=False):
    return httpx.Response(
        200,
        json={
            "status": "ok",
            "face_target": {"detected": detected, "x": None, "ts": observed_at},
        },
    )


class DaemonRoutes:
    """An awake robot with a working camera; tests override single routes."""

    def __init__(self, router):
        self.router = router
        self.status = router.get(STATUS_URL).respond(200, json=AWAKE_STATUS)
        self.enable = router.post(ENABLE_URL).respond(
            200, json={"status": "ok", "enabled": True}
        )
        self.disable = router.post(DISABLE_URL).respond(
            200, json={"status": "ok", "enabled": False}
        )
        self.face = router.get(FACE_URL).mock(
            side_effect=[face_response(None), face_response(None), face_response(1.5)]
        )
        self.pose = router.get(POSE_URL).respond(200, json=HEAD_POSE)
        self.set_target = router.post(SET_TARGET_URL).respond(
            200, json={"status": "ok"}
        )

    @property
    def called_paths(self):
        return [call.request.url.path for call in self.router.calls]


@pytest.fixture
def daemon(monkeypatch):
    monkeypatch.setattr(server, "CAMERA_CHECK_INTERVAL_SECONDS", 0)
    with respx.mock(assert_all_called=False) as router:
        yield DaemonRoutes(router)


async def test_schemas_and_annotations():
    tools = {tool.name: tool for tool in await create_server(Settings()).list_tools()}
    for name, fields in [
        ("start_face_tracking", {"accepted", "error"}),
        ("stop_face_tracking", {"accepted", "error"}),
        (
            "get_face_tracking_status",
            {"is_tracking", "is_face_visible", "error"},
        ),
    ]:
        tool = tools[name]
        assert tool.input_schema["properties"] == {}
        assert set(tool.output_schema["properties"]) == fields
        assert set(tool.output_schema["required"]) == fields

    assert tools["get_face_tracking_status"].annotations.read_only_hint is True
    for name in ["start_face_tracking", "stop_face_tracking"]:
        assert tools[name].annotations.read_only_hint is False
        assert tools[name].annotations.idempotent_hint is True


class TestStartFaceTracking:
    async def test_confirms_that_camera_images_arrive(self, daemon):
        result = await call_tracking_tool("start_face_tracking")

        assert result == {"accepted": True, "error": None}
        assert daemon.enable.call_count == 1
        assert not daemon.disable.called

    async def test_outdated_observation_does_not_count_as_an_image(self, daemon):
        daemon.face.mock(side_effect=None, return_value=face_response(1.5))

        result = await call_tracking_tool("start_face_tracking")

        assert result["accepted"] is False

    async def test_blind_tracker_is_turned_off_again(self, daemon):
        daemon.face.mock(side_effect=None, return_value=face_response(None))

        result = await call_tracking_tool("start_face_tracking")

        assert result["accepted"] is False
        assert "no camera images" in result["error"]
        assert "off again" in result["error"]
        assert daemon.disable.call_count == 1

    async def test_blind_tracker_that_stays_on_is_reported(self, daemon):
        daemon.face.mock(side_effect=None, return_value=face_response(None))
        daemon.disable.mock(side_effect=httpx.ReadTimeout("secret"))

        result = await call_tracking_tool("start_face_tracking")

        assert result["accepted"] is None
        assert "Use stop_face_tracking" in result["error"]
        assert "secret" not in result["error"]

    @pytest.mark.parametrize(
        ("status_payload", "hint"),
        [
            ({"state": "stopped", "backend_status": None}, "state: stopped"),
            (
                {
                    "state": "running",
                    "backend_status": {"motor_control_mode": "disabled"},
                },
                "stop_daemon(goto_sleep=false)",
            ),
        ],
    )
    async def test_robot_that_cannot_move_is_left_alone(
        self, daemon, status_payload, hint
    ):
        daemon.status.respond(200, json=status_payload)

        result = await call_tracking_tool("start_face_tracking")

        assert result["accepted"] is False
        assert hint in result["error"]
        assert len(daemon.router.calls) == 1

    async def test_unreachable_daemon_is_a_safe_rejection(self, daemon):
        daemon.status.mock(side_effect=httpx.ConnectError("refused"))

        result = await call_tracking_tool("start_face_tracking")

        assert result["accepted"] is False
        assert "was not started" in result["error"]
        assert not daemon.enable.called

    async def test_missing_camera_is_rejected(self, daemon):
        daemon.enable.respond(200, json={"status": "unavailable", "enabled": False})

        result = await call_tracking_tool("start_face_tracking")

        assert result["accepted"] is False
        assert "no camera" in result["error"]
        assert not daemon.face.called

    @pytest.mark.parametrize(
        ("status", "payload", "accepted"),
        [
            (404, {"detail": "sensitive data"}, False),
            (503, BACKEND_NOT_RUNNING, False),
            (500, {"detail": "sensitive data"}, None),
            (200, {"status": "ok"}, None),
        ],
    )
    async def test_failed_start_request(self, daemon, status, payload, accepted):
        daemon.enable.respond(status, json=payload)

        result = await call_tracking_tool("start_face_tracking")

        assert result["accepted"] is accepted
        assert result["error"]
        assert "sensitive data" not in result["error"]
        assert daemon.enable.call_count == 1

    async def test_failed_camera_check_is_unknown(self, daemon):
        daemon.face.mock(side_effect=httpx.ReadTimeout("secret"))

        result = await call_tracking_tool("start_face_tracking")

        assert result["accepted"] is None
        assert "get_face_tracking_status" in result["error"]
        assert "secret" not in result["error"]


class TestStopFaceTracking:
    async def test_holds_the_head_pose_before_stopping(self, daemon):
        result = await call_tracking_tool("stop_face_tracking")

        assert result == {"accepted": True, "error": None}
        assert daemon.called_paths == [
            "/api/state/present_head_pose",
            "/api/move/set_target",
            "/api/media/tracking/disable",
        ]
        assert json.loads(daemon.set_target.calls.last.request.content) == {
            "target_head_pose": HEAD_POSE
        }

    @pytest.mark.parametrize("route", ["pose", "set_target"])
    async def test_stops_even_if_the_pose_cannot_be_held(self, daemon, route):
        getattr(daemon, route).mock(side_effect=httpx.ReadTimeout("secret"))

        result = await call_tracking_tool("stop_face_tracking")

        assert result == {"accepted": True, "error": None}
        assert daemon.disable.call_count == 1

    @pytest.mark.parametrize(
        ("status", "payload", "accepted"),
        [
            (503, BACKEND_NOT_RUNNING, False),
            (500, {"detail": "sensitive data"}, None),
            (200, {"status": "ok", "enabled": True}, None),
        ],
    )
    async def test_failed_stop_request(self, daemon, status, payload, accepted):
        daemon.disable.respond(status, json=payload)

        result = await call_tracking_tool("stop_face_tracking")

        assert result["accepted"] is accepted
        assert result["error"]
        assert "sensitive data" not in result["error"]


class TestGetFaceTrackingStatus:
    @pytest.mark.parametrize(
        ("observed_at", "detected", "is_tracking"),
        [(None, False, False), (1.5, False, True), (1.5, True, True)],
    )
    async def test_reports_tracking_and_face(
        self, daemon, observed_at, detected, is_tracking
    ):
        daemon.face.mock(side_effect=[face_response(observed_at, detected=detected)])

        result = await call_tracking_tool("get_face_tracking_status")

        assert result == {
            "is_tracking": is_tracking,
            "is_face_visible": detected,
            "error": None,
        }
        assert len(daemon.router.calls) == 1

    async def test_stopped_backend_is_reported(self, daemon):
        daemon.face.mock(side_effect=[httpx.Response(503, json=BACKEND_NOT_RUNNING)])

        result = await call_tracking_tool("get_face_tracking_status")

        assert result == {
            "is_tracking": None,
            "is_face_visible": None,
            "error": "Daemon returned HTTP 503: Backend not running",
        }

    @pytest.mark.parametrize(
        "body",
        [
            "not JSON",
            "{}",
            '{"face_target": null}',
            '{"face_target": {"detected": null}}',
            '{"face_target": {"detected": true, "ts": "now"}}',
        ],
    )
    async def test_malformed_response_is_reported(self, daemon, body):
        daemon.face.mock(side_effect=[httpx.Response(200, text=body)])

        result = await call_tracking_tool("get_face_tracking_status")

        assert result["is_tracking"] is None
        assert result["error"]
