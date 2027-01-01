"""Dynamic auto-loader for plugins in server/tools/."""

from __future__ import annotations

import asyncio
import importlib
import logging
import pkgutil
import re
import sys
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from server.config import Settings, TOOLS_DIR, not_set_up

logger = logging.getLogger("torva.tools")

ToolHandler = Callable[[dict[str, Any], Settings], Awaitable[dict[str, Any]]]

# Tools written by Torva's self_improve builder carry SELF_BUILT = True and always run under a hard timeout,
# so a hung generated tool can never stall a voice turn.
SELF_BUILT_TIMEOUT_SECONDS = 20.0
_TOOL_MODULE_RE = re.compile(r"^[a-z][a-z0-9_]{2,40}$")


def _with_timeout(runner: ToolHandler, seconds: float) -> ToolHandler:
    async def guarded(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
        try:
            return await asyncio.wait_for(runner(args, settings), timeout=seconds)
        except asyncio.TimeoutError:
            raise RuntimeError(f"timed out after {seconds:g} seconds") from None

    return guarded


@dataclass(frozen=True)
class LoadedTool:
    """Metadata and callable for a discovered tool plugin."""

    name: str
    spec: dict[str, Any]
    run: ToolHandler
    module: str = ""


def _log_tool_failure(name: str, args: dict[str, Any] | None, result: dict[str, Any]) -> None:
    """Best-effort hook: record failed/unsupported tool results in the self-improvement failure log."""
    try:
        from server import self_improve

        self_improve.note_tool_result(name, args, result)
    except Exception:
        logger.debug("Failure log hook failed", exc_info=True)


class ToolRegistry:
    """Discovers and dispatches tool plugins from server/tools/."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._tools: dict[str, LoadedTool] = {}
        self.reload()

    @staticmethod
    def _tool_from_module(module: Any, module_name: str) -> LoadedTool | None:
        spec = getattr(module, "TOOL_SPEC", None)
        runner = getattr(module, "run", None)
        if not isinstance(spec, dict) or not callable(runner):
            logger.warning("Skipping server.tools.%s: missing TOOL_SPEC or run()", module_name)
            return None
        fn_def = spec.get("function") or {}
        tool_name = str(fn_def.get("name") or module_name)
        if getattr(module, "SELF_BUILT", False) is True:
            runner = _with_timeout(runner, SELF_BUILT_TIMEOUT_SECONDS)
        return LoadedTool(name=tool_name, spec=spec, run=runner, module=module_name)

    def reload(self) -> None:
        """Scan server/tools/ and load every module defining TOOL_SPEC and run."""
        loaded: dict[str, LoadedTool] = {}
        if not TOOLS_DIR.exists():
            self._tools = loaded
            return

        for module_info in sorted(pkgutil.iter_modules([str(TOOLS_DIR)]), key=lambda m: m.name):
            if module_info.name.startswith("_"):
                continue
            module = importlib.import_module(f"server.tools.{module_info.name}")
            tool = self._tool_from_module(module, module_info.name)
            if tool is None:
                continue
            loaded[tool.name] = tool
            logger.info("Loaded tool plugin: %s", tool.name)

        self._tools = loaded

    def load_one(self, module_name: str) -> LoadedTool:
        """Hot-load a single NEW plugin module from server/tools/ without touching the others.

        Refuses to replace an already registered tool: hot loading is strictly additive.
        Raises ValueError/ImportError when the module is invalid; the registry is left unchanged then.
        """
        if not _TOOL_MODULE_RE.match(module_name or ""):
            raise ValueError(f"Invalid tool module name: {module_name!r}")
        if not (TOOLS_DIR / f"{module_name}.py").is_file():
            raise ValueError(f"No plugin file server/tools/{module_name}.py")
        full_name = f"server.tools.{module_name}"
        if any(t.module == module_name for t in self._tools.values()):
            raise ValueError(f"server.tools.{module_name} is already loaded")
        importlib.invalidate_caches()
        sys.modules.pop(full_name, None)
        try:
            module = importlib.import_module(full_name)
        except Exception:
            sys.modules.pop(full_name, None)
            raise
        tool = self._tool_from_module(module, module_name)
        if tool is None:
            sys.modules.pop(full_name, None)
            raise ValueError(f"server.tools.{module_name} has no TOOL_SPEC/run()")
        if tool.name in self._tools:
            sys.modules.pop(full_name, None)
            raise ValueError(f"A tool named {tool.name} is already loaded")
        self._tools[tool.name] = tool
        logger.info("Hot-loaded tool plugin: %s", tool.name)
        return tool

    def unload(self, tool_name: str, module_name: str | None = None) -> bool:
        """Remove a tool from the live registry (and its imported module); True if it was loaded."""
        existed = self._tools.pop(tool_name, None) is not None
        sys.modules.pop(f"server.tools.{module_name or tool_name}", None)
        return existed

    def openai_tools(self) -> list[dict[str, Any]]:
        """Return OpenAI-compatible tool specifications."""
        return [tool.spec for tool in self._tools.values()]

    def names(self) -> list[str]:
        """Return sorted list of registered tool names."""
        return sorted(self._tools.keys())

    async def execute(self, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        """Execute a registered tool plugin safely and return structured dict."""
        tool = self._tools.get(name)
        if tool is None:
            _log_tool_failure(name, args, {"error": "unknown tool", "summary": f"Unknown tool {name}."})
            return {
                "summary": f"Unknown tool {name}.",
                "telemetry": {
                    "title": name,
                    "subtitle": "Tool Error",
                    "status": "warn",
                    "metrics": [{"label": "Error", "value": "Not found"}],
                },
            }
        logger.info("Tool call: %s", name)
        if (missing := not_set_up(name, self._settings)) is not None:
            return missing
        try:
            result = await tool.run(args or {}, self._settings)
            if not isinstance(result, dict):
                return {"summary": str(result), "telemetry": None}
            _log_tool_failure(name, args, result)
            return result
        except Exception as exc:
            logger.exception("Tool %s failed", name)
            _log_tool_failure(name, args, {"error": str(exc), "summary": f"Tool {name} failed: {exc}"})
            return {
                "summary": f"Tool {name} failed: {exc}",
                "telemetry": {
                    "title": name,
                    "subtitle": "Execution Error",
                    "status": "warn",
                    "metrics": [{"label": "Error", "value": str(exc)[:48]}],
                },
            }
