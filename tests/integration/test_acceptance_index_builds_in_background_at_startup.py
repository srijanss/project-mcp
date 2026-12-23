"""The server indexes in the background from the moment it starts.

Each test talks JSON-RPC to a real server process. A plugin installed only for
these tests stops the build at a known point for as long as `hold` exists.
"""

import json
import os
import queue
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
TIMEOUT = 20

GATED_PLUGIN = textwrap.dedent(
    '''
    import os
    import time
    from pathlib import Path

    from project_mcp.plugins.analysis import FileAnalysis
    from project_mcp.plugins.descriptor import PluginDescriptor

    GATE = Path(os.environ["GATE_DIR"])


    class GatedAnalyzer:
        def is_test_file(self, path):
            return False

        def analyze(self, path, source):
            with (GATE / "builds").open("a") as log:
                log.write("build\\n")
            while (GATE / "hold").exists():
                time.sleep(0.01)
            return FileAnalysis()

        def resolve_import(self, importer, spec):
            return []

        def link_cross_file(self, context):
            if (GATE / "fail").exists():
                raise RuntimeError("gated build failure")


    DESCRIPTOR = PluginDescriptor(
        name="gated",
        version="0.1.0",
        api_version=1,
        extensions={".gated": "gated"},
        analyzer="gated_plugin:GatedAnalyzer",
    )
    '''
)


class Server:
    """A running project-mcp server and the replies it has sent."""

    def __init__(self, project: Path, env: dict, stderr_path: Path):
        self._stderr_path = stderr_path
        with stderr_path.open("w") as stderr:
            self.process = subprocess.Popen(
                [sys.executable, "-m", "project_mcp.main_stdio", str(project)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr,
                text=True,
                env=env,
            )
        self._lines: queue.Queue[str] = queue.Queue()
        self._replies: dict[int, dict] = {}
        self._next_id = 0
        threading.Thread(target=self._read_stdout, daemon=True).start()

    def _read_stdout(self) -> None:
        for line in self.process.stdout:
            self._lines.put(line)

    def _write(self, message: dict) -> None:
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        self.process.stdin.flush()

    def send(self, method: str, params: dict) -> int:
        self._next_id += 1
        self._write({"id": self._next_id, "method": method, "params": params})
        return self._next_id

    def reply(self, request_id: int, timeout: float = TIMEOUT) -> dict | None:
        """The reply to a request, or None when none arrives in time.

        Every stdout line must be a protocol message, so anything else fails.
        """
        deadline = time.monotonic() + timeout
        while request_id not in self._replies:
            try:
                line = self._lines.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                return None
            message = json.loads(line)
            if "id" in message:
                self._replies[message["id"]] = message
        return self._replies[request_id]

    def initialize(self) -> None:
        request = self.send(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"},
            },
        )
        assert self.reply(request) is not None, self.stderr()
        self._write({"method": "notifications/initialized"})

    def send_call(self, tool: str, arguments: dict | None = None) -> int:
        return self.send("tools/call", {"name": tool, "arguments": arguments or {}})

    def call(self, tool: str, arguments: dict | None = None) -> dict:
        reply = self.reply(self.send_call(tool, arguments))
        assert reply is not None, self.stderr()
        return reply["result"]

    def stderr(self) -> str:
        return self._stderr_path.read_text()


def payload(result: dict) -> dict:
    assert not result.get("isError"), result
    return json.loads(result["content"][0]["text"])


def wait_until(condition, timeout: float = TIMEOUT) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return False


class Workspace:
    """A project with one Python symbol and one file the gated plugin analyzes."""

    def __init__(self, tmp_path: Path):
        self.project = tmp_path / "project"
        self.project.mkdir()
        (self.project / "app.py").write_text("class Widget:\n    pass\n")
        # Sorts after app.py, so the build stops with that file already analyzed.
        (self.project / "zz.gated").write_text("gated\n")
        self.gate = tmp_path / "gate"
        self.gate.mkdir()
        site = tmp_path / "site"
        dist_info = site / "gated_plugin-0.1.0.dist-info"
        dist_info.mkdir(parents=True)
        (dist_info / "METADATA").write_text(
            "Metadata-Version: 2.1\nName: gated-plugin\nVersion: 0.1.0\n"
        )
        (dist_info / "entry_points.txt").write_text(
            "[project_mcp.plugins]\ngated = gated_plugin:DESCRIPTOR\n"
        )
        (site / "gated_plugin.py").write_text(GATED_PLUGIN)
        self.env = {
            **os.environ,
            "PYTHONPATH": os.pathsep.join([str(site), str(REPO_ROOT)]),
            "GATE_DIR": str(self.gate),
        }
        self._stderr_dir = tmp_path
        self._servers: list[Server] = []

    def start_server(self) -> Server:
        stderr_path = self._stderr_dir / f"stderr-{len(self._servers)}.txt"
        server = Server(self.project, self.env, stderr_path)
        self._servers.append(server)
        server.initialize()
        return server

    def hold_builds(self) -> None:
        (self.gate / "hold").touch()

    def release_builds(self) -> None:
        (self.gate / "hold").unlink()

    def builds(self) -> int:
        """How many builds have reached the gated file."""
        log = self.gate / "builds"
        return len(log.read_text().splitlines()) if log.exists() else 0

    def stop(self) -> None:
        for server in self._servers:
            server.process.kill()
            server.process.wait()


