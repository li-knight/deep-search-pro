# 定义一个天气查询的工具

import requests
import os
from langchain_core.tools import tool
from api.monitor import monitor
from dotenv import load_dotenv

load_dotenv()

@tool
@monitor.traced_tool("天气查询工具")
def get_weather(city: str) -> str:
    """查询中国城市的实时天气

    Args:
        city: 城市名称，中文或拼音均可
    """
    try:
        # 1. 城市名 → 经纬度（使用 GeoAPI）
        geo_resp = requests.get(
            f"https://{os.getenv("HEFENG_API_HOST")}/geo/v2/city/lookup",
            params={"location": city},
            headers={"X-QW-Api-Key": os.getenv("HEFENG_API_KEY")},
            timeout=10,
        ).json()

        if not geo_resp.get("location"):
            return f"未找到城市“{city}”，请确认城市名称。"

        loc = geo_resp["location"][0]
        lat = loc["lat"]
        lon = loc["lon"]
        resolved_name = loc["name"]

        # 2. 查询实时天气
        weather_resp = requests.get(
            f"https://{os.getenv("HEFENG_API_HOST")}/weather/v1/current/{lat}/{lon}",
            headers={"X-QW-Api-Key": os.getenv("HEFENG_API_KEY")},
            timeout=10,
        ).json()

        if "error" in weather_resp:
            err = weather_resp["error"]
            return (
                f"和风天气 API 错误 (HTTP {err.get('status')}): "
                f"{err.get('title')} — {err.get('detail')}"
            )

        # 3. 解析并格式化返回数据
        cond = weather_resp.get("condition", {})
        temp = weather_resp.get("temperature", {})
        feels = weather_resp.get("feelsLike", {})
        wind = weather_resp.get("wind", {}).get("speed", {})

        return (
            f"【{resolved_name}】实时天气：{cond.get('text', '未知')}，"
            f"温度 {temp.get('value', 'N/A')}{temp.get('unit', '')}，"
            f"体感 {feels.get('value', 'N/A')}{feels.get('unit', '')}，"
            f"湿度 {weather_resp.get('humidity', 'N/A') * 100:.0f}%，"
            f"风速 {wind.get('value', 'N/A')} {wind.get('unit', '')}。"
        )

    except requests.exceptions.RequestException as e:
        return f"查询失败：{type(e).__name__}: {e}"