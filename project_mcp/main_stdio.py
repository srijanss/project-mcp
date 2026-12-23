import asyncio
import contextlib
import functools
import inspect
import json
import os
import sqlite3
import sys
import threading
import typing
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent

from project_mcp.config import ConfigError, load_config
from project_mcp.coverage import coverage_block, referenced_paths, server_instructions
from project_mcp.db import get_connection
from project_mcp.indexer import ensure_fresh_index, get_index_status, refresh_index
from project_mcp.plugins import registry as registry_module
from project_mcp.tools.dependencies import matching_dependency
from project_mcp.tools.architecture import get_architecture_context, get_architecture_facts
from project_mcp.tools.legacy import get_legacy_hotspots, get_legacy_signals
from project_mcp.tools.git import (
    get_change_coupling,
    get_change_history,
    get_hotspots,
)
from project_mcp.tools.project import get_project_overview
from project_mcp.tools.symbol_details import describe_symbol
from project_mcp.tools.symbols import (
    find_symbol,
    get_dependencies,
    get_dependents,
)
from project_mcp.tools.tests import (
    MAX_TESTS_NAMED_PER_FILE,
    get_test_summary,
    get_tests_for,
)
from project_mcp.tools.context_packs import (
    get_context_for_architecture,
    get_context_for_bug,
    get_context_for_feature,
    get_context_for_refactor,
    get_context_for_symbol,
)


MAX_TOOL_OUTPUT_CHARS = 20_000
DEFAULT_FIND_SYMBOL_LIMIT = 50
BUILD_POLL_SECONDS = 0.02


class _StartupBuild:
    """Builds or refreshes the index in the background when the server starts."""

    def __init__(self, project_root: Path, config) -> None:
        self._project_root = project_root
        self._config = config
        self._thread: threading.Thread | None = None
        self._opening = threading.Lock()

    def start(self) -> None:
        # A daemon thread, so closing the session does not wait for the build.
        # The build is one transaction: cut short, it leaves the index as it was.
        self._thread = threading.Thread(target=self._run, name="startup-index", daemon=True)
        self._thread.start()

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    async def finished(self) -> None:
        """Wait for the build without holding a thread, so any number of calls
        can wait while others are answered, and closing the session ends the wait."""
        while self.running:
            await asyncio.sleep(BUILD_POLL_SECONDS)

    def connect(self) -> sqlite3.Connection:
        """Open the index, one thread at a time.

        Opening creates or upgrades the tables, which the build and a status
        call must not both do at once.
        """
        with self._opening:
            return get_connection(self._project_root)

    def _run(self) -> None:
        try:
            # Closing also rolls a failed build back, freeing the write lock.
            with contextlib.closing(self.connect()) as conn:
                ensure_fresh_index(conn, self._project_root, self._config)
        except Exception as exc:
            # The next tool call tries again and reports its own error.
            print(
                f"project-mcp: background index build failed: {type(exc).__name__}: {exc}",
                file=sys.stderr,
                flush=True,
            )


def _indexed_dependencies(project_root: Path, config, ecosystem: str | None) -> list[dict]:
    """Indexed dependencies of every ecosystem, or only of `ecosystem`."""
    conn = get_connection(project_root)
    ensure_fresh_index(conn, project_root, config)
    project_id = conn.execute(
        "SELECT id FROM projects WHERE root_path = ?", (str(project_root),)
    ).fetchone()[0]
    rows = conn.execute(
        """
        SELECT name, ecosystem, declared_version, resolved_version
        FROM dependencies WHERE project_id = ? AND (? IS NULL OR ecosystem = ?)
        ORDER BY ecosystem, name
        """,
        (project_id, ecosystem, ecosystem),
    ).fetchall()
    return [
        {
            "name": name,
            "ecosystem": dependency_ecosystem,
            "version": resolved_version or declared_version,
            "version_status": (
                "resolved" if resolved_version else "declared" if declared_version else "unknown"
            ),
        }
        for name, dependency_ecosystem, declared_version, resolved_version in rows
    ]


