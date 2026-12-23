"""Settings, read from AKOA_MCP_* / AKOA_API_* environment variables."""
from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Config:
    api_url: str = "http://localhost:8100"  # AKOA backend base URL (no trailing slash)
    api_token: str | None = None  # stdio mode: the user's JWT, supplied by whoever spawns this process
    timeout_s: float = 20.0  # per backend request
    max_items: int = 25  # cap on any list returned to the model
    max_text: int = 300  # cap on any free-text field returned to the model
    metric_points: int = 12  # downsampled points returned per metric series

    @staticmethod
    def from_env(env: dict[str, str] | None = None) -> "Config":
        e = os.environ if env is None else env
        d = Config()

        def num(key: str, default, cast):
            raw = e.get(key)
            if raw in (None, ""):
                return default
            try:
                v = cast(raw)
            except ValueError as exc:
                raise SystemExit(f"{key} must be a number, got {raw!r}") from exc
            if v <= 0:
                raise SystemExit(f"{key} must be positive, got {raw!r}")
            return v

        return Config(
            api_url=(e.get("AKOA_API_URL") or d.api_url).rstrip("/"),
            api_token=(e.get("AKOA_API_TOKEN") or None),
            timeout_s=num("AKOA_MCP_TIMEOUT_S", d.timeout_s, float),
            max_items=num("AKOA_MCP_MAX_ITEMS", d.max_items, int),
            max_text=num("AKOA_MCP_MAX_TEXT", d.max_text, int),
            metric_points=num("AKOA_MCP_METRIC_POINTS", d.metric_points, int),
        )
