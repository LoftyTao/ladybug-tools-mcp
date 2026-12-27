"""Rank only the tools that FastMCP has made visible to the current caller."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from functools import lru_cache

from fastmcp.tools import Tool

# Map vocabulary to catalog terms, never to a second registry of tool names.
_TERMS = {
    "创建": "create", "新建": "create", "添加": "create", "建模": "create honeybee model",
    "项目": "project", "模型": "model", "房间": "room", "房间组": "zone", "楼层": "story",
    "建筑": "building", "街区": "dragonfly", "窗": "window", "开窗": "create aperture",
    "窗墙比": "wwr", "遮阳": "shade", "邻接": "adjacency", "朝向": "orientation",
    "搜索": "search", "查询": "search", "查找": "search", "验证": "validate",
    "检查": "check", "修改": "edit", "删除": "remove", "导出": "export", "导入": "import",
    "天气": "weather", "气象": "weather", "气候": "climate", "下载": "download",
    "材料": "material", "构造": "construction", "日程": "schedule", "暖通": "hvac",
    "温控": "setpoint", "通风": "ventilation", "能耗": "energy", "逐时": "hourly",
    "负荷": "loads", "碳排": "emissions", "舒适": "comfort", "湿空气": "psychrometrics",
    "热桥": "thermal bridge", "结露": "condensation", "采光": "daylight", "眩光": "glare",
    "辐射": "radiation", "日照": "direct sun", "照度": "illuminance", "网格": "grid",
    "天空": "sky", "太阳": "solar", "风速": "wind", "温度": "temperature", "湿度": "humidity",
    "查看": "inspect", "分析": "analysis", "设备": "equipment", "视图": "view", "光伏": "pv",
    "地块": "district", "街道": "urban", "传感器": "sensor", "空气": "air",
    "模拟": "simulation", "仿真": "simulation", "启动": "start", "取消": "cancel",
    "进度": "poll", "日志": "logs", "结果": "result", "读取": "read", "汇总": "summary",
    "可视化": "visualize", "图表": "chart", "风玫瑰": "windrose", "预览": "preview",
}
_SYNONYMS = {
    "add": "create", "windows": "aperture", "window": "aperture", "rooms": "room", "apertures": "aperture",
    "results": "result", "thermostat": "setpoint", "simulate": "simulation",
    "find": "search", "delete": "remove", "cancelled": "cancel", "hb": "honeybee",
    "df": "dragonfly", "rad": "radiance", "ep": "energy", "lb": "ladybug", "ib": "ironbug",
    "ff": "fairyfly", "gd": "garden", "energyplus": "energy",
}


def _words(text: str) -> frozenset[str]:
    words = re.findall(r"[a-z0-9]+", text.casefold())
    return frozenset(_SYNONYMS.get(w, w) for w in words if len(w) > 1)


@lru_cache(maxsize=512)
def _catalog_terms(name: str, tags: tuple[str, ...], fields: tuple[str, ...], description: str):
    return _words(name), _words(" ".join(tags)), _words(" ".join(fields)), _words(description)


async def rank_tools(tools: Sequence[Tool], query: str) -> list[Tool]:
    """Prefer exact names, then concept coverage, then name/tag relevance.

    FastMCP applies authorization, visibility and the caller's tag filters before
    this function. Never cache a Tool or a filtered catalog between requests.
    """
    text = unicodedata.normalize("NFKC", query).strip().casefold()
    compact = re.sub(r"[_\s-]+", "", text)
    exact = [t for t in tools if t.name.replace("_", "").casefold() == compact]
    if exact:
        return exact
    aliases = " ".join(value for key, value in _TERMS.items() if key in text)
    terms = _words(f"{text} {aliases}")
    if "setpoint" in terms:
        terms = terms - {"set"}
    if not terms:
        return []

    matches = []
    for tool in tools:
        fields = (tool.parameters or {}).get("properties", {})
        name, tags, params, description = _catalog_terms(
            tool.name, tuple(sorted(tool.tags)), tuple(fields), tool.description or ""
        )
        hits = terms & (name | tags | params | description)
        if hits:
            # Score each concept once. Repeating "model" in 20 optional fields
            # should not outrank the primary operation on a model.
            score = 5 * len(terms & name) + 4 * len(terms & (tags - name))
            score += 2 * len(terms & (params - name - tags))
            matches.append((-len(hits), -score, len(name), tool.name, tool))
    return [row[-1] for row in sorted(matches, key=lambda row: row[:-1])]
