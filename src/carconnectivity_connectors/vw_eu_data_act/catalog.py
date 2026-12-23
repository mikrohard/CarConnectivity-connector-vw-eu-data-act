"""VW's Continuous Vehicle Data Catalog, looked up by data point key.

VW publishes the EU Data Act continuous data points as a catalog
(https://vwgroupdatahuborg.github.io/EUDA/vehicle-data-catalog/continuous/).
Each catalog entry carries the same ``key`` UUID as the delivered dataset
entries, but a display name that differs from the delivered
``dataFieldName``. The connector ships a compact copy (``data_catalog.json``,
regenerated with ``tools/update_data_catalog.py``) to describe fields it does
not map yet: official name, unit, type, description, and whether VW delivers
the point to single-user vehicles only (EU Data Act 2.0.0).

The catalog is documentation only: nothing is mapped from it. A missing or
unreadable copy leaves every lookup empty.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from importlib import resources
from typing import Dict, Optional

LOG: logging.Logger = logging.getLogger("carconnectivity.connectors.vw_eu_data_act")

CATALOG_FILE = "data_catalog.json"
# Longest description quoted in a log line.
MAX_DESCRIPTION = 160


@dataclass(frozen=True)
class CatalogEntry:
    """One data point of VW's catalog."""

    name: str
    unit: str
    datatype: str
    single_user: bool
    description: str

    def summary(self) -> str:
        """One-line description for the log, e.g. ``"Outside temperature" (dK): Temperature ...``."""
        parts = [f'"{self.name}"']
        if self.unit:
            parts.append(f"({self.unit})")
        if self.single_user:
            parts.append("[single-user vehicles only]")
        text = " ".join(parts)
        if self.description:
            description = self.description
            if len(description) > MAX_DESCRIPTION:
                description = description[:MAX_DESCRIPTION - 3].rstrip() + "..."
            text += f": {description}"
        return text


_points: Optional[Dict[str, CatalogEntry]] = None
_version: Optional[str] = None


def _load() -> Dict[str, CatalogEntry]:
    """Read the shipped catalog once; an unreadable copy yields an empty catalog."""
    global _points, _version  # pylint: disable=global-statement
    if _points is not None:
        return _points
    points: Dict[str, CatalogEntry] = {}
    try:
        raw = resources.files(__package__).joinpath(CATALOG_FILE).read_text(encoding="utf-8")
        table = json.loads(raw)
        for key, (name, unit, datatype, single_user, description) in table["points"].items():
            points[key] = CatalogEntry(name, unit, datatype, bool(single_user), description)
        _version = table.get("catalogVersion")
    except (OSError, ValueError, KeyError, TypeError) as err:
        LOG.debug("VW data catalog not available: %s", err)
        points = {}
    _points = points
    return points


def lookup(key: Optional[str]) -> Optional[CatalogEntry]:
    """Return the catalog entry of a data point key (UUID), or None if unknown."""
    if not key:
        return None
    return _load().get(key)


def catalog_version() -> Optional[str]:
    """Version of the shipped catalog (e.g. "2.0.0"), or None if it is not available."""
    _load()
    return _version
