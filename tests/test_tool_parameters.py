"""Tests for flat FastMCP parameter projection and aligned comfort/DataCollection tool contracts."""

from __future__ import annotations

import asyncio
import inspect
import json
from pathlib import Path
import shutil
from typing import Any

from fastmcp import Client, FastMCP
from ladybug.analysisperiod import AnalysisPeriod
from ladybug.datacollection import HourlyContinuousCollection
from ladybug.datatype.temperature import Temperature
from ladybug.header import Header
from ladybug_geometry.geometry3d import Face3D, Point3D
from pydantic import BaseModel, Field
import pytest

from garden.analysis_period import analysis_period_summary
from garden.comfort_schemas import ComfortCalculationArgs, DataCollectionAnalysisArgs
from garden.manifest import GardenManifest
from garden.visualize._schemas import ChartVisualizationArgs
from ladybug_tools_mcp.contracts import MutationResultModel
from ladybug_tools_mcp.parameters import register_flat_tool
from ladybug_tools_mcp.tools import visualize as visualization_tools
from ladybug_tools_mcp.tools import comfort as comfort_tools

REPO_ROOT = Path(__file__).resolve().parents[1]
CHICAGO_EPW = REPO_ROOT / "resources" / "ladybug" / "tests" / "assets" / "epw" / "chicago.epw"


def _init_garden(tmp_path: Path, name: str = "tool_params_garden") -> Path:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    GardenManifest.new(name).write(root)
    return root


def _copy_chicago_epw(garden_root: Path) -> Path:
    weather_dir = garden_root / "weather"
    weather_dir.mkdir(parents=True, exist_ok=True)
    dst = weather_dir / "chicago.epw"
    shutil.copy2(CHICAGO_EPW, dst)
    return dst


def _make_comfort_mcp() -> FastMCP:
    mcp = FastMCP(
        "test-comfort-parameters",
        on_duplicate="error",
        strict_input_validation=True,
        mask_error_details=False,
    )
    comfort_tools.register(mcp)
    return mcp


