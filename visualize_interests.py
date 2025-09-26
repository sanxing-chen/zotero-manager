from __future__ import annotations

import argparse
import calendar
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import requests


API_ROOT = "https://api.zotero.org"
DEFAULT_PAGE_SIZE = 100
EXCLUDED_TAGS = {"other", "notion", "attention"}


class ZoteroAPIError(RuntimeError):
    """Raised when the Zotero API returns an error response."""


def get_environment_value(*names: str) -> Optional[str]:
    for name in names:
        value = os.getenv(name)
        if value:
            return value
    return None


def normalize_library_id(raw_id: str) -> int:
    try:
        return int(raw_id)
    except (TypeError, ValueError) as exc:
        raise SystemExit("Zotero library ID must be numeric.") from exc


class ZoteroClient:
    def __init__(self, library_id: int, library_type: str, api_key: str, page_size: int) -> None:
        self.library_id = library_id
        self.library_type = library_type
        self.page_size = max(1, min(page_size, 100))
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Zotero-API-Key": api_key,
                "Accept": "application/json",
            }
        )

    @property
    def base_url(self) -> str:
        return f"{API_ROOT}/{self.library_type}s/{self.library_id}"

    def _request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, str]] = None,
    ) -> requests.Response:
        url = f"{self.base_url}/{path.lstrip('/')}"
        try:
            response = self.session.request(
                method,
                url,
                params=params,
                timeout=30,
            )
        except requests.exceptions.RequestException as exc:  # noqa: BLE001
            raise ZoteroAPIError(f"Failed to reach Zotero API: {exc}") from exc
        if response.status_code >= 400:
            message = response.text.strip() or response.reason
            raise ZoteroAPIError(
                f"Zotero API error {response.status_code} for {url}: {message}"
            )
        return response

    def fetch_items_sorted_by_date_added(self, start: int, limit: int) -> List[dict]:
        params = {
            "sort": "dateAdded",
            "direction": "desc",
            "start": str(start),
            "limit": str(limit),
        }
        response = self._request("GET", "items/top", params=params)
        # Filter out attachments/notes defensively even though /top usually excludes them
        disallowed = {"attachment", "note"}
        return [
            it for it in response.json()
            if it.get("data", {}).get("itemType") not in disallowed
        ]


def parse_iso_datetime(value: str) -> Optional[datetime]:
    if not value:
        return None
    # Expect forms like 2024-09-14T10:11:12Z or with timezone offset
    try:
        if value.endswith("Z"):
            return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        # Try without timezone
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def month_key(dt: datetime) -> str:
    return f"{dt.year:04d}-{dt.month:02d}"


@dataclass
class Timeline:
    months: List[str]
    monthly: Dict[str, Counter]
    totals: Counter


def month_range(start_year: int, end_year: int) -> List[str]:
    if end_year < start_year:
        raise ValueError("end_year must be >= start_year")
    months: List[str] = []
    for year in range(start_year, end_year + 1):
        for month in range(1, 13):
            months.append(f"{year:04d}-{month:02d}")
    return months


def build_timeline(items: Sequence[dict], start_year: int, end_year: int) -> Timeline:
    months = month_range(start_year, end_year)
    monthly: Dict[str, Counter] = defaultdict(Counter)
    totals: Counter = Counter()

    for it in items:
        data = it.get("data", {})
        added_raw = data.get("dateAdded")
        dt = parse_iso_datetime(added_raw)
        if not dt or not (start_year <= dt.year <= end_year):
            continue
        mk = month_key(dt)
        tags = data.get("tags", [])
        tag_values: List[str] = []
        if isinstance(tags, list):
            for t in tags:
                if isinstance(t, dict):
                    tag = (t.get("tag") or "").strip()
                    if tag:
                        tag_values.append(tag)
                elif isinstance(t, str):
                    tag = t.strip()
                    if tag:
                        tag_values.append(tag)
        # Count unique tags per item per month
        for tag in sorted(set(tag_values), key=str.lower):
            if tag.lower() in EXCLUDED_TAGS:
                continue
            monthly[mk][tag] += 1
            totals[tag] += 1

    return Timeline(months=months, monthly=dict(monthly), totals=totals)


def load_cached_items(path: Path) -> Optional[List[dict]]:
    if not path.exists():
        return None
    try:
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except json.JSONDecodeError:
        return None


