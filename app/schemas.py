"""Pydantic 输入模型与宽松的字段规范化。

釉对接受三种写法：
  * 数组：["G1", "G2"]
  * 对象：{"a": "G1", "b": "G2"}（也兼容 left/right、x/y）
  * 字符串："G1-G2" / "G1/ G2" / "G1，G2" 等

分区接受 1/2、"1"/"2"、"A"/"B"、"甲"/"乙"，统一归一为 1/2。
"""

from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, Field, field_validator


def coerce_pair(value: Any) -> list[str]:
    if isinstance(value, BaseModel):
        # 理论上不会走到（validator 之前），保留兜底。
        a = getattr(value, "a", None) or getattr(value, "left", None)
        b = getattr(value, "b", None) or getattr(value, "right", None)
    elif isinstance(value, dict):
        a = value.get("a", value.get("left", value.get("x")))
        b = value.get("b", value.get("right", value.get("y")))
    elif isinstance(value, (list, tuple)):
        if len(value) != 2:
            raise ValueError(f"釉对必须恰好包含两种釉，收到：{value!r}")
        a, b = value[0], value[1]
    elif isinstance(value, str):
        text = value.strip()
        for sep in ("--", "—", "–", "-", "/", "|", "，", ","):
            if sep in text:
                parts = [p.strip() for p in text.split(sep, 1)]
                if len(parts) == 2 and all(parts):
                    a, b = parts
                    break
        else:
            raise ValueError(
                f"字符串釉对无法解析：{value!r}，请使用 \"G1-G2\" 或 [\"G1\",\"G2\"]"
            )
    else:
        raise ValueError(f"无法识别的釉对格式：{value!r}")

    a_s, b_s = str(a).strip(), str(b).strip()
    if not a_s or not b_s:
        raise ValueError("釉对中的釉色编码不能为空")
    return [a_s, b_s]


def normalize_pairs_field(value: Any) -> list[list[str]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("pairs 必须是釉对列表")
    return [coerce_pair(p) for p in value]


ZONE_MAP = {
    1: 1,
    2: 2,
    "1": 1,
    "2": 2,
    "A": 1,
    "B": 2,
    "a": 1,
    "b": 2,
    "甲": 1,
    "乙": 2,
}


def coerce_zone(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("zone 不能是布尔值")
    if isinstance(value, int):
        if value not in (1, 2):
            raise ValueError("zone 只能是 1 或 2（每窑两区）")
        return value
    if isinstance(value, str):
        key = value.strip()
        if key in ("A", "B", "a", "b"):
            key = key.upper()
        if key in ZONE_MAP:
            return ZONE_MAP[key]
    raise ValueError(f"无法识别的分区：{value!r}，可用 1/2、A/B 或 甲/乙")


class GlazeIn(BaseModel):
    code: str = Field(
        min_length=1, max_length=64, description="釉色唯一编码，如 G1、月白"
    )
    name: Optional[str] = Field(
        default=None, max_length=64, description="釉色名称（可选）"
    )
    remaining: int = Field(
        ge=0,
        le=10_000_000,
        description="该釉当前剩余的试釉片数（非负整数）",
    )


class ScheduleRequest(BaseModel):
    """排窑请求：最多六种釉的余片数 + 要对照的釉对。"""

    glazes: list[GlazeIn] = Field(
        min_length=1, max_length=6, description="最多 6 种釉及其余片数"
    )
    pairs: list[list[str]] = Field(
        default_factory=list,
        description=(
            "要对照的釉对，如 [[\"G1\",\"G2\"], [\"G1\",\"G3\"]]；"
            "也支持 {\"a\":\"G1\",\"b\":\"G2\"} 或 \"G1-G2\""
        ),
        examples=[[["G1", "G2"], ["G1", "G3"], ["G2", "G3"]]],
    )
    kiln_prefix: str = Field(
        default="K",
        min_length=1,
        max_length=16,
        description="窑号前缀；实际窑号为 前缀+全局窑次序号，如 K1、K2",
    )

    @field_validator("pairs", mode="before")
    @classmethod
    def _normalize_pairs(cls, value: Any) -> list[list[str]]:
        return normalize_pairs_field(value)

    @field_validator("kiln_prefix")
    @classmethod
    def _strip_prefix(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("kiln_prefix 不能为空")
        return value


class GlazeMetaIn(BaseModel):
    """后续排窑时可选的釉色元数据；余片数以实报台账为准，不在此提交。"""

    code: str = Field(min_length=1, max_length=64)
    name: Optional[str] = Field(default=None, max_length=64)


class NextScheduleRequest(BaseModel):
    """以实报为准的后续排窑：只需再给目标釉对（釉量/完成情况由数据库推导）。"""

    pairs: list[list[str]] = Field(
        default_factory=list,
        description="本次要凑齐的全部目标釉对；已由实报完成的会自动剔除",
    )
    glazes: list[GlazeMetaIn] = Field(
        default_factory=list,
        max_length=6,
        description="可选：补充釉色名称；余片数以出窑入账后的台账为准",
    )
    kiln_prefix: str = Field(default="K", min_length=1, max_length=16)

    @field_validator("pairs", mode="before")
    @classmethod
    def _normalize_pairs(cls, value: Any) -> list[list[str]]:
        return normalize_pairs_field(value)

    @field_validator("kiln_prefix")
    @classmethod
    def _strip_prefix(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("kiln_prefix 不能为空")
        return value


class InventoryRequest(BaseModel):
    """直接登记/覆盖釉色余量台账。"""

    glazes: list[GlazeIn] = Field(min_length=1, max_length=6)


class ReportPieceIn(BaseModel):
    glaze_code: str = Field(min_length=1, max_length=64, description="实际入窑的釉色编码")
    zone: int = Field(description="实际分区：1/A/甲 为一区，2/B/乙 为二区")
    intact: bool = Field(description="出窑后是否完好；false 表示破片（仍扣余量）")
    slot: Optional[int] = Field(default=None, ge=1, le=99, description="区内位序（可选）")
    note: Optional[str] = Field(default=None, max_length=500)

    @field_validator("zone", mode="before")
    @classmethod
    def _normalize_zone(cls, value: Any) -> int:
        return coerce_zone(value)


class ReportRequest(BaseModel):
    """出窑实报：同一 kiln_no 重复提交只入账一次（幂等）。"""

    kiln_no: str = Field(min_length=1, max_length=64, description="窑号，如 K1；同号只入账一次")
    plan_id: Optional[int] = Field(default=None, description="对应排窑计划 id（可选）")
    note: Optional[str] = Field(default=None, max_length=500)
    pieces: list[ReportPieceIn] = Field(
        min_length=1, max_length=24, description="实际片子名单与完好情况"
    )