def _symbol_name(
    qualified_name: str | None,
    query: str | None,
    symbol: str | None,
    name: str | None,
    *,
    allow_empty: bool = False,
) -> str:
    """The name a symbol tool was asked about, under any of its accepted spellings.

    With `allow_empty`, an explicitly passed "" counts (find_symbol browses
    every symbol with it); otherwise only a non-empty name does.
    """
    for spelling in (qualified_name, query, symbol, name):
        if spelling or (allow_empty and spelling is not None):
            return spelling
    raise ToolError("a symbol is required: pass qualified_name, name, query or symbol")


def _size(value) -> int:
    return len(json.dumps(value, default=str))


def _cap_output(result, budget: int = MAX_TOOL_OUTPUT_CHARS):
    """Trim oversized results so clients don't overflow into a saved file."""
    if _size(result) <= budget:
        return result
    if isinstance(result, list):
        return _cap_list(result, budget)
    if isinstance(result, dict):
        return _cap_dict(result, budget)
    return result


def _compact(result, wrapped: bool = False):
    """Send a dict as compact JSON; the framework would indent it by two spaces.

    `wrapped` marks a tool whose output schema nests its value under `result`.
    """
    if not isinstance(result, dict):
        return result
    text = json.dumps(result, default=str, separators=(",", ":"))
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content={"result": result} if wrapped else None,
    )


def _cap_list(result: list, budget: int) -> dict:
    def wrap(count: int) -> dict:
        return {
            "truncated": True,
            "total": len(result),
            "returned": count,
            "items": result[:count],
        }

    low, high = 0, len(result)  # largest prefix that fits, by bisection
    while low < high:
        mid = (low + high + 1) // 2
        if _size(wrap(mid)) <= budget:
            low = mid
        else:
            high = mid - 1
    return wrap(low)


def _cap_dict(result: dict, budget: int) -> dict:
    trimmed: dict[str, dict] = {}
    capped = {**result, "truncated": True, "truncated_fields": trimmed}
    while _size(capped) > budget:
        path = _largest_trimmable(capped)
        if path is None:
            break
        value = _value_at(capped, path)
        field = ".".join(path)
        total = trimmed.get(field, {}).get("total", len(value))
        kept = _halved(value)
        capped = _with_value_at(capped, path, kept)
        trimmed[field] = {"total": total, "returned": len(kept)}
    return capped if trimmed else result