def save_cached_items(path: Path, items: Sequence[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(items, f)


def prepare_line_series(
    timeline: Timeline, top_n: int
) -> Tuple[List[str], List[str], Dict[str, List[int]]]:
    top_tags = [tag for tag, _ in timeline.totals.most_common(top_n)]
    labels: List[str] = []
    series: Dict[str, List[int]] = {tag: [] for tag in top_tags}

    for month_key in timeline.months:
        year_str, month_str = month_key.split("-")
        labels.append(f"{calendar.month_abbr[int(month_str)]} {year_str}")
        counts = timeline.monthly.get(month_key, Counter())
        for tag in top_tags:
            value = int(counts.get(tag, 0))
            series[tag].append(value)

    return labels, top_tags, series


def apply_moving_average(
    series: Dict[str, Sequence[int]], window: int
) -> Dict[str, List[float]]:
    if window <= 1:
        return {tag: list(values) for tag, values in series.items()}

    smoothed: Dict[str, List[float]] = {}
    for tag, values in series.items():
        smoothed_values: List[float] = []
        for idx in range(len(values)):
            start = max(0, idx - window + 1)
            slice_values = values[start : idx + 1]
            smoothed_values.append(sum(slice_values) / len(slice_values))
        smoothed[tag] = smoothed_values
    return smoothed


def save_csv_summary(path: str, labels: Sequence[str], tags: Sequence[str], series: Dict[str, Sequence[int]]) -> None:
    import csv

    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["Month", *tags])
        for i, lbl in enumerate(labels):
            row = [lbl] + [series[t][i] for t in tags]
            writer.writerow(row)


def plot_line_chart(
    path: str,
    title: str,
    labels: Sequence[str],
    tags: Sequence[str],
    series: Dict[str, Sequence[int]],
    month_keys: Sequence[str],
) -> None:
    try:
        import matplotlib.pyplot as plt
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(
            "matplotlib is required for plotting. Install with `pip install matplotlib` and re-run."
        ) from exc

    x = list(range(len(labels)))

    with plt.xkcd():
        fig, ax = plt.subplots(figsize=(14, 6))

        cmap = plt.get_cmap("tab10")
        for idx, tag in enumerate(tags):
            values = list(series[tag])
            color = cmap(idx % cmap.N)
            ax.plot(
                x,
                values,
                linewidth=2.2,
                alpha=0.9,
                color=color,
            )
            ax.fill_between(
                x,
                values,
                alpha=0.06,
                color=color,
            )

            if not values:
                continue

            peak_idx = 0
            peak_val = values[0]
            for pos, val in enumerate(values[1:], start=1):
                if val > peak_val:
                    peak_idx = pos
                    peak_val = val

            x_pos = x[peak_idx]
            y_pos = peak_val
            y_offset = 0.03 * peak_val if peak_val else 0.5
            x_offset = -0.6 if peak_idx > 0 else 0.3
            display_tag = tag.replace("-", " ").title()

            ax.text(
                x_pos + x_offset,
                y_pos + y_offset,
                display_tag,
                fontsize=13,
                color=color,
                ha="right" if peak_idx > 0 else "left",
                va="bottom",
                fontweight="bold",
            )

        january_positions = [idx for idx, key in enumerate(month_keys) if key.endswith("-01")]
        january_labels = [labels[idx] for idx in january_positions]

        if january_positions:
            ax.set_xticks(january_positions, january_labels, rotation=45, ha="right")
        else:
            ax.set_xticks(x, labels, rotation=45, ha="right")

        for spine in ("top", "right"):
            ax.spines[spine].set_visible(False)

        ax.set_ylabel("Paper bookmarked")
        ax.set_title(title, pad=20)
        ax.tick_params(axis="y", labelleft=False)
        fig.tight_layout()
        fig.patch.set_alpha(0.0)
        ax.patch.set_alpha(0.0)
        fig.savefig(path, dpi=220, transparent=True)
        plt.close(fig)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Visualize research interest changes over a range of years based on Zotero tags."
        )
    )
    parser.add_argument(
        "--start-year",
        type=int,
        default=2018,
        help="Start year (inclusive, default: 2018)",
    )
    parser.add_argument(
        "--end-year",
        type=int,
        default=2025,
        help="End year (inclusive, default: 2025)",
    )
    parser.add_argument("--top-n", type=int, default=8, help="Top N tags to show (default: 8)")
    parser.add_argument(
        "--out",
        default=None,
        help="Output image path (PNG). Defaults to interest_trends_{start_year}_{end_year}.png",
    )
    parser.add_argument("--csv", default=None, help="Optional CSV summary output path")
    parser.add_argument(
        "--cache",
        default=None,
        help="Optional cache file path for Zotero items (JSON). Defaults to interest_items_{start_year}_{end_year}.json",
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Force refetch from Zotero even if cache file exists",
    )
    parser.add_argument(
        "--smooth-window",
        type=int,
        default=3,
        help="Apply trailing moving-average smoothing with this window (months). Use 1 to disable.",
    )

    parser.add_argument("--library-id", help="Numeric Zotero library ID (falls back to ZOTERO_LIBRARY_ID)")
    parser.add_argument(
        "--library-type",
        choices=("user", "group"),
        help="Library type (defaults to ZOTERO_LIBRARY_TYPE or 'user')",
    )
    parser.add_argument("--api-key", help="Zotero API key (falls back to ZOTERO_API_KEY)")
    parser.add_argument("--page-size", type=int, default=DEFAULT_PAGE_SIZE, help="Zotero API page size (default: 100, max 100)")
    parser.add_argument("--verbose", action="store_true", help="Print progress details")
    return parser.parse_args()


