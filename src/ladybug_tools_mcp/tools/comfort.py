"""comfort MCP tools."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from pydantic import Field

from garden.comfort_schemas import (
    ComfortCalculationArgs,
    DataCollectionAnalysisArgs,
    normalize_comfort_inputs,
    normalize_data_collection_inputs,
)
from ladybug_tools_mcp.effects import LOCAL_WRITE
from ladybug_tools_mcp.contracts import (
    ArtifactResultModel,
    DataCollectionTargetRef,
    MutationResultModel,
    WeatherTargetRef,
    dump_input,
    dump_target,
    validate_output,
)
from ladybug_tools_mcp.parameters import register_flat_tool


def _run_calculate_comfort(raw_args: dict[str, Any]) -> MutationResultModel:
    from garden.comfort import calculate_comfort as service

    normalized = normalize_comfort_inputs(raw_args)
    return validate_output(MutationResultModel, service(**normalized))


def _run_analyze_data_collection(raw_args: dict[str, Any]) -> MutationResultModel:
    from garden.data_collection import analyze_data_collection as service

    normalized = normalize_data_collection_inputs(raw_args)
    return validate_output(MutationResultModel, service(**normalized))


def register(mcp: FastMCP) -> None:
    """Register comfort tools."""

    register_flat_tool(
        mcp,
        name="LB_Calculate_Comfort",
        annotations=LOCAL_WRITE,
        description=(
            "Compute thermal comfort indices (pmv, adaptive, utci, pet, solarcal, indoor/outdoor solar MRT, "
            "passive_strategy, prevailing_temperature, clo_schiavon, local_discomfort, heat_stress) from "
            "DataCollection targets or EPW shortcuts. Returns summary_view with method/assumptions/applicable_scope."
        ),
        args_model=ComfortCalculationArgs,
        handler=_run_calculate_comfort,
        tags={
            "ladybug",
            "comfort",
            "thermal-comfort",
            "data-collection",
            "pmv",
            "adaptive",
            "utci",
            "passive-strategy",
            "solarcal",
            "solar-mrt",
        },
        timeout=60,
    )

    register_flat_tool(
        mcp,
        name="LB_Analyze_Data_Collection",
        annotations=LOCAL_WRITE,
        description=(
            "Import, create, inspect, filter, aggregate, or run math/degree_days on Garden DataCollections "
            "(action='degree_days' or operation='degree_days' under aggregate/math)."
        ),
        args_model=DataCollectionAnalysisArgs,
        handler=_run_analyze_data_collection,
        tags={"ladybug", "comfort", "data-collection", "degree-days"},
        timeout=60,
    )

    @mcp.tool(
        name="LB_Climate_Calc",
        annotations=LOCAL_WRITE,
        description=(
            "Pure-Python Ladybug weather, sunpath, psychrometrics, sky radiation estimation, "
            "wind profile, and magnetic declination calculations."
        ),
        tags={"ladybug", "comfort", "weather", "climate", "psychrometrics", "sunpath", "wind"},
        timeout=60,
    )
    def climate_calc(
        garden_root: Annotated[
            str,
            Field(description="Root directory of the project Garden."),
        ],
        action: Annotated[
            Literal[
                "inspect_weather",
                "translate_weather",
                "write_epw",
                "write_ddy",
                "sunpath",
                "psychrometrics",
                "skymodel",
                "directional_irradiance",
                "wind_profile",
                "magnetic_north",
            ],
            Field(
                description=(
                    "Climate calculation action: 'inspect_weather', 'translate_weather', 'write_epw', "
                    "'write_ddy', 'sunpath', 'psychrometrics', 'skymodel', 'directional_irradiance', "
                    "'wind_profile', or 'magnetic_north'."
                )
            ),
        ],
        weather_target: Annotated[
            WeatherTargetRef | None,
            Field(description="Garden weather target dictionary referencing an EPW."),
        ] = None,
        epw_path: Annotated[
            str | None,
            Field(description="Path to EPW weather file."),
        ] = None,
        stat_path: Annotated[
            str | None,
            Field(description="Path to STAT weather summary file."),
        ] = None,
        ddy_path: Annotated[
            str | None,
            Field(description="Path to DDY design day file."),
        ] = None,
        wea_path: Annotated[
            str | None,
            Field(description="Optional path to WEA weather file for directional_irradiance."),
        ] = None,
        altitude: Annotated[
            float,
            Field(ge=-90.0, le=90.0, description="Surface normal altitude angle in degrees (-90..90; 90=horizontal, 0=vertical) for directional_irradiance."),
        ] = 90.0,
        azimuth: Annotated[
            float,
            Field(ge=0.0, le=360.0, description="Surface normal azimuth angle in degrees clockwise from north (0..360; 180=south) for directional_irradiance."),
        ] = 180.0,
        ground_reflectance: Annotated[
            float,
            Field(ge=0.0, le=1.0, description="Ground reflectance (albedo, 0..1) for directional_irradiance."),
        ] = 0.2,
        isotropic: Annotated[
            bool,
            Field(description="Use isotropic sky diffuse model (true) or Perez anisotropic model (false) for directional_irradiance."),
        ] = True,
        location: Annotated[
            dict[str, Any] | None,
            Field(description="Ladybug Location dictionary."),
        ] = None,
        translation_type: Annotated[
            Literal[
                "epw_to_ddy",
                "epw_to_ddy_monthly_cooling",
                "epw_to_wea",
                "epw_to_mos",
                "stat_to_ddy",
                "stat_to_wea",
                "wea_from_stat",
                "wea_from_clear_sky",
                "wea_from_ashrae_revised_clear_sky",
                "ashrae_revised_clear_sky_wea",
                "wea_from_zhang_huang",
                "wea_from_zhang_huang_solar",
                "zhang_huang_solar_wea",
            ]
            | None,
            Field(
                description=(
                    "Weather translation mode: epw_to_ddy, epw_to_ddy_monthly_cooling, epw_to_wea, "
                    "epw_to_mos, stat_to_ddy, stat_to_wea, wea_from_stat, wea_from_clear_sky, "
                    "ashrae_revised_clear_sky_wea, or zhang_huang_solar_wea."
                )
            ),
        ] = None,
        percentile: Annotated[
            float,
            Field(ge=0.0, le=100.0, description="Percentile threshold for EPW-to-DDY translation (0.4 or 2.0)."),
        ] = 0.4,
        annual_percentile: Annotated[
            float,
            Field(ge=0.0, le=100.0, description="Annual heating/cooling percentile for monthly cooling DDY."),
        ] = 0.4,
        monthly_percentile: Annotated[
            float,
            Field(ge=0.0, le=100.0, description="Monthly percentile for epw_to_ddy_monthly_cooling."),
        ] = 5.0,
        hoys: Annotated[
            list[float] | None,
            Field(description="Optional hours of the year list for sunpath or WEA generation."),
        ] = None,
        timestep: Annotated[
            int,
            Field(ge=1, description="Timestep per hour for WEA or sunpath calculations."),
        ] = 1,
        is_leap_year: Annotated[
            bool,
            Field(description="Whether calculations apply to a leap year."),
        ] = False,
        use_2017: Annotated[
            bool,
            Field(description="Use ASHRAE 2017 optical depth table when generating clear-sky WEA."),
        ] = False,
        monthly_tau_beam: Annotated[
            list[float] | None,
            Field(description="12 monthly beam optical depth values for ASHRAE revised clear sky."),
        ] = None,
        monthly_tau_diffuse: Annotated[
            list[float] | None,
            Field(description="12 monthly diffuse optical depth values for ASHRAE revised clear sky."),
        ] = None,
        cloud_cover_target: Annotated[
            DataCollectionTargetRef | None,
            Field(description="Garden target for total sky cover (tenths) for Zhang-Huang."),
        ] = None,
        relative_humidity_target: Annotated[
            DataCollectionTargetRef | None,
            Field(description="Garden target for relative humidity (%) for Zhang-Huang/skymodel."),
        ] = None,
        dry_bulb_temperature_target: Annotated[
            DataCollectionTargetRef | None,
            Field(description="Garden target for dry-bulb temperature (C) for Zhang-Huang/skymodel."),
        ] = None,
        wind_speed_target: Annotated[
            DataCollectionTargetRef | None,
            Field(description="Garden target for wind speed (m/s) for Zhang-Huang."),
        ] = None,
        atmospheric_pressure_target: Annotated[
            DataCollectionTargetRef | None,
            Field(description="Garden target for barometric pressure (Pa) for skymodel."),
        ] = None,
        use_disc: Annotated[
            bool,
            Field(description="Use DISC instead of DIRINT for Zhang-Huang WEA direct/diffuse splitting."),
        ] = False,
        field_updates: Annotated[
            dict[str, Any] | None,
            Field(description="Mapping of EPW field name -> scalar or 8760 values list for action='write_epw'."),
        ] = None,
        comments_1: Annotated[
            str | None,
            Field(description="EPW header comments line 1 override for action='write_epw'."),
        ] = None,
        comments_2: Annotated[
            str | None,
            Field(description="EPW header comments line 2 override for action='write_epw'."),
        ] = None,
        register_weather_target: Annotated[
            bool,
            Field(description="Register newly written EPW in Garden weather registry."),
        ] = True,
        design_days: Annotated[
            list[dict[str, Any]] | None,
            Field(description="List of DesignDay dictionaries for action='write_ddy'."),
        ] = None,
        filter_keyword: Annotated[
            str | None,
            Field(description="Optional substring filter on design day names for action='write_ddy'."),
        ] = None,
        north_angle: Annotated[
            float,
            Field(description="Clockwise north rotation angle in degrees (-360 to 360) for sunpath."),
        ] = 0.0,
        analysis_period: Annotated[
            dict[str, Any] | str | None,
            Field(description="Optional AnalysisPeriod dict/string for sunpath calculation."),
        ] = None,
        month: Annotated[
            int | None,
            Field(ge=1, le=12, description="Month (1-12) for single-instant sunpath calculation."),
        ] = None,
        day: Annotated[
            int | None,
            Field(ge=1, le=31, description="Day of month (1-31) for single-instant sunpath calculation."),
        ] = None,
        hour: Annotated[
            float | None,
            Field(ge=0.0, le=24.0, description="Hour (0-24) for single-instant sunpath calculation."),
        ] = None,
        solar_time: Annotated[
            bool,
            Field(description="Interpret hours as true solar time instead of local standard time."),
        ] = False,
        depression: Annotated[
            float,
            Field(description="Solar depression angle (degrees) for sunrise/sunset calculation."),
        ] = 0.5334,
        operation: Annotated[
            str | None,
            Field(description="Specific function/operation name for psychrometrics or skymodel."),
        ] = None,
        inputs: Annotated[
            dict[str, Any] | None,
            Field(description="Input dictionary (scalars, lists, or Garden targets) for psychrometrics/skymodel."),
        ] = None,
        terrain: Annotated[
            Literal["city", "suburban", "country", "water", "City", "Suburban", "Country", "Water"],
            Field(description="Site terrain class for wind_profile ('city', 'suburban', 'country', 'water')."),
        ] = "city",
        meteorological_terrain: Annotated[
            Literal["city", "suburban", "country", "water", "City", "Suburban", "Country", "Water"],
            Field(description="Reference weather station terrain class for wind_profile."),
        ] = "country",
        meteorological_height: Annotated[
            float,
            Field(gt=0.0, description="Reference anemometer height (m) for wind_profile."),
        ] = 10.0,
        log_law: Annotated[
            bool,
            Field(description="Use logarithmic wind profile law instead of power law."),
        ] = False,
        wind_speed: Annotated[
            DataCollectionTargetRef | list[float] | float | None,
            Field(description="Input meteorological wind speed (scalar, list, or DataCollection/target) for wind_profile."),
        ] = None,
        height: Annotated[
            float,
            Field(gt=0.0, description="Target height above ground (m) for wind_profile."),
        ] = 1.0,
        heights: Annotated[
            list[float] | None,
            Field(description="List of heights (m) for vertical wind profile evaluation."),
        ] = None,
        latitude: Annotated[
            float | None,
            Field(ge=-90.0, le=90.0, description="Site latitude (degrees) for magnetic_north or skymodel."),
        ] = None,
        longitude: Annotated[
            float | None,
            Field(ge=-180.0, le=180.0, description="Site longitude (degrees) for magnetic_north or skymodel."),
        ] = None,
        elevation: Annotated[
            float,
            Field(description="Site elevation (m) for magnetic_north."),
        ] = 0.0,
        magnetic_north: Annotated[
            float,
            Field(description="Measured magnetic north orientation (degrees) for magnetic_north."),
        ] = 0.0,
        year: Annotated[
            float,
            Field(description="Decimal year for World Magnetic Model epoch."),
        ] = 2025.0,
        identifier: Annotated[
            str | None,
            Field(description="Optional identifier prefix for output files/targets."),
        ] = None,
        output_subdir: Annotated[
            str,
            Field(description="Relative Garden subdirectory for generated weather artifacts."),
        ] = "artifacts/weather",
        return_data_collection: Annotated[
            bool,
            Field(description="Include full serialized DataCollection payloads when applicable."),
        ] = False,
    ) -> ArtifactResultModel:
        """Run pure-Python climate, sunpath, psychrometrics, skymodel, wind, or magnetic calculations."""
        from garden.climate_calc import climate_calc as service

        result = service(
            garden_root=garden_root,
            action=action,
            weather_target=dump_target(weather_target),
            epw_path=epw_path,
            stat_path=stat_path,
            ddy_path=ddy_path,
            wea_path=wea_path,
            altitude=altitude,
            azimuth=azimuth,
            ground_reflectance=ground_reflectance,
            isotropic=isotropic,
            location=location,
            translation_type=translation_type,
            percentile=percentile,
            annual_percentile=annual_percentile,
            monthly_percentile=monthly_percentile,
            hoys=hoys,
            timestep=timestep,
            is_leap_year=is_leap_year,
            use_2017=use_2017,
            monthly_tau_beam=monthly_tau_beam,
            monthly_tau_diffuse=monthly_tau_diffuse,
            cloud_cover_target=dump_target(cloud_cover_target),
            relative_humidity_target=dump_target(relative_humidity_target),
            dry_bulb_temperature_target=dump_target(dry_bulb_temperature_target),
            wind_speed_target=dump_target(wind_speed_target),
            atmospheric_pressure_target=dump_target(atmospheric_pressure_target),
            use_disc=use_disc,
            field_updates=dump_input(field_updates),
            comments_1=comments_1,
            comments_2=comments_2,
            register_weather_target=register_weather_target,
            design_days=design_days,
            filter_keyword=filter_keyword,
            north_angle=north_angle,
            analysis_period=dump_input(analysis_period),
            month=month,
            day=day,
            hour=hour,
            solar_time=solar_time,
            depression=depression,
            operation=operation,
            inputs=dump_input(inputs),
            terrain=terrain,
            meteorological_terrain=meteorological_terrain,
            meteorological_height=meteorological_height,
            log_law=log_law,
            wind_speed=dump_input(wind_speed),
            height=height,
            heights=heights,
            latitude=latitude,
            longitude=longitude,
            elevation=elevation,
            magnetic_north=magnetic_north,
            year=year,
            identifier=identifier,
            output_subdir=output_subdir,
            return_data_collection=return_data_collection,
        )
        return validate_output(ArtifactResultModel, result)
