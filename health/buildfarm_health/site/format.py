"""Small formatting helpers shared by the page sections."""

import urllib.parse
from typing import Any

Row = dict[str, Any]
Series = list[tuple[int, float]]  # (unix seconds, value)

WINDOW_DAYS = 30
MATRIX_DAYS = 14

GLYPH = {"SUCCESS": "✓", "UNSTABLE": "!", "FAILURE": "✗", "RUNNING": "●", "ABORTED": "–", "NOT_BUILT": "–",
         "INFRA": "↯"}


def spark(points: Series, w: int = 140, h: int = 28) -> str:
    if len(points) < 2:
        return ""
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    sx = (w - 2) / ((x1 - x0) or 1)
    sy = (h - 4) / ((y1 - y0) or 1)
    pts = " ".join(f"{1 + (x - x0) * sx:.1f},{h - 2 - (y - y0) * sy:.1f}" for x, y in points)
    return f'<svg width="{w}" height="{h}" role="img"><polyline points="{pts}"/></svg>'


def number(v: float) -> str:
    return f"{v:.0f}" if abs(v - round(v)) < 0.05 else f"{v:.1f}"


def job_url(build_url: str) -> str:
    return build_url.rstrip("/").rsplit("/", 1)[0] + "/"


def run_time(seconds: int) -> str:
    h, m = divmod(seconds // 60, 60)
    return f"{h}h{m:02d}m" if h else f"{m}m"


def span(days: float) -> str:
    if days < 1 / 24:
        return f"{days * 1440:.0f} min"
    if days < 1:
        return f"{days * 24:.0f} h"
    return f"{days:.1f} d" if days < 10 else f"{days:.0f} d"


def search_url(repo: str, query: str, kind: str = "pulls") -> str:
    return f"https://github.com/{repo}/{kind}?q=" + urllib.parse.quote_plus(query)