async def _call_json(client: Client, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    res = await client.call_tool(tool_name, arguments)
    return json.loads(res.content[0].text)


def test_projection_rejects_undocumented_fields_and_factories() -> None:
    class Undocumented(BaseModel):
        value: str

    class WithFactory(BaseModel):
        values: list[int] = Field(default_factory=list, description="Items.")

    def run(payload: dict[str, Any]) -> MutationResultModel:
        return MutationResultModel.model_validate(payload)

    for model in (Undocumented, WithFactory):
        with pytest.raises(ValueError, match="Sample.value"):
            register_flat_tool(FastMCP("test"), name="Sample", args_model=model, handler=run)


def test_comfort_and_data_collection_schemas_align_with_pydantic_models() -> None:
    """Registered MCP schemas align with ComfortCalculationArgs and DataCollectionAnalysisArgs with zero Any."""
    mcp = _make_comfort_mcp()
    visualization_tools.register(mcp)
    tools = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}

    expected = [
        ("LB_Chart_To_Visualization_Set", ChartVisualizationArgs, {"chart_type"}, 10577),
        ("LB_Calculate_Comfort", ComfortCalculationArgs, {"garden_root", "model"}, 14429),
        ("LB_Analyze_Data_Collection", DataCollectionAnalysisArgs, {"garden_root", "action"}, 7313),
    ]
    for tool_name, model_cls, required_fields, wave2_baseline in expected:
        tool = tools[tool_name]
        schema = tool.parameters
        props = schema["properties"]

        assert list(props) == list(model_cls.model_fields)
        assert set(schema.get("required") or ()) == required_fields
        assert schema.get("additionalProperties") is False

        # Every parameter must be documented and typed (no untyped Any schemas).
        for field_name, prop_schema in props.items():
            assert isinstance(prop_schema.get("description"), str) and prop_schema["description"].strip()
            has_type_constraint = any(
                key in prop_schema for key in ("type", "anyOf", "oneOf", "$ref", "enum")
            )
            assert has_type_constraint, f"{tool_name}.{field_name} has untyped schema: {prop_schema}"

        # Signature defaults match Pydantic model defaults.
        sig = inspect.signature(tool.fn)
        assert list(sig.parameters) == list(model_cls.model_fields)
        for field_name, finfo in model_cls.model_fields.items():
            param = sig.parameters[field_name]
            if finfo.is_required():
                assert param.default is inspect.Parameter.empty
            else:
                assert param.default == finfo.default
                if param.default is None:
                    assert "null" in props[field_name].get("type", []) or {"type": "null"} in props[field_name].get("anyOf", [])
                else:
                    assert props[field_name]["default"] == param.default

        # Both mutation and artifact responses have a structured result.
        out_props = (tool.output_schema or {}).get("properties", {})
        assert {"target", "summary_view", "report"}.issubset(out_props)

        # Compact reduction >= 40% and non-compact <= 20 KiB.
        compact_bytes = len(json.dumps(schema, separators=(",", ":")).encode("utf-8"))
        pretty_bytes = len(json.dumps(schema).encode("utf-8"))
        assert (1.0 - compact_bytes / wave2_baseline) >= 0.40
        assert pretty_bytes <= 20 * 1024

    # Key enums and numeric bounds surfaced in LB_Calculate_Comfort.
    c_props = tools["LB_Calculate_Comfort"].parameters["properties"]
    assert set(c_props["solarcal_type"]["enum"]) == {"outdoor", "indoor", "horizontal", "horizontal_ref"}
    assert set(c_props["local_discomfort_type"]["enum"]) == {"radiant_asymmetry_ppd", "ankle_draft_ppd"}
    assert set(c_props["heat_stress_index"]["enum"]) == {
        "wbgt",
        "hi",
        "humidex",
        "wc",
        "wc_temp",
        "wc_index",
        "at",
        "di",
    }
    assert c_props["max_clo"]["minimum"] == 0.0
    assert c_props["min_clo"]["minimum"] == 0.0
    assert c_props["solar_altitude"]["minimum"] == -90.0
    assert c_props["solar_altitude"]["maximum"] == 90.0
    assert c_props["direct_normal_solar"]["minimum"] == 0.0
    assert c_props["human_height"]["exclusiveMinimum"] == 0.0
    assert c_props["human_point_count"]["minimum"] == 1
    assert c_props["weather_target"]["type"] == ["object", "null"]
    assert c_props["model_target"]["type"] == ["object", "null"]
    assert c_props["barometric_pressure"]["type"] == ["object", "number", "null"]
    assert c_props["surface_temperatures"]["type"] == ["object", "array", "number", "null"]
    assert c_props["surface_temperatures"]["items"] == {"type": "number"}

    # Key enums and numeric bounds surfaced in LB_Analyze_Data_Collection.
    d_props = tools["LB_Analyze_Data_Collection"].parameters["properties"]
    assert "degree_days" in d_props["action"]["enum"]
    assert "HourlyContinuous" in d_props["collection_type"]["enum"]
    assert "hourly_continuous" in d_props["collection_type"]["enum"]
    assert "statement" in d_props["filter_type"]["anyOf"][0]["enum"]
    assert set(d_props["aggregation_method"]["enum"]) == {"average", "avg", "total", "percentile"}
    assert set(d_props["degree_day_type"]["enum"]) == {"heating", "cooling", "both"}
    assert d_props["histogram_bins"]["minimum"] == 1
    assert d_props["max_values"]["minimum"] == 1
    assert d_props["percentile_value"]["minimum"] == 0.0
    assert d_props["percentile_value"]["maximum"] == 100.0
    assert d_props["timestep"]["minimum"] == 1
    assert d_props["area"]["exclusiveMinimum"] == 0.0
    assert d_props["data_collection_target"]["type"] == ["object", "null"]
    assert d_props["data_collection_targets"]["type"] == ["array", "null"]


# ---------------------------------------------------------------------------
# End-to-end positive & negative strict MCP calls with a temporary Garden
# ---------------------------------------------------------------------------


