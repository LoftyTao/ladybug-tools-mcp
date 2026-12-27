"""Pydantic validation schemas and input normalizers for comfort and DataCollection tools."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from garden.contracts import (
    BuildingModelTargetRef,
    DataCollectionTargetRef,
    WeatherTargetRef,
    dump_input,
)

ComfortModelName = Literal[
    "pmv",
    "adaptive",
    "utci",
    "pet",
    "solarcal",
    "passive_strategy",
    "indoor_solar_mrt",
    "outdoor_solar_mrt",
    "prevailing_temperature",
    "clo_schiavon",
    "local_discomfort",
    "heat_stress",
]

SolarCalVariant = Literal["outdoor", "indoor", "horizontal", "horizontal_ref"]
LocalDiscomfortVariant = Literal["radiant_asymmetry_ppd", "ankle_draft_ppd"]
HeatStressVariant = Literal["wbgt", "hi", "humidex", "wc", "wc_temp", "wc_index", "at", "di"]

DataCollectionAction = Literal[
    "import",
    "create",
    "inspect",
    "filter",
    "aggregate",
    "math",
    "degree_days",
]

DataCollectionType = Literal[
    "HourlyContinuous",
    "HourlyDiscontinuous",
    "Daily",
    "Monthly",
    "MonthlyPerHour",
    "hourly",
    "hourly_continuous",
    "hourlycontinuous",
    "hourly_discontinuous",
    "hourlydiscontinuous",
    "daily",
    "monthly",
    "monthly_per_hour",
    "monthlyperhour",
]

FilterType = Literal[
    "analysis_period",
    "hoys",
    "range",
    "conditional_statement",
    "pattern",
    "statement",
]

AggregationMethod = Literal["average", "avg", "total", "percentile"]
DegreeDayType = Literal["heating", "cooling", "both"]


def _coerce_target(value: Any, ref_cls: type[BaseModel], field_name: str) -> dict[str, Any] | None:
    if value is None:
        return None
    dumped = dump_input(value)
    if not isinstance(dumped, dict):
        raise ValueError(f"{field_name} must be a target dictionary.")
    try:
        return ref_cls.model_validate(dumped).model_dump(exclude_none=True)
    except ValidationError as exc:
        raise ValueError(f"Invalid {field_name}: {exc}") from exc


def _coerce_target_list(
    value: Any, ref_cls: type[BaseModel], field_name: str
) -> list[dict[str, Any]] | None:
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError(f"{field_name} must be a list of target dictionaries.")
    return [_coerce_target(item, ref_cls, f"{field_name}[{idx}]") or {} for idx, item in enumerate(value)]


def _coerce_dc_or_numeric(value: Any, field_name: str, *, allow_list: bool = True) -> Any:
    if value is None:
        return None
    dumped = dump_input(value)
    if isinstance(dumped, bool):
        raise ValueError(f"{field_name} must be a number{', list,' if allow_list else ''} or DataCollection target.")
    if isinstance(dumped, (int, float)):
        return dumped
    if allow_list and isinstance(dumped, list):
        for idx, item in enumerate(dumped):
            if isinstance(item, bool) or not isinstance(item, (int, float)):
                raise ValueError(f"{field_name}[{idx}] must be numeric.")
        return dumped
    if isinstance(dumped, dict):
        if "values" in dumped and "header" in dumped:
            return dumped
        return _coerce_target(dumped, DataCollectionTargetRef, field_name)
    raise ValueError(
        f"{field_name} must be a DataCollection target dict"
        f"{', list of numbers,' if allow_list else ''} or number."
    )


def _coerce_point_input(value: Any, field_name: str) -> dict[str, Any] | list[float] | None:
    if value is None:
        return None
    dumped = dump_input(value)
    if isinstance(dumped, dict):
        return dumped
    if isinstance(dumped, list) and all(
        not isinstance(v, bool) and isinstance(v, (int, float)) for v in dumped
    ):
        return [float(v) for v in dumped]
    raise ValueError(f"{field_name} must be a [x, y, z] list or Point3D dict.")


NumericSeries = dict[str, Any] | list[float] | float


class ComfortCalculationArgs(BaseModel):
    """Validated top-level arguments for ``LB_Calculate_Comfort``."""

    model_config = ConfigDict(extra="forbid")

    garden_root: str = Field(description="Garden root directory.")
    model: ComfortModelName = Field(description="Thermal comfort model.")
    weather_target: dict[str, Any] | None = Field(None, description="EPW weather target shortcut.")
    epw_path: str | None = Field(None, description="EPW path shortcut.")
    include_wind: bool = Field(True, description="Include EPW wind speed.")
    include_sun: bool = Field(True, description="Include SolarCal MRT.")
    location: dict[str, Any] | None = Field(None, description="Location dict (SolarCal).")
    solarcal_type: SolarCalVariant = Field('outdoor', description="outdoor, indoor, horizontal, horizontal_ref.")
    direct_normal_solar_target: dict[str, Any] | None = Field(None, description="Direct normal solar target (W/m2).")
    diffuse_horizontal_solar_target: dict[str, Any] | None = Field(None, description="Diffuse horizontal solar target (W/m2).")
    direct_horizontal_solar_target: dict[str, Any] | None = Field(None, description="Direct horizontal solar target (W/m2).")
    reflected_horizontal_solar_target: dict[str, Any] | None = Field(None, description="Reflected horizontal solar target (W/m2).")
    horizontal_infrared_target: dict[str, Any] | None = Field(None, description="Horizontal IR target (W/m2).")
    surface_temperatures: NumericSeries | None = Field(None, description="Surface temp C.")
    longwave_mrt: NumericSeries | None = Field(None, description="Longwave MRT C.")
    fraction_body_exposed: NumericSeries | None = Field(None, description="Exposed fraction 0-1.")
    sky_exposure: NumericSeries | None = Field(None, description="Sky view 0-1.")
    floor_reflectance: NumericSeries | None = Field(None, description="Floor reflectance 0-1.")
    window_transmittance: NumericSeries | None = Field(None, description="Window transmittance 0-1.")
    avg_month: bool = Field(True, description="Monthly running-mean flag.")
    outdoor_temperature: NumericSeries | None = Field(None, description="Outdoor temp C.")
    max_clo: float = Field(1.0, ge=0, description="Max clo (clo_schiavon).")
    max_clo_temp: float = Field(-5.0, description="Temp C at max_clo.")
    min_clo: float = Field(0.46, ge=0, description="Min clo (clo_schiavon).")
    min_clo_temp: float = Field(26.0, description="Temp C at min_clo.")
    local_discomfort_type: LocalDiscomfortVariant = Field('radiant_asymmetry_ppd', description="radiant_asymmetry_ppd or ankle_draft_ppd.")
    radiant_temperature_difference: NumericSeries | None = Field(None, description="Asymmetry temp diff C.")
    asymmetry_type: int | str = Field(0, description="0/warm_ceiling..3/warm_wall.")
    predicted_mean_vote: NumericSeries | None = Field(None, description="PMV.")
    air_speed_at_ankle: NumericSeries | None = Field(None, description="Ankle air speed m/s.")
    heat_stress_index: HeatStressVariant = Field('wbgt', description="wbgt, hi, humidex, wc, wc_temp, wc_index, at, di.")
    dew_point_temperature_target: dict[str, Any] | None = Field(None, description="Dew-point C target (humidex).")
    output_metrics: list[str] | None = Field(None, description="Extra output metrics list (e.g. ['pmv','ppd','set']).")
    air_temperature_target: dict[str, Any] | None = Field(None, description="Air temp C target (optional w/ EPW shortcut).")
    relative_humidity_target: dict[str, Any] | None = Field(None, description="Relative humidity % target.")
    mean_radiant_temperature_target: dict[str, Any] | None = Field(None, description="Mean radiant temp C target (def air temp).")
    wind_speed_target: dict[str, Any] | None = Field(None, description="Wind speed m/s target (def 0.5).")
    outdoor_temperature_target: dict[str, Any] | None = Field(None, description="Outdoor temp C target (adaptive/night_flush).")
    operative_temperature_target: dict[str, Any] | None = Field(None, description="Operative temp C target (adaptive).")
    air_speed_target: dict[str, Any] | None = Field(None, description="Indoor air speed m/s target.")
    air_speed: NumericSeries | None = Field(None, description="Air speed m/s (default 0.1).")
    met_rate: NumericSeries | None = Field(None, description="Metabolic rate met (default 1.1).")
    clo_value: NumericSeries | None = Field(None, description="Clothing clo (default 0.7).")
    external_work: NumericSeries | None = Field(None, description="External work met (default 0).")
    barometric_pressure: dict[str, Any] | float | None = Field(None, description="Pressure Pa (default 101325).")
    strategies: list[str] | dict[str, Any] | None = Field(None, description="Passive strategies list (evaporative_cooling, night_flush, fan_use, internal_heat, passive_solar).")
    passive_strategy_parameters: dict[str, Any] | None = Field(None, description="PassiveStrategyParameters dict.")
    incident_irradiance_target: dict[str, Any] | None = Field(None, description="Incident irradiance target (passive_solar).")
    merge_polygons: bool = Field(True, description="Merge PMV polygons (passive_strategy).")
    solar_altitude: float | None = Field(None, ge=-90, le=90, description="Solar altitude deg (-90..90, scalar SolarCal).")
    direct_normal_solar: float | None = Field(None, ge=0, description="Direct normal solar W/m2 (scalar SolarCal).")
    diffuse_horizontal_solar: float | None = Field(None, ge=0, description="Diffuse horiz solar W/m2 (scalar SolarCal).")
    horizontal_infrared: float | None = Field(None, ge=0, description="Horiz IR W/m2 (scalar outdoor SolarCal).")
    human_position: dict[str, Any] | list[float] | None = Field(None, description="Occupant Point3D ([x,y,z]/dict) for ray-tracing.")
    human_height: float = Field(1.8, gt=0, description="Standing height m (def 1.8).")
    human_point_count: int = Field(1, ge=1, description="Sample count along human_height (def 1).")
    context_geometry: list[dict[str, Any]] | None = Field(None, description="Context Face3D/Mesh3D dicts.")
    model_target: dict[str, Any] | None = Field(None, description="Honeybee Model shading target.")
    north_angle: float = Field(0.0, description="North angle deg (CCW).")
    sun_up_hours_path: str | None = Field(None, description="Sun-up-hours.txt path (map SolarCal).")
    indirect_ill_path: str | None = Field(None, description="indirect.ill or total.ill path (map SolarCal).")
    direct_ill_path: str | None = Field(None, description="direct.ill path (map SolarCal).")
    reflected_ill_path: str | None = Field(None, description="reflected.ill path (map SolarCal).")
    indirect_is_total: bool = Field(False, description="indirect_ill_path contains total irradiance.")
    comfort_parameter: dict[str, Any] | None = Field(None, description="ComfortParameter dict.")
    identifier: str | None = Field(None, description="Result identifier.")
    return_data_collection: bool = Field(False, description="Return full DataCollection JSON.")


def normalize_comfort_inputs(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``LB_Calculate_Comfort`` arguments into service kwargs."""
    cleaned = dict(kwargs)
    cleaned["weather_target"] = _coerce_target(
        cleaned.get("weather_target"), WeatherTargetRef, "weather_target"
    )
    cleaned["model_target"] = _coerce_target(
        cleaned.get("model_target"), BuildingModelTargetRef, "model_target"
    )
    for field_name in (
        "direct_normal_solar_target",
        "diffuse_horizontal_solar_target",
        "direct_horizontal_solar_target",
        "reflected_horizontal_solar_target",
        "horizontal_infrared_target",
        "dew_point_temperature_target",
        "air_temperature_target",
        "relative_humidity_target",
        "mean_radiant_temperature_target",
        "wind_speed_target",
        "outdoor_temperature_target",
        "operative_temperature_target",
        "air_speed_target",
        "incident_irradiance_target",
    ):
        cleaned[field_name] = _coerce_target(
            cleaned.get(field_name), DataCollectionTargetRef, field_name
        )

    for field_name in (
        "surface_temperatures",
        "longwave_mrt",
        "fraction_body_exposed",
        "sky_exposure",
        "floor_reflectance",
        "window_transmittance",
        "outdoor_temperature",
        "radiant_temperature_difference",
        "predicted_mean_vote",
        "air_speed_at_ankle",
        "air_speed",
        "met_rate",
        "clo_value",
        "external_work",
    ):
        cleaned[field_name] = _coerce_dc_or_numeric(cleaned.get(field_name), field_name)

    cleaned["barometric_pressure"] = _coerce_dc_or_numeric(
        cleaned.get("barometric_pressure"), "barometric_pressure", allow_list=False
    )
    cleaned["human_position"] = _coerce_point_input(
        cleaned.get("human_position"), "human_position"
    )
    cleaned["strategies"] = dump_input(cleaned.get("strategies"))
    cleaned["comfort_parameter"] = dump_input(cleaned.get("comfort_parameter"))
    cleaned["passive_strategy_parameters"] = dump_input(cleaned.get("passive_strategy_parameters"))
    cleaned["location"] = dump_input(cleaned.get("location"))
    cleaned["context_geometry"] = dump_input(cleaned.get("context_geometry"))

    try:
        validated = ComfortCalculationArgs.model_validate(cleaned)
    except ValidationError as exc:
        raise ValueError(f"Invalid LB_Calculate_Comfort parameters: {exc}") from exc
    return validated.model_dump()


