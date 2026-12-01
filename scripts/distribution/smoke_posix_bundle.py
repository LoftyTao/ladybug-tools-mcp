"""Exercise the relocated offline installation using only its own Python and launcher."""

import asyncio
import json
from pathlib import Path
import subprocess
import sys

from fastmcp import Client
from fastmcp.client.transports import StdioTransport


async def check(bundle: Path, report: dict) -> None:
    launcher = bundle / "bin/lbt-mcp"
    status = json.loads(subprocess.check_output([launcher, "status"]))
    assert status["status"] == "installed" and Path(status["home"]) == bundle, status
    gardens = Path(status["gardens_root"])
    assert gardens.is_dir() and not gardens.is_relative_to(bundle)
    # Following venv/bin/python's symlink would lose access to the installed packages.
    recorded_prefix = subprocess.check_output([status["python"], "-Ic", "import sys; print(sys.prefix)"], text=True)
    assert Path(recorded_prefix.strip()) == Path(sys.prefix)
    assert report["ok"] and report["mode"] == "offline_bundle" and report["smoke"], report["errors"]
    engines = report["checks"]["runtime_engines"]["engines"]
    for engine, key in (
        ("openstudio", "exe"),
        ("energyplus", "exe"),
        ("radiance", "bin_path"),
        ("ironbug_console", "dotnet_exe"),
    ):
        assert Path(engines[engine][key]).resolve().is_relative_to(bundle), engines[engine]
    assert report["checks"]["pyhygrothermfem_fairyfly"]["ok"]
    for name in ("openstudio", "energyplus", "rtrace", "evalglare", "ironbug_bridge", "lbt_rune_viewer"):
        probe = report["smoke_probes"][name]
        assert probe["ok"] and not probe.get("skipped"), probe
    subprocess.run([Path(sys.prefix) / "bin/honeybee-energy", "--version"], check=True)
    async with Client(StdioTransport(str(launcher), ["serve"], keep_alive=False), timeout=120) as client:
        assert "execute" in {tool.name for tool in await client.list_tools()}
        skill = await client.read_resource("skill://ladybug-tools/SKILL.md")
        assert skill and "name: ladybug-tools" in skill[0].text
        root = gardens / "Offline MCP"
        result = await client.call_tool(
            "execute",
            {"code": f"return await call_tool('GD_Create', {{'name': 'Offline MCP', 'root_dir': {str(root)!r}}})"},
        )
        assert not result.is_error and (root / "garden.json").is_file(), result


if __name__ == "__main__":
    asyncio.run(check(Path(sys.argv[1]).resolve(), json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))))
