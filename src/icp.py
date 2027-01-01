"""The ICP file, loaded once and checked. config/icp.yaml is the only place these numbers live."""

from functools import lru_cache

import yaml

import paths

SCHEMA_VERSION = "1.0"


@lru_cache(maxsize=4)
def load(path=None) -> dict:
    path = path or paths.ICP
    data = yaml.safe_load(open(path, encoding="utf-8"))
    if str(data.get("schema_version")) != SCHEMA_VERSION:
        raise ValueError(f"{path}: schema_version must be {SCHEMA_VERSION!r}, got {data.get('schema_version')!r}")
    for key in ("vendor", "firmographics", "geography", "competitor_list"):
        if key not in data:
            raise ValueError(f"{path}: missing section {key!r}")
    return data


def industry_tier(industry: str | None) -> str:
    for tier, names in load()["firmographics"]["industries"].items():
        if industry in names:
            return tier
    return "unknown"


def funding_band(stage: str | None) -> str | None:
    f = load()["firmographics"]["funding_stage"]
    bands = {"positive": f["positive_signal"], "neutral": f["neutral"], "negative": f["negative_signal"]}
    return next((band for band, stages in bands.items() if stage in stages), None)


def employee_band(n: int | None) -> str | None:
    if n is None:
        return None
    r = load()["firmographics"]["employee_range"]
    if r["sweet_spot"][0] <= n <= r["sweet_spot"][1]:
        return "sweet_spot"
    if r["sellable"][0] <= n <= r["sellable"][1]:
        return "sellable"
    if n < r["below_floor"]:
        return "below_floor"
    return "small" if n < r["sellable"][0] else "above_ceiling"
