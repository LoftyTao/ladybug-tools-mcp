"""Contract tests through FastMCP's actual request handlers."""

import asyncio
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from ladybug_tools_mcp.code_mode import create_code_mode_transform
from ladybug_tools_mcp.discovery import rank_tools
from ladybug_tools_mcp.effects import EXTERNAL_ACTION, LOCAL_MODIFY, LOCAL_WRITE, READ_ONLY
from ladybug_tools_mcp.server import create_mcp

_GUIDES = {"annual_energy", "annual_daylight", "weather_comfort", "diagnose_run"}
_DISCOVERY = {"search", "get_schema", "tags", "list_tools"}


def test_code_and_native_catalogs_share_registered_tools_and_workflows(tmp_path: Path):
    async def check():
        native = create_mcp(tool_mode="native")
        code = create_mcp(tool_mode="code")
        tools = await native.list_tools()
        registered = {t.name for t in tools}
        assert len(registered) in (106, 112)
        for name in registered:
            for term in (name, name.lower(), name.replace("_", "-"), name.replace("_", "")):
                assert [t.name for t in await rank_tools(tools, term)] == [name]

        for server in (code, native):
            @server.tool(name="HiddenOperation", tags={"internal"})
            def hidden() -> str:
                raise AssertionError("hidden operation was executed")

            async with Client(server) as client:
                listed = await client.list_tools()
                assert [t.name for t in listed] == [t.name for t in await client.list_tools()]
                names = {t.name for t in listed}
                assert names == (registered if server is native else _DISCOVERY | {"execute"})
                assert "GD_Poll_Run" in server.instructions
                if server is code:
                    for t in listed:
                        assert t.annotations.read_only_hint is (t.name in _DISCOVERY)
                        assert t.annotations.destructive_hint is (t.name == "execute")
                    schema = await client.call_tool("get_schema", {"tools": sorted(registered), "detail": "brief"})
                    assert {s for s in re.findall(r"(?m)^- (\w+):", schema.data)} == registered
                    empty = await client.call_tool("search", {"query": "HiddenOperation", "detail": "full"})
                    assert json.loads(empty.data) == []
                    with pytest.raises(ToolError, match="Unknown tool"):
                        await client.call_tool("execute", {"code": 'return await call_tool("HiddenOperation", {})'})
                else:
                    with pytest.raises(ToolError):
                        await client.call_tool("HiddenOperation", {})
                    by_name = {t.name: t for t in listed}
                    assert by_name["HB_Remove_Objects"].annotations.destructive_hint
                    assert by_name["DF_Remove_Objects"].annotations.destructive_hint
                    if "FF_Read_Results" in by_name:
                        assert not by_name["FF_Read_Results"].annotations.read_only_hint

                resources = {str(r.uri) for r in await client.list_resources()}
                assert {"lbt://guides/workflows", "skill://ladybug-tools/SKILL.md"} <= resources
                index = (await client.read_resource("lbt://guides/workflows"))[0].text
                assert {p.name for p in await client.list_prompts()} == _GUIDES
                for key in _GUIDES:
                    uri = f"lbt://guides/workflows/{key}"
                    assert uri in index
                    guide = (await client.read_resource(uri))[0].text
                    rendered = await client.get_prompt(key, {"garden_root": str(tmp_path), "objective": "校舍方案"})
                    message = rendered.messages[0].content.text
                    assert guide.split("\n\n")[1] in message and "校舍方案" in message
                    assert set(re.findall(r"\b[A-Z]{2,3}_[A-Z]\w+", guide)) <= registered
                assert not (tmp_path / "garden.json").exists()

    asyncio.run(check())


def test_bilingual_search_and_scoped_results():
    async def check():
        async with Client(create_mcp(tool_mode="code")) as client:
            cases = {
                "创建房间": "HB_Create_Objects", "create room": "HB_Create_Objects",
                "创建项目": "GD_Create", "add windows": "HB_Create_Apertures",
                "天气": "LB_Manage_Weather", "搜索气象文件": "LB_Manage_Weather",
                "逐时能耗": "EP_Read_Result_Data", "采光": "RAD_Start_Simulation",
                "眩光": "RAD_Read_Results", "热舒适": "LB_Calculate_Comfort",
                "建模": "HB_Create_Model", "honeybee model": "HB_Create_Model",
                "热桥": "FF_Read_Results", "天空": "RAD_Create_Sky_Asset",
            }
            for query, expected in cases.items():
                result = await client.call_tool("search", {"query": query})
                names = re.findall(r"(?m)^- (\w+):", result.data)
                assert 0 < len(names) <= 6, query
                assert expected in names[:5], (query, names)
                if query in {"创建房间", "create room", "逐时能耗", "热舒适", "add windows", "创建项目"}:
                    assert names[0] == expected
            matching = await client.call_tool("search", {"query": "add windows", "tags": ["aperture"], "detail": "full", "limit": 1})
            assert [r["name"] for r in json.loads(matching.data)] == ["HB_Create_Apertures"]
            filtered = await client.call_tool("search", {"query": "HB_Create_Model", "tags": ["unavailable"], "detail": "full"})
            assert json.loads(filtered.data) == []
            full = await client.call_tool("search", {"query": "model", "limit": 10})
            assert len(re.findall(r"(?m)^- (\w+):", full.data)) == 10

    asyncio.run(check())