def fetch_items_for_range(
    client: ZoteroClient, start_year: int, end_year: int, verbose: bool = False
) -> List[dict]:
    items: List[dict] = []
    start = 0
    while True:
        batch = client.fetch_items_sorted_by_date_added(start, client.page_size)
        if not batch:
            break

        start += len(batch)
        if verbose:
            print(f"Fetched {start} items so far…")

        stop = False
        for it in batch:
            added = parse_iso_datetime(it.get("data", {}).get("dateAdded"))
            if not added:
                continue
            year = added.year
            if year > end_year:
                continue
            if year < start_year:
                stop = True
                continue
            items.append(it)

        if stop:
            break

    return items


def main() -> None:
    args = parse_args()

    if args.end_year < args.start_year:
        raise SystemExit("--end-year must be greater than or equal to --start-year")

    top_n = max(1, args.top_n)
    smooth_window = max(1, args.smooth_window)

    api_key = args.api_key or get_environment_value("ZOTERO_API_KEY")
    if not api_key:
        raise SystemExit("Set ZOTERO_API_KEY or pass --api-key.")

    raw_library_id = args.library_id or get_environment_value("ZOTERO_LIBRARY_ID")
    if not raw_library_id:
        raise SystemExit("Set ZOTERO_LIBRARY_ID or pass --library-id.")

    library_id = normalize_library_id(raw_library_id)

    library_type = (
        args.library_type or get_environment_value("ZOTERO_LIBRARY_TYPE") or "user"
    )

    cache_path = Path(
        args.cache
        or f"interest_items_{args.start_year}_{args.end_year}.json"
    )

    range_items: Optional[List[dict]] = None
    if not args.refresh:
        cached = load_cached_items(cache_path)
        if cached is not None:
            range_items = cached
            if args.verbose:
                print(
                    f"Loaded {len(range_items)} items from cache {cache_path}"
                )

    if range_items is None:
        client = ZoteroClient(library_id, library_type, api_key, args.page_size)

        if args.verbose:
            print(f"Fetching items for {args.start_year}-{args.end_year}…")

        try:
            range_items = fetch_items_for_range(
                client, args.start_year, args.end_year, verbose=args.verbose
            )
        except ZoteroAPIError as exc:
            raise SystemExit(str(exc)) from exc

        save_cached_items(cache_path, range_items)
        if args.verbose:
            print(f"Cached {len(range_items)} items to {cache_path}")

    if not range_items:
        print(f"No items found between {args.start_year} and {args.end_year}.")
        return

    timeline = build_timeline(range_items, args.start_year, args.end_year)
    labels, tags, series = prepare_line_series(timeline, top_n)
    smoothed_series = apply_moving_average(series, smooth_window)

    if not tags:
        print("No tag data available to plot in the requested range.")
        return

    out_path = (
        args.out or f"interest_trends_{args.start_year}_{args.end_year}.png"
    )
    title = (
        f"Research Interest Trends"
    )
    plot_line_chart(out_path, title, labels, tags, smoothed_series, timeline.months)

    if args.csv:
        save_csv_summary(args.csv, labels, tags, smoothed_series)

    print(f"Saved visualization to {out_path}.")
    if args.csv:
        print(f"Saved CSV summary to {args.csv}.")


if __name__ == "__main__":
    main()