def test_lb_calculate_comfort_positive_and_negative_strict_calls(tmp_path: Path) -> None:
    """LB_Calculate_Comfort accepts valid refs/shorthands/nested/numeric inputs and rejects invalid ones."""
    root = _init_garden(tmp_path, "comfort_e2e")
    epw_dst = _copy_chicago_epw(root)
    mcp = _make_comfort_mcp()

    canopy_shade = Face3D(
        [
            Point3D(-2.0, -2.0, 2.5),
            Point3D(6.0, -2.0, 2.5),
            Point3D(6.0, 6.0, 2.5),
            Point3D(-2.0, 6.0, 2.5),
        ]
    ).to_dict()
    inline_temp_dc = HourlyContinuousCollection(
        Header(Temperature(), "C", AnalysisPeriod(st_month=1, st_day=1, st_hour=0, end_month=1, end_day=1, end_hour=23)),
        [22.0] * 24,
    ).to_dict()

    async def _run() -> None:
        tools = {tool.name: tool for tool in await mcp.list_tools()}
        async with Client(mcp) as client:
            # 1. Scalar indoor_solar_mrt with int numeric inputs + explicit None optionals.
            scalar_res = await _call_json(
                client,
                "LB_Calculate_Comfort",
                {
                    "garden_root": str(root),
                    "model": "indoor_solar_mrt",
                    "solar_altitude": 45,
                    "direct_normal_solar": 600,
                    "diffuse_horizontal_solar": 120,
                    "longwave_mrt": 22,
                    "window_transmittance": 0.5,
                    "weather_target": None,
                    "identifier": None,
                },
            )
            assert scalar_res["mrt"] > 22.0

            # 2. local_discomfort with both int and str asymmetry_type.
            ld_int = await _call_json(
                client,
                "LB_Calculate_Comfort",
                {
                    "garden_root": str(root),
                    "model": "local_discomfort",
                    "local_discomfort_type": "radiant_asymmetry_ppd",
                    "radiant_temperature_difference": 8,
                    "asymmetry_type": 0,
                },
            )
            ld_str = await _call_json(
                client,
                "LB_Calculate_Comfort",
                {
                    "garden_root": str(root),
                    "model": "local_discomfort",
                    "local_discomfort_type": "radiant_asymmetry_ppd",
                    "radiant_temperature_difference": 8.0,
                    "asymmetry_type": "warm_ceiling",
                },
            )
            assert ld_int["summary_view"]["ppd"] == pytest.approx(ld_str["summary_view"]["ppd"])

            # 3. clo_schiavon with inline DataCollection dict and scalar int.
            clo_inline = await _call_json(
                client,
                "LB_Calculate_Comfort",
                {
                    "garden_root": str(root),
                    "model": "clo_schiavon",
                    "outdoor_temperature": inline_temp_dc,
                    "identifier": "clo_inline",
                },
            )
            assert clo_inline["target"]["target_type"] == "ladybug_data_collection"

            clo_scalar = await _call_json(
                client,
                "LB_Calculate_Comfort",
                {
                    "garden_root": str(root),
                    "model": "clo_schiavon",
                    "outdoor_temperature": 5,
                    "identifier": "clo_scalar_int",
                },
            )
            assert 0.45 <= clo_scalar["summary_view"]["clo_value"] <= 1.05

            # 4. DataCollection targets + scalar barometric_pressure + air_speed float.
            dbt = await _call_json(
                client,
                "LB_Analyze_Data_Collection",
                {
                    "garden_root": str(root),
                    "action": "create",
                    "values": [21.0] * 24,
                    "data_type": "DryBulbTemperature",
                    "unit": "C",
                    "analysis_period": {"st_month": 1, "st_day": 1, "st_hour": 0, "end_month": 1, "end_day": 1, "end_hour": 23},
                    "identifier": "dbt_24",
                },
            )
            rh = await _call_json(
                client,
                "LB_Analyze_Data_Collection",
                {
                    "garden_root": str(root),
                    "action": "create",
                    "values": [50.0] * 24,
                    "data_type": "RelativeHumidity",
                    "unit": "%",
                    "analysis_period": {"st_month": 1, "st_day": 1, "st_hour": 0, "end_month": 1, "end_day": 1, "end_hour": 23},
                    "identifier": "rh_24",
                },
            )
            pet_res = await _call_json(
                client,
                "LB_Calculate_Comfort",
                {
                    "garden_root": str(root),
                    "model": "pet",
                    "air_temperature_target": dbt["target"],
                    "relative_humidity_target": rh["target"],
                    "air_speed": 0.2,
                    "barometric_pressure": 101325,
                    "identifier": "pet_24",
                },
            )
            assert pet_res["target"]["target_type"] == "ladybug_data_collection"

            # 5. EPW shortcut with Point3D dict human_position + passive_strategy dict shorthand.
            in_pt_dict = await _call_json(
                client,
                "LB_Calculate_Comfort",
                {
                    "garden_root": str(root),
                    "model": "indoor_solar_mrt",
                    "epw_path": str(epw_dst),
                    "human_position": Point3D(2.0, 2.0, 0.0).to_dict(),
                    "context_geometry": [canopy_shade],
                    "identifier": "in_mrt_pt_dict",
                },
            )
            assert "human_to_sky" in in_pt_dict["summary_view"]

            ps_dict_strat = await _call_json(
                client,
                "LB_Calculate_Comfort",
                {
                    "garden_root": str(root),
                    "model": "passive_strategy",
                    "air_temperature_target": dbt["target"],
                    "relative_humidity_target": rh["target"],
                    "air_speed": [0.1, 0.2] * 12,
                    "clo_value": [0.7, 0.8] * 12,
                    "strategies": {"fan_use": True, "internal_heat": True},
                    "identifier": "ps_dict_strat",
                },
            )
            assert ps_dict_strat["summary_view"]["comfort_model"] == "PassiveStrategy"

            # 6. Direct Python tool.fn call preserves defaults and return model.
            direct_res = tools["LB_Calculate_Comfort"].fn(
                garden_root=str(root),
                model="clo_schiavon",
                outdoor_temperature=10.0,
            )
            assert 0.45 <= direct_res["summary_view"]["clo_value"] <= 1.05

            # 7. Negative strict validation cases rejected by FastMCP with field-specific errors.
            negative_cases: list[tuple[dict[str, Any], str]] = [
                ({"garden_root": str(root), "model": "not_a_model"}, "model"),
                ({"garden_root": str(root), "model": "solarcal", "solarcal_type": "invalid"}, "solarcal_type"),
                ({"garden_root": str(root), "model": "local_discomfort", "local_discomfort_type": "invalid"}, "local_discomfort_type"),
                ({"garden_root": str(root), "model": "heat_stress", "heat_stress_index": "invalid"}, "heat_stress_index"),
                ({"garden_root": str(root), "model": "clo_schiavon", "max_clo": -0.1}, "max_clo"),
                ({"garden_root": str(root), "model": "clo_schiavon", "min_clo": -1.0}, "min_clo"),
                ({"garden_root": str(root), "model": "indoor_solar_mrt", "solar_altitude": 95.0}, "solar_altitude"),
                ({"garden_root": str(root), "model": "indoor_solar_mrt", "solar_altitude": -91.0}, "solar_altitude"),
                ({"garden_root": str(root), "model": "indoor_solar_mrt", "direct_normal_solar": -10.0}, "direct_normal_solar"),
                ({"garden_root": str(root), "model": "indoor_solar_mrt", "diffuse_horizontal_solar": -1.0}, "diffuse_horizontal_solar"),
                ({"garden_root": str(root), "model": "outdoor_solar_mrt", "horizontal_infrared": -1.0}, "horizontal_infrared"),
                ({"garden_root": str(root), "model": "indoor_solar_mrt", "human_height": 0.0}, "human_height"),
                ({"garden_root": str(root), "model": "indoor_solar_mrt", "human_point_count": 0}, "human_point_count"),
                ({"garden_root": str(root), "model": "pmv", "air_speed": True}, "air_speed"),
                ({"garden_root": str(root), "model": "pmv", "air_speed": "fast"}, "air_speed"),
                ({"garden_root": str(root), "model": "solarcal", "surface_temperatures": [True]}, "surface_temperatures"),
                ({"garden_root": str(root), "model": "pet", "barometric_pressure": [101325.0]}, "barometric_pressure"),
                ({"garden_root": str(root), "model": "pmv", "weather_target": "chicago.epw"}, "weather_target"),
                ({"garden_root": str(root), "model": "pmv", "weather_target": {"garden_id": 123}}, "weather_target"),
                ({"garden_root": str(root), "model": "pmv", "air_temperature_target": 22.0}, "air_temperature_target"),
                ({"garden_root": str(root), "model": "local_discomfort", "asymmetry_type": True}, "asymmetry_type"),
                ({"garden_root": str(root), "model": "local_discomfort", "asymmetry_type": 1.5}, "asymmetry_type"),
                ({"garden_root": str(root), "model": "indoor_solar_mrt", "human_position": "origin"}, "human_position"),
                ({"garden_root": str(root), "model": "pmv", "unknown_extra_param": 1}, "unknown_extra_param"),
            ]
            for bad_args, expected_field in negative_cases:
                with pytest.raises(Exception, match=expected_field):
                    await client.call_tool("LB_Calculate_Comfort", bad_args)

    asyncio.run(_run())