def _halved(value):
    """The first half of a list, string or dict (by entries)."""
    if isinstance(value, dict):
        return dict(list(value.items())[: len(value) // 2])
    return value[: len(value) // 2]


def _placeholder(value):
    """`value`, or None in place of a non-empty list, string or dict."""
    return None if isinstance(value, (list, str, dict)) and value else value


def _largest_trimmable(result: dict):
    """Key path of the biggest non-empty list, string or dict at any dict depth.

    A dict counts for its keys and scalar values alone, so one of thousands of
    small entries is trimmed before a short string, and a long string inside
    a dict is trimmed before the dict.
    """
    best: tuple[int, tuple[str, ...]] | None = None
    stack: list[tuple[tuple[str, ...], dict]] = [((), result)]
    while stack:
        prefix, node = stack.pop()
        for key, value in node.items():
            if not prefix and key == "truncated_fields":
                continue
            if isinstance(value, dict):
                stack.append(((*prefix, key), value))
                if not value:
                    continue
                size = _size({k: _placeholder(v) for k, v in value.items()})
                if best is None or size > best[0]:
                    best = (size, (*prefix, key))
            elif isinstance(value, (list, str)) and value:
                size = _size(value)
                if best is None or size > best[0]:
                    best = (size, (*prefix, key))
    return None if best is None else best[1]


def _value_at(node: dict, path: tuple[str, ...]):
    for key in path:
        node = node[key]
    return node


def _with_value_at(node: dict, path: tuple[str, ...], value) -> dict:
    """A copy of `node` with the value at `path` replaced, leaving `node` as it was."""
    key, *rest = path
    return {**node, key: _with_value_at(node[key], tuple(rest), value) if rest else value}


def _with_coverage(result, block: dict, needs_plugins: bool) -> dict:
    """`result` carrying `block` under "coverage"; a list moves under "items".

    An empty list says why: `not_analyzed` when the tool's data comes from
    plugins and none analyzed its scope, else `none_found`.
    """
    if isinstance(result, list):
        result = {"items": result}
    result = {**result, "coverage": block}
    if result.get("items") == []:
        unanalyzed = needs_plugins and block["status"] == "none"
        result["reason"] = "not_analyzed" if unanalyzed else "none_found"
    return result


def _guard_tools(server: MCPServer, coverage=None, ready=None) -> None:
    """Make every tool registered on `server` well behaved.

    Every tool first awaits `ready()`, when given, then runs in a worker
    thread; `server.tool(waits=False)` marks one that answers without waiting.

    Failures surface their real message (the framework hides the text of
    unexpected exceptions behind a bare "Error executing tool"; a ToolError
    keeps it), and oversized list results are trimmed and flagged.
    `coverage(result, arguments)`, when given, builds the coverage block
    every result carries. `server.tool(needs_plugins=True)` marks a tool whose
    data comes from plugins.
    """
    register = server.tool

    def tool(*args, needs_plugins: bool = False, waits: bool = True, **kwargs):
        decorate = register(*args, **kwargs)

        def wrap(fn):
            signature = inspect.signature(fn)
            returns_list = typing.get_origin(signature.return_annotation) is list

            def answer(*fn_args, **fn_kwargs):
                try:
                    result = fn(*fn_args, **fn_kwargs)
                    block = None if coverage is None else coverage(result, fn_kwargs)
                    if block is None:
                        result = _cap_output(result)
                    else:
                        # Leave room for the block and the key it sits under.
                        budget = MAX_TOOL_OUTPUT_CHARS - _size({"items": [], "coverage": block})
                        result = _with_coverage(
                            _cap_output(result, budget), block, needs_plugins
                        )
                    return _compact(result, wrapped=returns_list)
                except ToolError:
                    raise
                except Exception as exc:
                    raise ToolError(f"{type(exc).__name__}: {exc}") from exc

            @functools.wraps(fn)
            async def guarded(*fn_args, **fn_kwargs):
                if waits and ready is not None:
                    await ready()
                return await asyncio.to_thread(answer, *fn_args, **fn_kwargs)

            if returns_list:
                # A trimmed list is returned as a dict, so widen the output schema.
                guarded.__signature__ = signature.replace(
                    return_annotation=list[dict] | dict
                )
            return decorate(guarded)

        return wrap

    server.tool = tool


def build_server(project_root: Path) -> MCPServer:
    config = load_config(project_root)
    # Built now so an invalid plugin selection fails startup.
    registry = registry_module.configured_registry(config)
    build = _StartupBuild(project_root, config)

    @contextlib.asynccontextmanager
    async def lifespan(_server):
        build.start()
        yield {}

    server = MCPServer(
        "project-mcp", instructions=server_instructions(registry), lifespan=lifespan
    )

    def coverage(result, arguments) -> dict:
        conn = build.connect()
        return coverage_block(conn, registry, referenced_paths(conn, [result, arguments]))

    _guard_tools(server, coverage, build.finished)

    @server.tool(needs_plugins=True)
    def list_dependencies(ecosystem: str | None = None) -> list[dict]:
        """List the dependencies the project's manifests declare, per ecosystem."""
        return _indexed_dependencies(project_root, config, ecosystem)

    @server.tool(needs_plugins=True)
    def get_dependency_version(
        name: str, ecosystem: str | None = None
    ) -> dict:
        """Return a project's declared or resolved dependency version."""
        dependencies = _indexed_dependencies(project_root, config, ecosystem)
        dependency = matching_dependency(dependencies, name, registry)
        return {"status": "not_found"} if dependency is None else dependency

    @server.tool(name="get_project_overview")
    def get_project_overview_tool() -> dict:
        """Return a summary of the project's languages, roots, and manifests."""
        return get_project_overview(project_root)

    @server.tool(name="find_symbol", needs_plugins=True)
    def find_symbol_tool(
        query: str | None = None,
        name: str | None = None,
        symbol: str | None = None,
        qualified_name: str | None = None,
        limit: int = DEFAULT_FIND_SYMBOL_LIMIT,
        offset: int = 0,
        kind: str | None = None,
        include_migrations: bool = False,
    ) -> list[dict]:
        """Find symbols whose name or qualified name matches the query.

        Exact names rank first, then prefixes, then substrings. `kind` filters
        (class, function, method, field, module, ...); migrations are left out
        unless `include_migrations`. When more than `limit` symbols match, the
        result is {"truncated": true, "items": [...], "next_offset": N}: pass
        `offset=N` for the next page. `name`, `symbol` and `qualified_name`
        are aliases for `query`.
        """
        query = _symbol_name(qualified_name, query, symbol, name, allow_empty=True)
        if limit < 1:
            raise ToolError("limit must be at least 1")
        if offset < 0:
            raise ToolError("offset must not be negative")
        rows = find_symbol(
            project_root,
            query,
            include_migrations=include_migrations,
            kind=kind,
            limit=limit + 1,  # one extra row tells us whether another page exists
            offset=offset,
        )
        if len(rows) > limit:
            return {
                "truncated": True,
                "returned": limit,
                "next_offset": offset + limit,
                "items": rows[:limit],
            }
        return rows

    @server.tool(name="get_symbol_context", needs_plugins=True)
    def get_symbol_context_tool(
        qualified_name: str | None = None,
        query: str | None = None,
        symbol: str | None = None,
        name: str | None = None,
    ) -> dict:
        """Return one symbol's location, source, direct callers/callees and tests.

        `source` is cut at 80 lines (see `source_truncated`); tests fall back
        to the enclosing module's, marked `scope: "module"`. `name`,
        `query` and `symbol` are aliases for `qualified_name`.
        """
        return describe_symbol(project_root, _symbol_name(qualified_name, query, symbol, name))

    @server.tool(name="get_dependencies", needs_plugins=True)
    def get_dependencies_tool(
        qualified_name: str | None = None,
        query: str | None = None,
        symbol: str | None = None,
        name: str | None = None,
    ) -> list[dict]:
        """Return what a symbol or module imports or inherits from.

        `name`, `query` and `symbol` are aliases for `qualified_name`.
        """
        return get_dependencies(project_root, _symbol_name(qualified_name, query, symbol, name))

    @server.tool(name="get_dependents", needs_plugins=True)
    def get_dependents_tool(
        qualified_name: str | None = None,
        query: str | None = None,
        symbol: str | None = None,
        name: str | None = None,
    ) -> list[dict]:
        """Return what imports or inherits from a symbol or module.

        `name`, `query` and `symbol` are aliases for `qualified_name`.
        """
        return get_dependents(project_root, _symbol_name(qualified_name, query, symbol, name))

    @server.tool(name="get_tests_for", needs_plugins=True)
    def get_tests_for_tool(
        qualified_name: str | None = None,
        query: str | None = None,
        symbol: str | None = None,
        name: str | None = None,
        limit: int = MAX_TESTS_NAMED_PER_FILE,
    ) -> list[dict]:
        """Return tests associated with a source module or symbol, with confidence and evidence.

        `name`, `query` and `symbol` are aliases for `qualified_name`.
        Each test file names at most `limit` tests (`tests_total` gives the full
        count when more exist); `limit=0` names every test. A file reached
        through several call `paths` names every test at the top level and at
        most `limit` per path.
        """
        return get_tests_for(
            project_root, _symbol_name(qualified_name, query, symbol, name), limit
        )

    @server.tool(name="get_test_summary", needs_plugins=True)
    def get_test_summary_tool() -> dict:
        """Return project-wide test counts and test-relationship confidence breakdown."""
        return get_test_summary(project_root)

    @server.tool(name="get_index_status", waits=False)
    def get_index_status_tool() -> dict:
        """Return whether the local index is fresh, stale, never indexed, or being built."""
        building = build.running
        conn = build.connect()
        if building:
            return {**get_index_status(conn, registry=registry), "status": "indexing"}
        return get_index_status(conn, project_root, config, registry)

    @server.tool(name="refresh_index")
    def refresh_index_tool() -> dict:
        """Force an incremental re-index of changed/new/deleted files."""
        conn = get_connection(project_root)
        refresh_index(conn, project_root, config, registry)
        return get_index_status(conn, project_root, config, registry)

    @server.tool(name="get_change_history")
    def get_change_history_tool(path: str) -> dict:
        """Return a file's git change count and last-changed date."""
        return get_change_history(project_root, path)

    @server.tool(name="get_hotspots")
    def get_hotspots_tool() -> list[dict]:
        """Return high-churn files (git hotspots)."""
        return get_hotspots(project_root)

    @server.tool(name="get_change_coupling")
    def get_change_coupling_tool(path: str) -> list[dict]:
        """Return files historically changed together with a target file."""
        return get_change_coupling(project_root, path)

    @server.tool(name="get_architecture_facts")
    def get_architecture_facts_tool() -> list[dict]:
        """Return all indexed explicit architecture facts."""
        return get_architecture_facts(project_root)

    @server.tool(name="get_architecture_context")
    def get_architecture_context_tool(area: str | None = None) -> dict:
        """Return explicit architecture facts, optionally filtered to an area."""
        return get_architecture_context(project_root, area)

    @server.tool(name="get_legacy_hotspots")
    def get_legacy_hotspots_tool(limit: int = 20) -> list[dict]:
        """Return targets ranked by number of evidence-backed legacy signals."""
        return get_legacy_hotspots(project_root, limit)

    @server.tool(name="get_legacy_signals")
    def get_legacy_signals_tool(target: str) -> list[dict]:
        """Return evidence-backed legacy signals for a single target."""
        return get_legacy_signals(project_root, target)

    @server.tool(name="get_context_for_symbol", needs_plugins=True)
    def get_context_for_symbol_tool(
        qualified_name: str | None = None,
        query: str | None = None,
        symbol: str | None = None,
        name: str | None = None,
    ) -> dict:
        """Return a compact context pack for a specific symbol.

        `name`, `query` and `symbol` are aliases for `qualified_name`.
        """
        return get_context_for_symbol(
            project_root, _symbol_name(qualified_name, query, symbol, name)
        )

    @server.tool(name="get_context_for_feature", needs_plugins=True)
    def get_context_for_feature_tool(query: str) -> dict:
        """Return a compact context pack for a feature query."""
        return get_context_for_feature(project_root, query)

    @server.tool(name="get_context_for_bug", needs_plugins=True)
    def get_context_for_bug_tool(query: str) -> dict:
        """Return a compact context pack for a bug investigation query."""
        return get_context_for_bug(project_root, query)

    @server.tool(name="get_context_for_refactor", needs_plugins=True)
    def get_context_for_refactor_tool(target: str) -> dict:
        """Return a compact context pack for a refactor target."""
        return get_context_for_refactor(project_root, target)

    @server.tool(name="get_context_for_architecture")
    def get_context_for_architecture_tool(area: str) -> dict:
        """Return a compact context pack for an architecture area."""
        return get_context_for_architecture(project_root, area)

    return server


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv:
        project_root = Path(argv[0])
    elif "PROJECT_MCP_ROOT" in os.environ:
        project_root = Path(os.environ["PROJECT_MCP_ROOT"])
    else:
        project_root = Path.cwd()

    try:
        server = build_server(project_root)
    except ConfigError as exc:
        print(f"project-mcp: startup error: {exc}", file=sys.stderr)
        return 1

    server.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
