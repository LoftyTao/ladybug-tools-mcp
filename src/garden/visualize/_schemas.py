"""Pydantic validation schemas and input normalizers for visualization chart tools."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from garden.comfort_schemas import _coerce_point_input, _coerce_target
from garden.contracts import (
    DataCollectionTargetRef,
    RunTargetRef,
    dump_input,
)

ChartType = Literal[
    "hourly_plot",
    "monthly_chart",
    "psychrometric_chart",
    "adaptive_chart",
    "windrose",
]
ChartExportFormat = Literal["visualization_set", "html"]
MonthlyChartTimeInterval = Literal[
    "as_is",
    "hourly",
    "daily",
    "monthly",
    "monthly_per_hour",
    "total_daily",
    "total_monthly",
    "total_monthly_per_hour",
]


def _coerce_axis_bounds(value: Any, field_name: str) -> list[float | None] | float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be a number or list of numbers/null.")
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, list):
        out: list[float | None] = []
        for idx, item in enumerate(value):
            if item is None:
                out.append(None)
            elif isinstance(item, bool) or not isinstance(item, (int, float)):
                raise ValueError(f"{field_name}[{idx}] must be a number or null.")
            else:
                out.append(float(item))
        return out
    raise ValueError(f"{field_name} must be a number, list of numbers/null, or null.")


class ChartVisualizationArgs(BaseModel):
    """Validated top-level arguments for ``LB_Chart_To_Visualization_Set``."""

    model_config = ConfigDict(extra="forbid")

    chart_type: ChartType = Field(description="Chart type.")
    export_format: ChartExportFormat = Field('visualization_set', description="Output format.")
    garden_root: str | None = Field(None, description="Garden root path.")
    legend_parameter: dict[str, Any] | None = Field(None, description="LegendParameters overrides dict.")
    x_dim: float | None = Field(None, gt=0, description="Model X dimension.")
    y_dim: float | None = Field(None, gt=0, description="Model Y dimension.")
    width: int | None = Field(None, ge=1, description="Width px (see LB_Export_Visualization_Set).")
    height: int | None = Field(None, ge=1, description="Height px (see LB_Export_Visualization_Set).")
    name: str | None = Field(None, description="Output name.")
    output_subdir: str | None = Field(None, description="HTML subdir.")
    return_visualization_set: bool = Field(True, description="Return VisualizationSet JSON (False recommended).")
    energy_run_target: dict[str, Any] | None = Field(None, description="SQL run target.")
    run_id: str | None = Field(None, description="SQL run_id.")
    output_name: str | None = Field(None, description="SQL output.")
    collection_index: int = Field(0, ge=0, description="SQL index.")
    run_period_index: int | None = Field(None, ge=0, description="Run period idx.")
    data_collection: dict[str, Any] | None = Field(None, description="DataCollection dict.")
    data_collection_target: dict[str, Any] | None = Field(None, description="DataCollection target.")
    series: list[dict[str, Any]] | None = Field(None, description="Series list.")
    time_interval: MonthlyChartTimeInterval = Field('as_is', description="as_is, hourly, daily, monthly, total_*.")
    chart_title: str | None = Field(None, description="Chart title.")
    y_axis_title: str | None = Field(None, description="Y-axis label.")
    stack: bool = Field(False, description="Stack series.")
    percentile: float = Field(34, ge=0, le=100, description="Percentile 0-100.")
    time_marks: bool = Field(False, description="Hour marks.")
    temperature_target: dict[str, Any] | None = Field(None, description="Air temp target.")
    relative_humidity_target: dict[str, Any] | None = Field(None, description="RH % target.")
    strategy_layers: list[dict[str, Any]] | None = Field(None, description="Overlay specs.")
    average_pressure: float = Field(101325, gt=0, description="Pressure Pa.")
    base_point: dict[str, Any] | list[float] | None = Field(None, description="Origin point.")
    min_temperature: float = Field(-20, description="Min temp C.")
    max_temperature: float = Field(50, description="Max temp C.")
    max_humidity_ratio: float = Field(0.03, gt=0, description="Max hum ratio.")
    use_ip: bool = Field(False, description="IP units.")
    z: float = Field(0, description="Z elevation.")
    plot_wet_bulb: bool = Field(False, description="Wet-bulb lines.")
    direction_data_collection: dict[str, Any] | None = Field(None, description="Wind dir dict.")
    direction_data_collection_target: dict[str, Any] | None = Field(None, description="Wind dir target.")
    analysis_data_collection: dict[str, Any] | None = Field(None, description="Petal dict.")
    analysis_data_collection_target: dict[str, Any] | None = Field(None, description="Petal target.")
    direction_count: int = Field(36, ge=3, description="Bins >=3.")
    calm_threshold: float = Field(1e-10, ge=0, description="Calm thresh.")
    analysis_period: dict[str, Any] | str | None = Field(None, description="AnalysisPeriod.")
    north: float = Field(0.0, description="North deg.")
    show_zeros: bool = Field(False, description="Show zeros.")
    frequency_labels: bool = Field(True, description="Freq rings.")
    z_dim: float = Field(0.0, description="3D Z scale.")
    reverse_y: bool = Field(False, description="Reverse Y.")
    custom_hours: list[int] | None = Field(None, description="Custom hours.")
    y_axis_min: list[float | None] | float | None = Field(None, description="Lower Y bound.")
    y_axis_max: list[float | None] | float | None = Field(None, description="Upper Y bound.")
    comfort_polygon: dict[str, Any] | None = Field(None, description="Polygon dict.")
    include_passive_strategies: bool = Field(True, description="Passive polygons.")
    passive_strategy_parameters: dict[str, Any] | None = Field(None, description="Strategy params.")
    passive_strategies: list[str] | None = Field(None, description="Strategy names.")
    incident_irradiance_target: dict[str, Any] | None = Field(None, description="Irradiance target.")
    outdoor_temperature_target: dict[str, Any] | None = Field(None, description="Outdoor target.")
    operative_temperature_target: dict[str, Any] | None = Field(None, description="Operative target.")
    air_temperature_target: dict[str, Any] | None = Field(None, description="Air temp target.")
    mean_radiant_temperature_target: dict[str, Any] | None = Field(None, description="MRT target.")
    air_speed_target: dict[str, Any] | None = Field(None, description="Air speed target.")
    wind_speed_target: dict[str, Any] | None = Field(None, description="Wind speed target.")
    comfort_parameter: dict[str, Any] | None = Field(None, description="PMV/AdaptiveParameter dict.")
    min_prevailing: float = Field(10, description="Min prevailing C.")
    max_prevailing: float = Field(33, description="Max prevailing C.")
    min_operative: float = Field(14, description="Min operative C.")
    max_operative: float = Field(40, description="Max operative C.")


def normalize_chart_inputs(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``LB_Chart_To_Visualization_Set`` arguments."""
    cleaned = dict(kwargs)
    cleaned["energy_run_target"] = _coerce_target(
        cleaned.get("energy_run_target"), RunTargetRef, "energy_run_target"
    )
    for field_name in (
        "data_collection_target",
        "temperature_target",
        "relative_humidity_target",
        "direction_data_collection_target",
        "analysis_data_collection_target",
        "incident_irradiance_target",
        "outdoor_temperature_target",
        "operative_temperature_target",
        "air_temperature_target",
        "mean_radiant_temperature_target",
        "air_speed_target",
        "wind_speed_target",
    ):
        cleaned[field_name] = _coerce_target(
            cleaned.get(field_name), DataCollectionTargetRef, field_name
        )

    for field_name in (
        "legend_parameter",
        "data_collection",
        "series",
        "strategy_layers",
        "direction_data_collection",
        "analysis_data_collection",
        "analysis_period",
        "comfort_polygon",
        "passive_strategy_parameters",
        "comfort_parameter",
    ):
        cleaned[field_name] = dump_input(cleaned.get(field_name))

    cleaned["base_point"] = _coerce_point_input(cleaned.get("base_point"), "base_point")
    cleaned["y_axis_min"] = _coerce_axis_bounds(cleaned.get("y_axis_min"), "y_axis_min")
    cleaned["y_axis_max"] = _coerce_axis_bounds(cleaned.get("y_axis_max"), "y_axis_max")

    try:
        validated = ChartVisualizationArgs.model_validate(cleaned)
    except ValidationError as exc:
        raise ValueError(f"Invalid LB_Chart_To_Visualization_Set parameters: {exc}") from exc
    return validated.model_dump()


__all__ = [
    "ChartExportFormat",
    "ChartType",
    "ChartVisualizationArgs",
    "MonthlyChartTimeInterval",
    "normalize_chart_inputs",
]
