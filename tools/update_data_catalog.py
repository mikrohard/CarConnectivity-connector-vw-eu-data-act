"""Regenerate the connector's compact copy of VW's Continuous Vehicle Data Catalog.

VW publishes the catalog of EU Data Act continuous data points in its EUDA
repository (vehicle-data-catalog/continuous/Continuous_Vehicle_Data_Catalog.json).
Each data point carries the same ``key`` UUID as the delivered dataset entries,
so the connector can look up the official name, unit, type, description and
whether the point is delivered to single-user vehicles only.

Usage (from the repository root):

    python tools/update_data_catalog.py [SOURCE]

SOURCE is a local path or an https URL of the catalog JSON; it defaults to the
raw file on GitHub. The compact table is written to
src/carconnectivity_connectors/vw_eu_data_act/data_catalog.json.
"""
import json
import pathlib
import sys
import urllib.request

DEFAULT_SOURCE = ("https://raw.githubusercontent.com/VWGroupDatahubOrg/EUDA/main/"
                  "vehicle-data-catalog/continuous/Continuous_Vehicle_Data_Catalog.json")
TARGET = (pathlib.Path(__file__).resolve().parent.parent / "src" / "carconnectivity_connectors"
          / "vw_eu_data_act" / "data_catalog.json")
SINGLE_USER_PREFIX = "single-user"
# Placeholders VW uses for "no unit".
EMPTY_UNITS = {"", "-", "'-", "'"}


def _read(source: str) -> dict:
    if source.startswith("https://"):
        with urllib.request.urlopen(source, timeout=60) as resp:  # noqa: S310 (fixed https URL or user input)
            return json.load(resp)
    with open(source, encoding="utf-8") as handle:
        return json.load(handle)


def compact(catalog: dict) -> dict:
    """Return the compact table: key -> [name, unit, datatype, single_user (0/1), description]."""
    points = {}
    for point in catalog["dataPoints"]:
        key = point["key"]
        if key in points:
            raise ValueError(f"duplicate key {key} in the catalog")
        unit = (point.get("unit") or "").strip()
        points[key] = [
            (point.get("name") or "").strip(),
            "" if unit in EMPTY_UNITS else unit,
            (point.get("datatype") or "").strip(),
            1 if (point.get("availability") or "").strip().lower().startswith(SINGLE_USER_PREFIX) else 0,
            " ".join((point.get("description") or "").split()),
        ]
    return {
        "catalogVersion": catalog.get("catalogVersion"),
        "dataCategory": catalog.get("dataCategory"),
        "sourceFile": catalog.get("sourceFile"),
        "fields": ["name", "unit", "datatype", "single_user", "description"],
        "points": dict(sorted(points.items())),
    }


def main(argv: list) -> int:
    source = argv[1] if len(argv) > 1 else DEFAULT_SOURCE
    table = compact(_read(source))
    TARGET.write_text(json.dumps(table, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    single = sum(1 for entry in table["points"].values() if entry[3])
    print(f"Wrote {TARGET.name}: catalog {table['catalogVersion']}, {len(table['points'])} data points, "
          f"{single} single-user only")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