@pytest.fixture
def workspace(tmp_path):
    workspace = Workspace(tmp_path)
    yield workspace
    workspace.stop()


def test_acceptance_calls_during_the_startup_build_wait_for_its_finished_index(workspace):
    workspace.hold_builds()
    server = workspace.start_server()
    assert wait_until(lambda: workspace.builds() == 1), "no build started by itself"

    tools = server.reply(server.send("tools/list", {}))
    calls = [server.send_call("find_symbol", {"query": "Widget"}) for _ in range(2)]
    early = server.reply(calls[0], timeout=0.5)
    workspace.release_builds()
    answers = [payload(server.reply(call)["result"]) for call in calls]

    assert "find_symbol" in {tool["name"] for tool in tools["result"]["tools"]}
    assert early is None
    assert [[item["qualified_name"] for item in a["items"]] for a in answers] == [
        ["app.Widget"],
        ["app.Widget"],
    ]
    assert workspace.builds() == 1


def test_index_status_answers_while_the_startup_build_runs_and_a_call_waits(workspace):
    workspace.hold_builds()
    server = workspace.start_server()
    waiting = server.send_call("find_symbol", {"query": "Widget"})
    assert wait_until(lambda: workspace.builds() == 1), "no build started"

    during = payload(server.call("get_index_status"))
    still_waiting = server.reply(waiting, timeout=0) is None
    workspace.release_builds()
    payload(server.reply(waiting)["result"])
    after = payload(server.call("get_index_status"))

    assert still_waiting
    assert (during["status"], after["status"]) == ("indexing", "fresh")


def test_a_failed_startup_build_is_reported_on_stderr_and_the_next_calls_try_again(workspace):
    (workspace.gate / "fail").touch()
    server = workspace.start_server()
    failure = "project-mcp: background index build failed: RuntimeError: gated build failure"
    assert wait_until(lambda: failure in server.stderr()), server.stderr()

    while_broken = server.call("find_symbol", {"query": "Widget"})
    (workspace.gate / "fail").unlink()
    once_fixed = payload(server.call("find_symbol", {"query": "Widget"}))

    assert while_broken["isError"]
    assert "gated build failure" in while_broken["content"][0]["text"]
    assert [item["qualified_name"] for item in once_fixed["items"]] == ["app.Widget"]


def test_starting_on_a_stale_index_refreshes_it_before_any_call(workspace):
    first = workspace.start_server()
    payload(first.call("find_symbol", {"query": "Widget"}))
    first.process.stdin.close()
    first.process.wait(timeout=5)
    built_before = workspace.builds()
    (workspace.project / "app.py").write_text("class Gadget:\n    pass\n")
    (workspace.project / "zz.gated").write_text("gated and changed\n")

    second = workspace.start_server()
    refreshed = wait_until(lambda: workspace.builds() == built_before + 1)
    found = payload(second.call("find_symbol", {"query": "Gadget"}))

    assert built_before == 1
    assert refreshed, "the stale index was not refreshed by itself"
    assert [item["qualified_name"] for item in found["items"]] == ["app.Gadget"]
    assert workspace.builds() == built_before + 1


def test_closing_the_session_ends_a_build_and_the_next_start_finishes_it(workspace):
    workspace.hold_builds()
    first = workspace.start_server()
    assert wait_until(lambda: workspace.builds() == 1), "no build started"
    first.send_call("find_symbol", {"query": "Widget"})
    payload(first.call("get_index_status"))  # the waiting call has arrived by now

    first.process.stdin.close()
    exit_code = first.process.wait(timeout=5)
    workspace.release_builds()
    second = workspace.start_server()
    finished = wait_until(
        lambda: payload(second.call("get_index_status"))["status"] == "fresh"
    )
    found = payload(second.call("find_symbol", {"query": "Widget"}))

    assert exit_code == 0
    assert finished
    assert [item["qualified_name"] for item in found["items"]] == ["app.Widget"]
