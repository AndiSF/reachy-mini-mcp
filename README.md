# reachy-mini-mcp

An [MCP](https://modelcontextprotocol.io) server that exposes the
[Reachy Mini](https://huggingface.co/docs/reachy_mini) daemon to MCP clients.

The server talks to the daemon over its
[REST API](https://huggingface.co/docs/reachy_mini/API/rest-api) only — the
Python SDK is deliberately not a dependency.

## Status

Early work in progress. Thirteen tools are implemented:

| Tool                | Purpose                                                    |
| ------------------- | ---------------------------------------------------------- |
| `get_daemon_status` | Report whether the daemon is reachable and the robot ready |
| `start_daemon` | Start the robot backend, optionally with the wake-up motion |
| `stop_daemon` | Stop the robot backend, optionally with the sleep motion |
| `restart_daemon` | Reinitialize the robot backend with its previous start settings |
| `upload_sound` | Upload an audio file from the MCP host to temporary daemon storage |
| `play_sound` | Request sound-file playback through the robot speaker |
| `stop_sound` | Request stopping sound-file playback |
| `list_emotions` | List the names of the available recorded emotions |
| `play_emotion` | Express an emotion through a recorded motion, usually with sound |
| `stop_emotion` | Stop a running emotion, both motion and sound |
| `start_face_tracking` | Make the head follow a face seen by the camera |
| `stop_face_tracking` | Stop following faces and hold the current head pose |
| `get_face_tracking_status` | Report whether tracking runs and a face is visible |

## Requirements

- Python 3.12
- A running Reachy Mini daemon (tested against v1.9.0 and v1.16.0;
  the emotion and face tracking tools against v1.16.0 only), reachable over HTTP
- [uv](https://docs.astral.sh/uv/) for dependency management

## Installation

```bash
git clone <repository-url> reachy-mini-mcp
cd reachy-mini-mcp
uv sync
```

## Usage

The server speaks MCP over stdio and is normally started by an MCP client
rather than by hand:

```bash
uv run reachy-mini-mcp
```

### Client configuration

The schema differs per client. Both examples below launch the same process.

OpenClaw, in `~/.openclaw/openclaw.json`:

```json
{
  "mcp": {
    "servers": {
      "reachy-mini": {
        "command": "uv",
        "args": ["run", "reachy-mini-mcp"],
        "cwd": "/absolute/path/to/reachy-mini-mcp",
        "timeout": 10
      }
    }
  }
}
```

Clients using the `mcpServers` schema, such as Claude Desktop, where the
working directory is passed to `uv` instead:

```json
{
  "mcpServers": {
    "reachy-mini": {
      "command": "uv",
      "args": ["--directory", "/absolute/path/to/reachy-mini-mcp", "run", "reachy-mini-mcp"]
    }
  }
}
```

Keep any client-side timeout above `REACHY_MINI_TIMEOUT` (see below). The
server is then the one that gives up first and returns a structured error:
`is_reachable: false` for status, or an unknown outcome for commands whose
response was lost.

## Configuration

Both variables are optional.

| Variable                  | Default                 | Meaning                          |
| ------------------------- | ----------------------- | -------------------------------- |
| `REACHY_MINI_DAEMON_URL`  | `http://localhost:8000` | Base URL of the daemon REST API  |
| `REACHY_MINI_TIMEOUT`     | `5.0`                   | HTTP request timeout in seconds  |

The daemon URL must be an absolute HTTP or HTTPS origin with a host and an
optional port. Credentials, non-root paths, query strings, and fragments are
not accepted.

Set them in the `env` block of the server entry, next to `command` and `args`:

```json
{
  "reachy-mini": {
    "command": "uv",
    "args": ["--directory", "/absolute/path/to/reachy-mini-mcp", "run", "reachy-mini-mcp"],
    "env": {
      "REACHY_MINI_DAEMON_URL": "http://reachy.local:8000"
    }
  }
}
```

Exporting the variables in a shell is not enough. The client starts the server
as a child process, often with a sanitized environment that drops them.

An invalid value is reported on stderr and the server exits with code 2 rather
than starting with a setting it cannot honor. Clients write the server's
stderr to their own log file, which is where that message appears; the client
UI itself usually reports no more than a failed start.

Defaults, variable names and their parsing all live in
`src/reachy_mini_mcp/config.py`.

## Tools

### `get_daemon_status`

Takes no arguments. Returns:

| Field          | Type             | Meaning                                                                                  |
| -------------- | ---------------- | ---------------------------------------------------------------------------------------- |
| `is_reachable` | `bool`           | The daemon process answered on its HTTP port                                             |
| `is_ready`     | `bool`           | The robot backend is running and can accept commands                                     |
| `state`        | `str \| null`    | `not_initialized`, `starting`, `running`, `stopping`, `stopped` or `error`               |
| `robot_name`   | `str \| null`    | Configured robot name                                                                    |
| `version`      | `str \| null`    | Daemon version                                                                           |
| `error`        | `str \| null`    | Error reported by the daemon, or by this lookup when it failed                           |

`is_reachable` and `is_ready` are separate on purpose: the daemon process can be
up and answering while the robot backend is stopped, in which case the robot
will not move until the backend is started.

An unreachable daemon is reported as `is_reachable: false` with an `error`
message instead of raising, so the client can relay the situation to the user.

### `start_daemon`, `stop_daemon`, `restart_daemon`

These tools submit background jobs to the daemon REST API:

| Tool | Endpoint | Required arguments |
| ---- | -------- | ------------------ |
| `start_daemon` | `POST /api/daemon/start` | `wake_up: bool` |
| `stop_daemon` | `POST /api/daemon/stop` | `goto_sleep: bool` |
| `restart_daemon` | `POST /api/daemon/restart` | None |

The start and stop flags are sent as query parameters, as required by the API.
They have no defaults: the caller must explicitly choose whether to request
the wake-up or sleep motion. For example, `start_daemon(wake_up=false)` starts
the backend without requesting the wake-up motion.

Start and stop control the robot backend; the daemon's HTTP API stays available.
In daemon v1.9.0, restart stops and starts the backend using its previous
settings, including the simulation mode, serial port, scene and media setting.
It does not restart the HTTP server or the computer, and does not request the
sleep or wake-up motions. This does not guarantee that no physical movement
occurs during reinitialization. An already stopped backend stays stopped when
restart is requested; use `start_daemon` to start it.

All three tools return the same fields:

| Field | Type | Meaning |
| ----- | ---- | ------- |
| `accepted` | `bool \| null` | `true`: job accepted; `false`: request rejected; `null`: acceptance could not be determined |
| `job_id` | `str \| null` | Background job ID returned by the daemon, when confirmed |
| `error` | `str \| null` | Request error or explanation of the uncertain outcome |

An accepted job has **not necessarily completed or succeeded**. Use
`get_daemon_status` to inspect the backend state afterward: start normally leads
to `running`, stop to `stopped`, and restart returns an active backend to
`running`. The backend can also report `error`. A single status snapshot,
especially `running` immediately after a restart request, does not prove that
the submitted job has completed. These tools do not wait for job completion.

HTTP 409 means the daemon is busy and rejected the command. Transport failures,
timeouts, server errors or invalid success responses leave acceptance unknown:
the daemon may already have started the operation. Commands are never
automatically retried. Check the state before deciding whether to retry.

### Audio output: `upload_sound`, `play_sound`, `stop_sound`

Speech synthesis stays outside this MCP server. An agent uses its own TTS
component to generate an audio file on the **machine running the MCP server**,
uploads it, and requests playback through Reachy Mini's speaker:

```text
External TTS -> MCP-host audio file -> upload_sound -> play_sound -> robot speaker
```

| Tool | Endpoint | Required arguments |
| ---- | -------- | ------------------ |
| `upload_sound` | `POST /api/media/sounds/upload` | `file_path: str`, an absolute local path on the MCP host |
| `play_sound` | `POST /api/media/play_sound` | `file: str`, a nonempty daemon-side reference |
| `stop_sound` | `POST /api/media/stop_sound` | None |

`upload_sound` reads an existing regular file without modifying or deleting it.
A URL, base64 payload, browser attachment identifier, or a path on a remote
client's computer is not an upload source. Supported extensions are `.wav`,
`.mp3`, `.ogg`, `.oga`, `.opus`, `.flac`, `.m4a`, and `.aac`, case-insensitively.
Files larger than 25 MiB are rejected locally before any HTTP request. File
reads run outside the async event loop and are bounded to the upload limit.
The file bytes are sent as multipart field `file`, using only the basename;
the daemon validates the actual audio content.

The upload result is:

| Field | Type | Meaning |
| ----- | ---- | ------- |
| `uploaded` | `bool \| null` | `true`: upload confirmed; `false`: local validation failed or the daemon rejected it; `null`: upload outcome unknown |
| `file` | `str \| null` | Daemon-side path, returned only on confirmed success, for use with `play_sound` |
| `error` | `str \| null` | Failure or uncertain-outcome explanation |

The daemon stores uploads temporarily (v1.9.0 uses `/tmp/reachy_mini_sounds`).
**An upload with the same basename can overwrite an earlier upload.** Use unique
filenames for generated speech. This increment does not list, delete, or clean
up uploaded files; operators must manage temporary storage separately.

Example MCP tool arguments and structured results (paths are illustrative):

```text
upload_sound({"file_path": "/srv/tts/speech-a71f.wav"})
-> {"uploaded": true, "file": "/tmp/reachy_mini_sounds/speech-a71f.wav", "error": null}

play_sound({"file": "/tmp/reachy_mini_sounds/speech-a71f.wav"})
-> {"accepted": true, "error": null}

stop_sound({})
-> {"accepted": true, "error": null}
```

Prefer the `file` returned by `upload_sound` for playback. The daemon also
accepts its own local paths, built-in sound names, and uploaded filenames.
These refer to the **daemon's filesystem**, which can differ from the MCP host's
filesystem. `play_sound` sends JSON `{"file": "..."}`; it does not upload a file.
`stop_sound` sends a POST with no request body.

Playback and stopping return:

| Field | Type | Meaning |
| ----- | ---- | ------- |
| `accepted` | `bool \| null` | `true`: API accepted the request; `false`: validation failed or request rejected; `null`: acceptance unknown |
| `error` | `str \| null` | Failure or uncertain-outcome explanation |

`accepted: true` confirms API acceptance only. It does **not** prove audible
playback, successful interruption, or completion. Audio tools do not return
background job IDs or expose a playback-completion endpoint. `get_daemon_status`
can check backend readiness, but cannot confirm playback completion.

Both `play_sound` and `stop_sound` require a ready robot backend. The documented
HTTP 503 `Backend not running` response is a rejection; these tools never start
the backend automatically. `stop_sound` stops sound-file playback; it does not
stop the backend or clear every streaming-audio queue. Audio tools do not change
volume or enable motion, tracking, or wobbling.

HTTP 4xx rejections are failures and include the status code. Timeouts,
connection errors, ambiguous server failures, and malformed success responses
leave the outcome unknown (`null`): the effect may already have occurred.
There are no automatic retries; retrying playback could speak twice. All three
tools are annotated as side-effecting and unsuitable for safe automatic replay.

### Manual audio acceptance checklist

Run these steps separately with an operator present; automated tests do not
perform hardware actions:

1. With the robot ready, place a short externally generated WAV on the MCP host.
2. Call `upload_sound` and capture its confirmed daemon-side `file` reference.
3. Call `play_sound` with that reference and have the operator confirm sound
   comes from the robot speaker, not the computer speaker.
4. Upload and play a longer clip; verify `stop_sound` interrupts it.
5. With the backend stopped, verify `play_sound` returns a clear
   `Backend not running` error and leaves the backend stopped.

### Emotions: `list_emotions`, `play_emotion`, `stop_emotion`

These tools play recorded moves from the
[`pollen-robotics/reachy-mini-emotions-library`](https://huggingface.co/datasets/pollen-robotics/reachy-mini-emotions-library)
dataset. A move takes about 2 to 20 seconds, and most have their own sound.

| Tool | Endpoint | Required arguments |
| ---- | -------- | ------------------ |
| `list_emotions` | `GET /api/move/recorded-move-datasets/list/{dataset}` | None |
| `play_emotion` | `POST /api/move/play/recorded-move-dataset/{dataset}/{move}` | `emotion: str`, a name from `list_emotions` |
| `stop_emotion` | `POST /api/move/stop`, then `POST /api/media/stop_sound` | `move_id: str`, returned by `play_emotion` |

`list_emotions` returns `emotions` (`list[str] | null`, sorted) and `error`
(`str | null`). It also works while the robot sleeps. The REST API provides names
only, no descriptions. Four recordings are left out and cannot be played:
`mini-deep-sleep`, `toc-toc-toc`, `waiting` and `wake-mini-up` start in the sleep
pose, so an awake robot would jump into it.

`play_emotion` returns:

| Field | Type | Meaning |
| ----- | ---- | ------- |
| `accepted` | `bool \| null` | `true`: the emotion is running; `false`: it was not started; `null`: could not be determined |
| `move_id` | `str \| null` | ID for `stop_emotion`; can also be set when `accepted` is `null` |
| `error` | `str \| null` | Reason for the rejection or the uncertain outcome |

`stop_emotion` returns `accepted` and `error` with the same meaning as `stop_sound`.

```text
play_emotion({"emotion": "cheerful1"})
-> {"accepted": true, "move_id": "e89e9cb7-10be-4d19-8569-1809d6e0cd31", "error": null}

stop_emotion({"move_id": "e89e9cb7-10be-4d19-8569-1809d6e0cd31"})
-> {"accepted": true, "error": null}
```

Behavior to know about:

- **The robot must be awake.** With the backend running but the motors off, the
  daemon would accept an emotion and play only its sound. `play_emotion` checks
  the motors and rejects the call instead. It never wakes the robot.
- **One move at a time.** The daemon ignores a move while another one is running,
  yet still returns an ID for it. `play_emotion` therefore looks the ID up in
  `GET /api/move/running` and reports an ignored move as `accepted: false`.
  Emotions are not queued.
- **One sound at a time.** An emotion's sound cuts off speech from `play_sound`,
  and the other way round. To combine them, start the emotion first.
- **Stopping.** Stopping a move leaves its sound playing, so `stop_emotion` also
  stops the sound. That ends any other sound file playing at that moment. The
  robot holds the pose it has reached. If the emotion has already finished,
  `accepted` is `false` and the sound is left alone.
- **Abrupt starts.** The daemon starts a move without a transition, so an emotion
  can begin with a jerk, most noticeably after `stop_emotion`.

On first use the daemon downloads the library from Hugging Face. This took about
11 seconds in a test, longer than the default `REACHY_MINI_TIMEOUT`, and the daemon
answers no other request meanwhile, including `get_daemon_status`. The first
call then reports a timeout; the download continues and a later call succeeds.
Trying again is safe, because `play_emotion` lists the library before it plays
anything. To avoid the wait, start the daemon with `--preload-datasets`.

`play_emotion` sends up to four requests and `stop_emotion` up to three, one after
the other, each with its own timeout. The first timeout ends the call. As with the
other commands, nothing is retried automatically.

### Face tracking: `start_face_tracking`, `stop_face_tracking`, `get_face_tracking_status`

The daemon detects faces in the camera image and turns the head toward one of
them, preferably the nearest. Detection runs locally in the daemon. It finds faces
but does not identify people.

| Tool | Endpoint | Required arguments |
| ---- | -------- | ------------------ |
| `start_face_tracking` | `POST /api/media/tracking/enable`, then `GET /api/media/tracking/face` | None |
| `stop_face_tracking` | `POST /api/move/set_target`, then `POST /api/media/tracking/disable` | None |
| `get_face_tracking_status` | `GET /api/media/tracking/face` | None |

`start_face_tracking` and `stop_face_tracking` return:

| Field | Type | Meaning |
| ----- | ---- | ------- |
| `accepted` | `bool \| null` | `true`: tracking is on or off as requested; `false`: the request was rejected or tracking could not run; `null`: could not be determined |
| `error` | `str \| null` | Reason for the rejection or the uncertain outcome |

`get_face_tracking_status` returns:

| Field | Type | Meaning |
| ----- | ---- | ------- |
| `is_tracking` | `bool \| null` | Camera images are being analyzed; `null` if the lookup failed |
| `is_face_visible` | `bool \| null` | The latest image shows a face; always `false` while tracking is off |
| `error` | `str \| null` | Reason for a failed lookup |

Behavior to know about:

- **The robot must be awake.** `start_face_tracking` checks the motors like
  `play_emotion` and never wakes the robot. Putting it to sleep turns tracking off.
- **Camera check.** The daemon reports tracking as enabled even if no camera image
  reaches it. `start_face_tracking` therefore waits up to about 3 seconds for an
  analyzed image. If none arrives, it turns tracking off again and returns
  `accepted: false`. `accepted: true` does not mean that a face is visible.
- **Lost faces.** About 2 seconds after losing a face, the head returns to the
  center. Only the head turns, not the body.
- **Emotions.** Tracking takes precedence over the head motion of an emotion, so
  only the antennas and the body play it. Stop tracking first to show it fully.
- **Smooth stop.** On its own, the daemon would jerk the head back to the last
  commanded pose. `stop_face_tracking` first commands the current pose, so the head
  stays where it is. This is not possible during an emotion.

On first use the daemon downloads the detection model from Hugging Face. The first
call can then fail the camera check; wait about 15 seconds and try again.

#### No camera images on macOS

With GStreamer 1.28.10 on macOS, the daemon drops every image on its way to the
face tracker and leaks several gigabytes of memory meanwhile
([pollen-robotics/reachy_mini#1686](https://github.com/pollen-robotics/reachy_mini/issues/1686)).
Pinning all `gstreamer-*` packages in the daemon's environment to 1.28.9 fixed
this with daemon v1.16.0.

## Development

```bash
uv sync --locked
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked pytest
```

The unit tests mock the daemon's HTTP API, so no robot or running daemon is needed.
Audio tests use temporary files and mocked HTTP; they do not validate physical
speaker output or use an external TTS service.

### Integration test with MuJoCo

The integration test is skipped by default. It uses the actual MCP stdio protocol
to check `get_daemon_status` against a running MuJoCo simulator, and verifies that
the daemon uses simulation rather than the mockup backend. It does not start or
stop the simulator, and an unavailable or unready simulator fails the opted-in test.

First, in the separate `reachy-mini-sim` checkout, install its dependencies with
`uv sync` and start the daemon:

```bash
uv run reachy-mini-daemon --sim --headless --no-media
```

On macOS, use MuJoCo's launcher instead:

```bash
uv run mjpython -m reachy_mini.daemon.app.main --sim --headless --no-media
```

Wait until the simulator is running. Then, in `reachy-mini-mcp`, run only the
integration test or include it with the unit tests:

```bash
uv run pytest --run-integration -m integration
uv run pytest --run-integration
```

The default daemon URL is `http://localhost:8000`. To use another host or port,
set `REACHY_MINI_DAEMON_URL` in your shell before running pytest. The test passes
this setting and `REACHY_MINI_TIMEOUT` to the MCP subprocess explicitly.
It launches the server with pytest's Python interpreter, so the test works on
Linux, Windows, and macOS without platform-specific executable paths.

## Layout

```
src/reachy_mini_mcp/
├── config.py          # environment variable parsing and validation
├── daemon_gateway.py  # gateway to the daemon REST API; knows nothing about MCP
├── server.py          # MCP server factory, tool definitions and result mapping
└── __main__.py        # stdio entrypoint
```

## License

MIT
