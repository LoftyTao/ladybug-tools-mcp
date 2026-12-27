"""Static workflow guides shared by MCP resources and user-invoked prompts."""

from fastmcp import FastMCP
from fastmcp.exceptions import ResourceError

_WORKFLOWS = {
    "weather_comfort": (
        "Assess thermal comfort",
        "Locate the Garden with GD_Get. Use LB_Manage_Weather to search or import the requested EPW, "
        "then read_data with its weather_target. Check units, timestamps and missing values. "
        "Use LB_Calculate_Comfort with the requested model and appropriate indoor or outdoor inputs. "
        "Identify assumptions and the actual period before reporting percentages.",
    ),
    "annual_energy": (
        "Run annual energy analysis",
        "Check the selected model with HB_Validate_Model and the engines with LB_Get_Runtime_Config. "
        "Resolve the requested weather_target using LB_Manage_Weather. Start EP_Start_Simulation once "
        "with the verified model_target and weather_target. Retain run_target for GD_Poll_Run. "
        "After completion, use EP_Summarize_Results for EUI or EP_Read_Result_Data for time series. "
        "Report the period, units, model, run ID and any warnings.",
    ),
    "annual_daylight": (
        "Evaluate annual daylight",
        "Verify the model and sensor grids with HB_Get_Model_Summary. Use RAD_Manage_Recipes to check "
        "the required inputs. Resolve the WEA with RAD_Create_Sky_Asset. Start RAD_Start_Simulation "
        "with the selected recipe and keep its run_target for GD_Poll_Run. For daylight autonomy, "
        "call RAD_Read_Results with result_kind='grid_summary' and output_name='da'. Verify grid IDs "
        "and sensor counts. Only report metrics supported by the actual output files.",
    ),
    "diagnose_run": (
        "Diagnose an existing simulation",
        "Inspect GD_List_Runs and match the requested project, domain, recipe and run ID. Pass the "
        "complete run_target to GD_Poll_Run and GD_Read_Run_Logs. Use EP_Read_Errors for EnergyPlus. "
        "Report the first actionable failure and affected outputs. Do not start, cancel or overwrite a run.",
    ),
}


def register_workflows(mcp: FastMCP) -> None:
    """Publish context without enumerating Gardens or accepting filesystem paths."""

    @mcp.resource("lbt://guides/workflows", mime_type="text/markdown")
    def workflows() -> str:
        """Available Ladybug Tools workflows and their read-only guide URIs."""
        return "\n".join(f"- [{title}](lbt://guides/workflows/{key})" for key, (title, _) in _WORKFLOWS.items())

    @mcp.resource("lbt://guides/workflows/{workflow}", mime_type="text/markdown")
    def workflow_guide(workflow: str) -> str:
        """Read a workflow from lbt://guides/workflows by its identifier."""
        if workflow not in _WORKFLOWS:
            raise ResourceError("Unknown workflow. Read lbt://guides/workflows for the available names.")
        title, text = _WORKFLOWS[workflow]
        return f"# {title}\n\n{text}"

    def add_prompt(key: str, title: str, guide: str) -> None:
        @mcp.prompt(name=key, title=title, description=title + " in the selected Garden.")
        def workflow_prompt(garden_root: str, objective: str = "") -> str:
            """Prepare a workflow. Rendering the prompt never runs a tool."""
            return f"{title} in Garden {garden_root!r}.\n{guide}\nUser objective: {objective}"

    for key, (title, guide) in _WORKFLOWS.items():
        add_prompt(key, title, guide)