def test_lb_analyze_data_collection_positive_and_negative_strict_calls(tmp_path: Path) -> None:
    """LB_Analyze_Data_Collection accepts valid shorthands/nested/refs/numeric inputs and rejects invalid ones."""
    root = _init_garden(tmp_path, "dc_e2e")
    mcp = _make_comfort_mcp()
    ap_24 = AnalysisPeriod(st_month=1, st_day=1, st_hour=0, end_month=1, end_day=1, end_hour=23)
    nested_ap = analysis_period_summary(ap_24)

    async def _run() -> None:
        tools = {tool.name: tool for tool in await mcp.list_tools()}
        async with Client(mcp) as client:
            # 1. Create with mixed int/float values, nested AnalysisPeriod summary, and lowercase collection_type alias.
            created = await _call_json(
                client,
                "LB_Analyze_Data_Collection",
                {
                    "garden_root": str(root),
                    "action": "create",
                    "values": [10, 12.5, 15, 18.0, 20, 22.5] * 4,
                    "collection_type": "hourly_continuous",
                    "data_type": "Temperature",
                    "unit": "C",
                    "analysis_period": nested_ap,
                    "identifier": "temp_nested_ap",
                    "return_data_collection": True,
                },
            )
            dc_target = created["target"]
            dc_inline = created["data_collection"]
            assert created["summary_view"]["value_count"] == 24

            # 2. Create discontinuous collection with string and dict datetimes.
            disc = await _call_json(
                client,
                "LB_Analyze_Data_Collection",
                {
                    "garden_root": str(root),
                    "action": "create",
                    "values": [19, 21.5],
                    "collection_type": "HourlyDiscontinuous",
                    "data_type": "Temperature",
                    "unit": "C",
                    "datetimes": ["01 Jan 10:00", {"month": 1, "day": 1, "hour": 11, "minute": 0}],
                    "identifier": "disc_dc",
                },
            )
            assert disc["summary_view"]["value_count"] == 2

            # 3. Inspect with DataCollectionTargetRef + explicit None optional fields.
            insp = await _call_json(
                client,
                "LB_Analyze_Data_Collection",
                {
                    "garden_root": str(root),
                    "action": "inspect",
                    "data_collection_target": dc_target,
                    "percentiles": [10, 50, 90],
                    "histogram_bins": 4,
                    "data_collection": None,
                    "identifier": None,
                },
            )
            assert len(insp["summary_view"]["histogram"]) == 4

            # 4. Filter with shorthand analysis_period string and mixed bool/int pattern mask.
            flt_ap = await _call_json(
                client,
                "LB_Analyze_Data_Collection",
                {
                    "garden_root": str(root),
                    "action": "filter",
                    "filter_type": "analysis_period",
                    "data_collection_target": dc_target,
                    "analysis_period": "1/1 to 1/1 between 0 and 11 @1",
                    "identifier": "half_day",
                },
            )
            assert flt_ap["summary_view"]["value_count"] == 12

            flt_pat = await _call_json(
                client,
                "LB_Analyze_Data_Collection",
                {
                    "garden_root": str(root),
                    "action": "filter",
                    "filter_type": "pattern",
                    "data_collection_target": dc_target,
                    "pattern": [True, False, 1, 0] * 6,
                    "identifier": "masked",
                },
            )
            assert flt_pat["summary_view"]["value_count"] == 12

            # 5. Math with int scalar and inline DataCollection operand.
            math_res = await _call_json(
                client,
                "LB_Analyze_Data_Collection",
                {
                    "garden_root": str(root),
                    "action": "math",
                    "operation": "+",
                    "data_collection": dc_inline,
                    "scalar": 2,
                    "identifier": "plus_two",
                },
            )
            assert math_res["summary_view"]["min"] == pytest.approx(12.0)

            # 6. Direct Python tool.fn call works cleanly.
            direct = tools["LB_Analyze_Data_Collection"].fn(
                garden_root=str(root),
                action="inspect",
                data_collection_target=dc_target,
            )
            assert direct["summary_view"]["value_count"] == 24

            # 7. Negative strict validation cases rejected by FastMCP with field-specific errors.
            negative_cases: list[tuple[dict[str, Any], str]] = [
                ({"garden_root": str(root), "action": "unknown_action"}, "action"),
                ({"garden_root": str(root), "action": "create", "values": [1.0], "collection_type": "Weekly"}, "collection_type"),
                ({"garden_root": str(root), "action": "filter", "filter_type": "regex"}, "filter_type"),
                ({"garden_root": str(root), "action": "aggregate", "aggregation_method": "median"}, "aggregation_method"),
                ({"garden_root": str(root), "action": "degree_days", "degree_day_type": "spring"}, "degree_day_type"),
                ({"garden_root": str(root), "action": "inspect", "data_collection_target": dc_target, "histogram_bins": 0}, "histogram_bins"),
                ({"garden_root": str(root), "action": "inspect", "data_collection_target": dc_target, "max_values": 0}, "max_values"),
                ({"garden_root": str(root), "action": "aggregate", "data_collection_target": dc_target, "percentile_value": 105.0}, "percentile_value"),
                ({"garden_root": str(root), "action": "aggregate", "data_collection_target": dc_target, "percentile_value": -1.0}, "percentile_value"),
                ({"garden_root": str(root), "action": "aggregate", "data_collection_target": dc_target, "timestep": 0}, "timestep"),
                ({"garden_root": str(root), "action": "aggregate", "data_collection_target": dc_target, "area": 0.0}, "area"),
                ({"garden_root": str(root), "action": "aggregate", "data_collection_target": dc_target, "area": -2.0}, "area"),
                ({"garden_root": str(root), "action": "inspect", "data_collection_target": "not_a_dict"}, "data_collection_target"),
                ({"garden_root": str(root), "action": "inspect", "data_collection_target": {"garden_id": 123}}, "data_collection_target"),
                ({"garden_root": str(root), "action": "filter", "data_collection_targets": ["bad"]}, "data_collection_targets"),
                ({"garden_root": str(root), "action": "create", "values": [True, False]}, "values"),
                ({"garden_root": str(root), "action": "math", "data_collection_target": dc_target, "operation": "+", "scalar": "2.5"}, "scalar"),
                ({"garden_root": str(root), "action": "filter", "data_collection_target": dc_target, "pattern": ["yes"]}, "pattern"),
                ({"garden_root": str(root), "action": "inspect", "data_collection_target": dc_target, "unknown_extra_param": 1}, "unknown_extra_param"),
            ]
            for bad_args, expected_field in negative_cases:
                with pytest.raises(Exception, match=expected_field):
                    await client.call_tool("LB_Analyze_Data_Collection", bad_args)

    asyncio.run(_run())