class DataCollectionAnalysisArgs(BaseModel):
    """Validated top-level arguments for ``LB_Analyze_Data_Collection``."""

    model_config = ConfigDict(extra="forbid")

    garden_root: str = Field(description="Garden root directory.")
    action: DataCollectionAction = Field(description="Operation category.")
    data_collection: dict[str, Any] | None = Field(None, description="Inline DataCollection dict.")
    data_collection_target: dict[str, Any] | None = Field(None, description="DataCollection target dict.")
    data_collections: list[dict[str, Any]] | None = Field(None, description="List of DataCollection dicts.")
    data_collection_targets: list[dict[str, Any]] | None = Field(None, description="List of DataCollection targets.")
    source_path: str | None = Field(None, description="Import path.")
    values: list[float] | None = Field(None, description="Values list.")
    collection_type: DataCollectionType = Field('HourlyContinuous', description="HourlyContinuous, Daily, Monthly, MonthlyPerHour, etc.")
    header: dict[str, Any] | None = Field(None, description="Header dict.")
    data_type: str | None = Field(None, description="DataType name.")
    unit: str | None = Field(None, description="Unit string.")
    analysis_period: dict[str, Any] | str | None = Field(None, description="AnalysisPeriod.")
    metadata: dict[str, Any] | None = Field(None, description="Metadata dict.")
    datetimes: list[str | dict[str, Any]] | None = Field(None, description="DateTime list.")
    percentiles: list[float] | None = Field(None, description="Percentiles 0-100.")
    histogram_bins: int = Field(10, ge=1, description="Histogram bins.")
    include_values: bool = Field(False, description="Include values.")
    max_values: int = Field(24, ge=1, description="Max samples.")
    filter_type: FilterType | None = Field(None, description="analysis_period, hoys, range, conditional_statement, pattern.")
    hoys: list[float] | None = Field(None, description="HOYs list.")
    greater_than: float | None = Field(None, description="Lower bound.")
    less_than: float | None = Field(None, description="Upper bound.")
    conditional_statement: str | None = Field(None, description="Condition expr.")
    pattern: list[bool | int] | None = Field(None, description="Bool/0-1 mask.")
    operation: str | None = Field(None, description="Operation (incl. degree_days).")
    aggregation_method: AggregationMethod = Field('average', description="average, avg, total, percentile.")
    percentile_value: float = Field(50.0, ge=0, le=100, description="Percentile 0-100.")
    timestep: int = Field(1, ge=1, description="Timestep/hr.")
    cumulative: bool | None = Field(None, description="Cumulative bool.")
    area: float | None = Field(None, gt=0, description="Area divisor >0.")
    area_unit: str = Field('m2', description="m2 or ft2.")
    target_unit: str | None = Field(None, description="Target unit.")
    scalar: float | None = Field(None, description="Scalar operand.")
    other_data_collection: dict[str, Any] | None = Field(None, description="Second DataCollection.")
    other_data_collection_target: dict[str, Any] | None = Field(None, description="Second target.")
    base_temperature: float | None = Field(None, description="Single balance C.")
    heating_base_temperature: float = Field(18.0, description="Heating balance C.")
    cooling_base_temperature: float = Field(23.0, description="Cooling balance C.")
    degree_day_type: DegreeDayType = Field('both', description="heating, cooling, both.")
    identifier: str | None = Field(None, description="Identifier prefix.")
    return_data_collection: bool = Field(False, description="Return DataCollection.")