def test_native_calls_keep_full_handoff_and_preview(tmp_path: Path):
    async def check():
        root = str(tmp_path / "Native")
        async with Client(create_mcp(tool_mode="native")) as client:
            created = (await client.call_tool("GD_Create", {"root_dir": root})).structured_content
            assert Path(created["garden_root"]) == Path(root)
            with patch("web_view.maybe_record_code_mode_preview") as record:
                model = (await client.call_tool("HB_Create_Model", {"garden_root": root, "identifier":"A"})).structured_content
                record.assert_called_once()
                assert record.call_args.kwargs["tool_name"] == "HB_Create_Model"
            target = model["model_target"]
            await client.call_tool("HB_Create_Model", {"garden_root": root, "identifier":"B", "set_base": True})
            val = (await client.call_tool("HB_Validate_Model", {"garden_root": root, "model_target": target})).structured_content
            assert val["model_target"] == target
            assert val["is_valid"] == val["valid"]

    asyncio.run(check())


def test_modes_and_sandbox_configuration(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("LBT_MCP_TOOL_MODE", "invalid")
    with pytest.raises(ValueError, match="LBT_MCP_TOOL_MODE"):
        create_mcp()
    assert create_code_mode_transform().max_tool_calls == 100


def test_tool_annotations_match_side_effect_invariants():
    """Every registered MCP tool must declare accurate READ_ONLY / LOCAL_WRITE / LOCAL_MODIFY / EXTERNAL_ACTION hints."""
    canonical = {
        (READ_ONLY.read_only_hint, READ_ONLY.destructive_hint, READ_ONLY.idempotent_hint, READ_ONLY.open_world_hint): "READ_ONLY",
        (LOCAL_WRITE.read_only_hint, LOCAL_WRITE.destructive_hint, LOCAL_WRITE.idempotent_hint, LOCAL_WRITE.open_world_hint): "LOCAL_WRITE",
        (LOCAL_MODIFY.read_only_hint, LOCAL_MODIFY.destructive_hint, LOCAL_MODIFY.idempotent_hint, LOCAL_MODIFY.open_world_hint): "LOCAL_MODIFY",
        (EXTERNAL_ACTION.read_only_hint, EXTERNAL_ACTION.destructive_hint, EXTERNAL_ACTION.idempotent_hint, EXTERNAL_ACTION.open_world_hint): "EXTERNAL_ACTION",
    }
    expected_read_only = {
        "LB_Get_Runtime_Config",
        "LB_Search_Standards_Library",
        "GD_Get",
        "GD_List",
        "GD_List_Artifacts",
        "GD_List_Models",
        "FP_Get",
        "FP_Get_Active_Context",
        "HB_Search_Model_Objects",
        "HB_Get_Model_Summary",
        "HB_Validate_Model",
        "DF_Inspect_Model",
        "DF_Search_Objects",
        "DF_Validate_Model",
        "EP_Summarize_Results",
        "EP_Read_Errors",
        "RAD_Create_Parameters",
        "IB_List_Components",
        "IB_Describe_Component",
        "IB_Inspect_System",
        "IB_Validate_System",
        "FF_Validate_Model",
    }
    expected_external = {
        "LB_Manage_Weather",
        "LB_Run_Solar_Geometry_Study",
        "EP_Start_Simulation",
        "EP_Run_Simulation_File",
        "RAD_Start_Simulation",
        "RAD_Manage_Recipes",
        "RAD_Process_HDR_Image",
        "DF_URBANopt_Prepare_Project",
        "DF_URBANopt_Start_Simulation",
        "DF_URBANopt_Read_Results",
        "DF_DES_Run_Step",
        "DF_Grid_Start_Simulation",
        "DF_UWG_Run",
        "FF_Start_Simulation",
        "GD_Web_View_Start_Mode",
    }
    expected_local_write = {
        "GD_Create",
        "GD_Export_Model_File",
        "GD_List_Runs",
        "GD_Poll_Run",
        "GD_Read_Run_Logs",
        "GD_Web_View_Capture",
        "FP_Create",
        "HB_Create_Model",
        "HB_Create_Objects",
        "HB_Create_Apertures",
        "HB_Create_Shades",
        "DF_Model",
        "DF_Create_Objects",
        "DF_Transfer_Model",
        "DF_To_Visualization_Set",
        "DF_DES_Create_Object",
        "DF_DES_Export_Model",
        "DF_Grid_Create_Object",
        "DF_Grid_Results",
        "EP_Create_Material",
        "EP_Create_Construction",
        "EP_Create_Construction_Set",
        "EP_Create_Load",
        "EP_Create_Program_Type",
        "EP_Create_Schedule_Ruleset",
        "EP_Create_HVAC_Template",
        "EP_Create_PV_Or_Load_Center",
        "EP_Create_Simulation_Parameter",
        "EP_Read_Result_Data",
        "RAD_Create_Sky_Asset",
        "RAD_Create_Modifier",
        "RAD_Create_Modifier_Set",
        "RAD_Read_Results",
        "RAD_Grid_Result_To_Visualization_Set",
        "IB_Create_System",
        "LB_Calculate_Comfort",
        "LB_Analyze_Data_Collection",
        "LB_Climate_Calc",
        "LB_Honeybee_To_Visualization_Set",
        "LB_Chart_To_Visualization_Set",
        "LB_Sky_To_Visualization_Set",
        "LB_Compose_Visualization_Sets",
        "LB_Export_Visualization_Set",
        "LB_Data_Collection_To_File",
        "FF_Create_Model",
        "FF_Read_Results",
        "FF_To_Visualization_Set",
    }
    expected_local_modify = {
        "GD_Cancel_Run",
        "GD_Cleanup_Workspace",
        "GD_Manage_Base_Model",
        "GD_Manage_Versions",
        "GD_Properties_Library",
        "GD_Web_View_Stop_Mode",
        "GD_Web_View_Present",
        "GD_Web_View_Get_Context",
        "FP_Cleanup_All",
        "HB_Edit_Model",
        "HB_Edit_Objects",
        "HB_Transform_Objects",
        "HB_Remove_Objects",
        "HB_Relate_Model",
        "HB_Repair_Model",
        "DF_Edit_Object",
        "DF_Remove_Objects",
        "DF_Process_Geometry",
        "DF_Apply_Properties",
        "DF_UWG_Properties",
        "EP_Setup_Room_Energy_Controls",
        "RAD_Create_Scene_Asset",
        "RAD_Manage_Luminaires",
        "RAD_Setup_Dynamic_Group",
        "IB_Apply_To_Model",
        "IB_Configure_Loops",
        "IB_Upsert_Components",
        "FF_Edit_Model",
    }

    native = create_mcp(tool_mode="native")
    tools = asyncio.run(native.list_tools())
    by_label: dict[str, set[str]] = {
        "READ_ONLY": set(),
        "LOCAL_WRITE": set(),
        "LOCAL_MODIFY": set(),
        "EXTERNAL_ACTION": set(),
    }
    for tool in tools:
        ann = tool.annotations
        assert ann is not None, f"{tool.name} is missing ToolAnnotations"
        sig = (ann.read_only_hint, ann.destructive_hint, ann.idempotent_hint, ann.open_world_hint)
        assert sig in canonical, f"{tool.name} has non-canonical annotations: {ann}"
        by_label[canonical[sig]].add(tool.name)

    registered = {t.name for t in tools}
    assert by_label["READ_ONLY"] == (expected_read_only & registered)
    assert by_label["LOCAL_WRITE"] == (expected_local_write & registered)
    assert by_label["LOCAL_MODIFY"] == (expected_local_modify & registered)
    assert by_label["EXTERNAL_ACTION"] == (expected_external & registered)

    # Lock key negative invariants: tools that can persist reports/data/annotations must never be READ_ONLY.
    for writer_tool in (
        "EP_Read_Result_Data",
        "RAD_Read_Results",
        "DF_Grid_Results",
        "GD_Web_View_Get_Context",
        "GD_List_Runs",
        "GD_Poll_Run",
        "GD_Read_Run_Logs",
    ):
        assert writer_tool not in by_label["READ_ONLY"]


def test_cold_server_startup_defers_heavy_sdk_imports():
    """Building the Code Mode server must not eagerly import VTK, Honeybee, or Dragonfly SDKs."""
    repo_src = str(Path(__file__).resolve().parents[1] / "src")
    env = dict(os.environ)
    env["PYTHONPATH"] = repo_src
    env["PYTHONUTF8"] = "1"
    probe = (
        "import json, sys; "
        "from ladybug_tools_mcp.server import create_mcp; "
        "mcp = create_mcp(tool_mode='code'); "
        "loaded = {"
        "'vtk': any(m == 'vtk' or m.startswith(('vtkmodules', 'ladybug_vtk')) for m in sys.modules), "
        "'honeybee': any(m == 'honeybee' or m.startswith('honeybee.') for m in sys.modules), "
        "'dragonfly': any(m == 'dragonfly' or m.startswith('dragonfly.') for m in sys.modules), "
        "}; "
        "print(json.dumps(loaded))"
    )
    completed = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        env=env,
        check=True,
        timeout=60,
    )
    loaded = json.loads(completed.stdout.strip().splitlines()[-1])
    assert loaded == {"vtk": False, "honeybee": False, "dragonfly": False}
