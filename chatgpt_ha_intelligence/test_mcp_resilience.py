"""Dependency-free regression tests for the real catalogue functions."""
import ast
import asyncio
import logging
import time
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

ROOT = Path(__file__).parent
SOURCE = ROOT / "unified_mcp.py"


def load_functions(names, namespace):
    parsed = ast.parse(SOURCE.read_text())
    chosen = [node for node in parsed.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
              and node.name in names]
    assert len(chosen) == len(names)
    unit = ast.Module(body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0), *chosen], type_ignores=[])
    exec(compile(ast.fix_missing_locations(unit), str(SOURCE), "exec"), namespace)


class CatalogueTests(unittest.IsolatedAsyncioTestCase):
    async def test_catalogue_survives_outage_and_recovers(self):
        tool = SimpleNamespace(name="ReadConfigFile")
        client = SimpleNamespace(list_tools=AsyncMock(return_value=SimpleNamespace(tools=[tool])))

        @asynccontextmanager
        async def upstream(*args, **kwargs):
            yield client

        scope = dict(
            asyncio=asyncio, time=time, logger=logging.getLogger("test"),
            SOURCE_CACHE={"admin": []}, SOURCE_CHECKED={"admin": float("-inf")},
            SOURCE_AVAILABLE={"admin": False}, LAST_ERRORS={"admin": None},
            SOURCE_TOOL_COUNTS={"admin": 0}, SOURCE_TOOL_NAMES={"admin": []},
            CATALOG_TTL=30.0, RETRY_INTERVAL=15.0, DISCOVERY_DEADLINE=0.03,
            upstream=upstream,
        )
        load_functions({"error_summary", "mark_unavailable", "mark_available", "_list_source"}, scope)
        discover = scope["_list_source"]
        self.assertEqual(await discover("admin", "", ""), [tool])
        self.assertTrue(scope["SOURCE_AVAILABLE"]["admin"])
        await discover("admin", "", "")
        self.assertEqual(client.list_tools.await_count, 1)

        scope["SOURCE_CHECKED"]["admin"] = float("-inf")
        client.list_tools.side_effect = TimeoutError("private response")
        self.assertEqual(await discover("admin", "", ""), [tool])
        self.assertFalse(scope["SOURCE_AVAILABLE"]["admin"])
        self.assertEqual(scope["LAST_ERRORS"]["admin"], "TimeoutError")
        self.assertEqual(scope["SOURCE_TOOL_COUNTS"]["admin"], 1)
        await discover("admin", "", "")
        self.assertEqual(client.list_tools.await_count, 2)

        scope["SOURCE_CHECKED"]["admin"] = float("-inf")
        client.list_tools.side_effect = None
        self.assertEqual(await discover("admin", "", ""), [tool])
        self.assertTrue(scope["SOURCE_AVAILABLE"]["admin"])

        async def slow():
            await asyncio.sleep(1)

        scope["SOURCE_CHECKED"]["admin"] = float("-inf")
        client.list_tools.side_effect = slow
        self.assertEqual(await discover("admin", "", ""), [tool])
        self.assertFalse(scope["SOURCE_AVAILABLE"]["admin"])

    def test_exception_group_reports_leaf_without_payload(self):
        scope = {}
        load_functions({"error_summary"}, scope)
        err = ExceptionGroup("outer", [TimeoutError("private"), ConnectionError("secret")])
        self.assertEqual(scope["error_summary"](err), "TimeoutError; ConnectionError")


if __name__ == "__main__":
    unittest.main()