def normalize_data_collection_inputs(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``LB_Analyze_Data_Collection`` arguments into service kwargs."""
    cleaned = dict(kwargs)
    cleaned["data_collection"] = dump_input(cleaned.get("data_collection"))
    cleaned["data_collections"] = dump_input(cleaned.get("data_collections"))
    cleaned["data_collection_target"] = _coerce_target(
        cleaned.get("data_collection_target"), DataCollectionTargetRef, "data_collection_target"
    )
    cleaned["data_collection_targets"] = _coerce_target_list(
        cleaned.get("data_collection_targets"), DataCollectionTargetRef, "data_collection_targets"
    )
    cleaned["other_data_collection"] = dump_input(cleaned.get("other_data_collection"))
    cleaned["other_data_collection_target"] = _coerce_target(
        cleaned.get("other_data_collection_target"),
        DataCollectionTargetRef,
        "other_data_collection_target",
    )
    cleaned["analysis_period"] = dump_input(cleaned.get("analysis_period"))
    cleaned["header"] = dump_input(cleaned.get("header"))
    cleaned["metadata"] = dump_input(cleaned.get("metadata"))
    cleaned["datetimes"] = dump_input(cleaned.get("datetimes"))

    try:
        validated = DataCollectionAnalysisArgs.model_validate(cleaned)
    except ValidationError as exc:
        raise ValueError(f"Invalid LB_Analyze_Data_Collection parameters: {exc}") from exc
    return validated.model_dump()


__all__ = [
    "AggregationMethod",
    "ComfortCalculationArgs",
    "ComfortModelName",
    "DataCollectionAction",
    "DataCollectionAnalysisArgs",
    "DataCollectionType",
    "DegreeDayType",
    "FilterType",
    "HeatStressVariant",
    "LocalDiscomfortVariant",
    "SolarCalVariant",
    "normalize_comfort_inputs",
    "normalize_data_collection_inputs",
]