def test_df_apply_properties_flat_schema_alignment_and_validation() -> None:
    """DF_Apply_Properties projects DragonflyApplyPropertiesInput cleanly via register_flat_tool."""
    from garden.dragonfly_core._schemas import DragonflyApplyPropertiesInput
    from ladybug_tools_mcp.tools import dragonfly_core as df_tools

    mcp = FastMCP("test-df-apply", on_duplicate="error", strict_input_validation=True)
    df_tools.register(mcp)
    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    tool = tools["DF_Apply_Properties"]
    schema = tool.parameters
    props = schema["properties"]

    assert list(props) == list(df_tools.DFApplyPropertiesArgs.model_fields)
    assert len(props) == 85
    assert set(schema.get("required") or ()) == {"garden_root", "property_domain"}
    assert schema.get("additionalProperties") is False

    compact_bytes = len(json.dumps(schema, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    assert compact_bytes <= 8000, f"DF_Apply_Properties compact schema too large: {compact_bytes}"

    # All 61 fields from DragonflyApplyPropertiesInput must expose concrete JSON Schema types/constraints.
    for fname in DragonflyApplyPropertiesInput.model_fields:
        pschema = props[fname]
        assert isinstance(pschema.get("description"), str) and pschema["description"].strip()
        assert any(k in pschema for k in ("type", "anyOf", "oneOf", "$ref", "enum")), (
            f"DF_Apply_Properties.{fname} missing type constraint: {pschema}"
        )

    assert props["person_count"]["minimum"] == 0.0
    assert props["window_ratio"]["minimum"] == 0.0
    assert props["window_ratio"]["maximum"] == 1.0
    assert props["grid_dimension"]["exclusiveMinimum"] == 0.0
    assert props["tolerance"]["exclusiveMinimum"] == 0.0
    assert set(props["host_type"]["anyOf"][0]["enum"]) == {"room2d", "story", "building", "context_shade", "model"}
    assert set(props["grid_parameter_type"]["anyOf"][0]["enum"]) == {
        "room_grid",
        "room_radial_grid",
        "exterior_face_grid",
        "exterior_aperture_grid",
    }

    async def _check_negative() -> None:
        async with Client(mcp) as client:
            for bad_args, field_name in (
                ({"garden_root": "/tmp/x", "property_domain": "energy", "person_count": -1}, "person_count"),
                ({"garden_root": "/tmp/x", "property_domain": "window", "window_ratio": 1.5}, "window_ratio"),
                ({"garden_root": "/tmp/x", "property_domain": "radiance", "grid_parameter_type": "bogus"}, "grid_parameter_type"),
                ({"garden_root": "/tmp/x", "property_domain": "wall", "tolerance": 0.0}, "tolerance"),
            ):
                with pytest.raises(Exception, match=field_name):
                    await client.call_tool("DF_Apply_Properties", bad_args)

    asyncio.run(_check_negative())


def test_sql_chart_html_delegates_without_dropping_optional_params(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SQL hourly_plot and monthly_chart HTML exports delegate to unified DataCollection builders with all options."""
    root = _init_garden(tmp_path, "sql_chart_delegate")
    sample_dc = HourlyContinuousCollection(
        Header(Temperature(), "C", AnalysisPeriod(st_month=1, st_day=1, st_hour=0, end_month=1, end_day=1, end_hour=23)),
        [20.0 + (i % 5) for i in range(24)],
    ).to_dict()
    prov_hourly = {
        "run_id": "run_sql_1",
        "run_target": {"target_type": "energy_run", "id": "run_sql_1"},
        "sql_path": "runs/energy/run_sql_1/eplusout.sql",
        "output_name": "Zone Operative Temperature",
        "collection_index": 0,
    }
    prov_monthly = {
        "run_id": "run_sql_1",
        "run_target": {"target_type": "energy_run", "id": "run_sql_1"},
        "sql_path": "runs/energy/run_sql_1/eplusout.sql",
        "sql_series": [{"output_name": "Zone Operative Temperature", "label": "OpTemp"}],
    }
    captured: list[tuple[str, dict[str, Any]]] = []

    monkeypatch.setattr(
        visualization_tools,
        "_extract_energy_hourly_collection",
        lambda **kwargs: (sample_dc, prov_hourly),
    )
    monkeypatch.setattr(
        visualization_tools,
        "_extract_energy_monthly_series",
        lambda **kwargs: ([{"data_collection": sample_dc, "label": "OpTemp"}], prov_monthly),
    )

    import garden.visualize.datacollection as dc_viz

    def _fake_hourly_html(**kwargs: Any) -> dict[str, Any]:
        captured.append(("hourly", kwargs))
        return {"summary_view": {"ok": True}, "report": {"status": "ok", "message": "ok"}}

    def _fake_monthly_html(**kwargs: Any) -> dict[str, Any]:
        captured.append(("monthly", kwargs))
        return {"summary_view": {"ok": True}, "report": {"status": "ok", "message": "ok"}}

    monkeypatch.setattr(dc_viz, "data_collection_hourly_plot_to_html", _fake_hourly_html)
    monkeypatch.setattr(dc_viz, "data_collection_monthly_chart_to_html", _fake_monthly_html)

    mcp = FastMCP("test-sql-viz", strict_input_validation=True)
    visualization_tools.register(mcp)

    async def _run() -> None:
        async with Client(mcp) as client:
            h_res = await _call_json(
                client,
                "LB_Chart_To_Visualization_Set",
                {
                    "garden_root": str(root),
                    "chart_type": "hourly_plot",
                    "export_format": "html",
                    "run_id": "run_sql_1",
                    "output_name": "Zone Operative Temperature",
                    "z_dim": 2.5,
                    "reverse_y": True,
                    "custom_hours": [0, 6, 12, 18, 24],
                },
            )
            assert h_res["run_target"]["id"] == "run_sql_1"
            assert h_res["summary_view"]["sql_path"] == "runs/energy/run_sql_1/eplusout.sql"

            m_res = await _call_json(
                client,
                "LB_Chart_To_Visualization_Set",
                {
                    "garden_root": str(root),
                    "chart_type": "monthly_chart",
                    "export_format": "html",
                    "run_id": "run_sql_1",
                    "series": [{"output_name": "Zone Operative Temperature", "label": "OpTemp"}],
                    "y_axis_min": 10.0,
                    "y_axis_max": 35.0,
                },
            )
            assert m_res["run_target"]["id"] == "run_sql_1"
            assert m_res["summary_view"]["sql_path"] == "runs/energy/run_sql_1/eplusout.sql"

    asyncio.run(_run())
    assert captured[0][0] == "hourly"
    assert captured[0][1]["z_dim"] == 2.5
    assert captured[0][1]["reverse_y"] is True
    assert captured[0][1]["custom_hours"] == [0, 6, 12, 18, 24]
    assert captured[0][1]["output_subdir"] == "artifacts/energy/results/html"
    assert captured[1][0] == "monthly"
    assert captured[1][1]["y_axis_min"] == 10.0
    assert captured[1][1]["y_axis_max"] == 35.0
    assert captured[1][1]["output_subdir"] == "artifacts/energy/results/html"


def test_new_garden_alignment_actions_wired_in_mcp_schemas() -> None:
    """Newly aligned solar/climate/radiance actions and parameters are exposed in MCP schemas."""
    from ladybug_tools_mcp.tools import radiance as radiance_tools

    mcp = FastMCP("test-alignment-wiring", strict_input_validation=True)
    comfort_tools.register(mcp)
    visualization_tools.register(mcp)
    radiance_tools.register(mcp)
    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}

    cc_props = tools["LB_Climate_Calc"].parameters["properties"]
    assert "directional_irradiance" in cc_props["action"]["enum"]
    for p in ("wea_path", "altitude", "azimuth", "ground_reflectance", "isotropic"):
        assert p in cc_props

    sg_props = tools["LB_Run_Solar_Geometry_Study"].parameters["properties"]
    assert "radiation_batch" in sg_props["study_type"]["enum"]
    assert "sky_specs" in sg_props

    rr_props = tools["RAD_Read_Results"].parameters["properties"]
    assert "annual_sensor_timeseries" in rr_props["result_kind"]["enum"]
    assert "annual_statistics" in rr_props["result_kind"]["enum"]
    for p in ("axis", "hoy", "save_data_collections", "sensor_index"):
        assert p in rr_props
