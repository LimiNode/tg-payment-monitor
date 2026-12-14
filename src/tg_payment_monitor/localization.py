from __future__ import annotations

from datetime import datetime, timezone
from importlib.resources import files

import yaml


class Locales:
    """Bundled dictionaries; user data and financial identifiers stay unchanged."""

    def __init__(self):
        self.catalogs = {
            path.name.removesuffix(".yaml"): yaml.safe_load(path.read_text(encoding="utf-8"))
            for path in files("tg_payment_monitor").joinpath("locales").iterdir()
            if path.name.endswith(".yaml")
        }

    def normalize(self, value: str | None) -> str | None:
        code = (value or "").strip().lower().replace("_", "-").split("-")[0]
        return code if code in self.catalogs else None

    def for_language(self, value: str | None) -> "Text":
        return Text(self.catalogs[self.normalize(value) or "en"])


class Text:
    def __init__(self, catalog):
        self.catalog = catalog

    def __call__(self, key: str, /, **values) -> str:
        return self.catalog[key].format(**values)

    def state(self, value) -> str:
        return self.catalog["states"].get(str(value), self.catalog["states"]["unknown"])

    def duration(self, seconds: float) -> str:
        seconds = max(0, int(seconds))
        parts = []
        for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60), ("second", 1)):
            count, seconds = divmod(seconds, size)
            if count:
                parts.append(f"{count} {self.catalog['units'][unit]}")
        return " ".join(parts) or f"0 {self.catalog['units']['second']}"

    def age(self, value: datetime | None) -> str:
        if value is None:
            return self("never")
        return self("ago", duration=self.duration((datetime.now(timezone.utc) - value).total_seconds()))
