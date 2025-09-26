from __future__ import annotations

import argparse
import os
import sys
from typing import Dict, List, Optional

import requests
from requests import Response
from requests.exceptions import RequestException
from urllib.parse import quote

from pyzotero import zotero

API_ROOT = "https://api.zotero.org"
DEFAULT_PAGE_SIZE = 100


class ZoteroAPIError(RuntimeError):
    """Raised when the Zotero API returns an error response."""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "List all Zotero tags and delete those used by fewer than K items."
        )
    )

    parser.add_argument(
        "--library-id",
        help="Numeric Zotero library ID (falls back to ZOTERO_LIBRARY_ID).",
    )
    parser.add_argument(
        "--library-type",
        choices=("user", "group"),
        help="Library type (defaults to ZOTERO_LIBRARY_TYPE or 'user').",
    )
    parser.add_argument(
        "--api-key",
        help="Zotero API key (falls back to ZOTERO_API_KEY).",
    )
    parser.add_argument(
        "-k",
        "--min-items",
        type=int,
        default=2,
        help="Delete tags used by fewer than this many items (default: 2).",
    )
    parser.add_argument(
        "--page-size",
        type=int,
        default=DEFAULT_PAGE_SIZE,
        help="Zotero API page size (default: 100, max 100).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show which tags would be deleted without making changes.",
    )
    parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Do not prompt for confirmation before deleting tags.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Print extra debugging details.",
    )

    return parser.parse_args()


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
        self._zot = zotero.Zotero(library_id, library_type, api_key)

    @property
    def base_url(self) -> str:
        return f"{API_ROOT}/{self.library_type}s/{self.library_id}"

    def _request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, str]] = None,
        headers: Optional[Dict[str, str]] = None,
        json_body: Optional[dict] = None,
    ) -> Response:
        url = f"{self.base_url}/{path.lstrip('/')}"
        try:
            response = self.session.request(
                method,
                url,
                params=params,
                headers=headers,
                json=json_body,
                timeout=30,
            )
        except RequestException as exc:
            raise ZoteroAPIError(f"Failed to reach Zotero API: {exc}") from exc
        if response.status_code >= 400:
            message = response.text.strip() or response.reason
            raise ZoteroAPIError(
                f"Zotero API error {response.status_code} for {url}: {message}"
            )
        return response

    def fetch_all_tags(self) -> List[dict]:
        tags: List[dict] = []
        start = 0
        while True:
            params = {
                "start": str(start),
                "limit": str(self.page_size),
                # include numItems in meta by default
                "sort": "title",
            }
            response = self._request("GET", "tags", params=params)
            batch = response.json()
            if not batch:
                break
            tags.extend(batch)
            if len(batch) < self.page_size:
                break
            start += len(batch)
        return tags

    def get_library_version(self) -> Optional[str]:
        # Use a cheap request to retrieve the latest library version header
        response = self._request("GET", "items", params={"limit": "1"})
        return response.headers.get("Last-Modified-Version")


def main() -> None:
    args = parse_args()

    api_key = args.api_key or get_environment_value("ZOTERO_API_KEY")
    if not api_key:
        raise SystemExit("Set ZOTERO_API_KEY or pass --api-key.")

    raw_library_id = args.library_id or get_environment_value("ZOTERO_LIBRARY_ID")
    if not raw_library_id:
        raise SystemExit("Set ZOTERO_LIBRARY_ID or pass --library-id.")

    library_id = normalize_library_id(raw_library_id)

    library_type = (
        args.library_type
        or get_environment_value("ZOTERO_LIBRARY_TYPE")
        or "user"
    )

    min_items = max(0, int(args.min_items))

    client = ZoteroClient(library_id, library_type, api_key, args.page_size)

    try:
        all_tags = client.fetch_all_tags()
    except ZoteroAPIError as exc:
        raise SystemExit(str(exc)) from exc

    # Normalize tag objects and count usage
    normalized: List[dict] = []
    for t in all_tags:
        # Handle either {"tag": "foo"} or {"name": "foo"}
        name = t.get("tag") or t.get("name") or ""
        count = None
        meta = t.get("meta")
        if isinstance(meta, dict):
            count = meta.get("numItems")
        if count is None:
            # Fallback: treat as 0 if meta not present
            count = 0
        normalized.append({"tag": name, "count": int(count)})

    # Decide which tags to delete
    to_delete = [t for t in normalized if t["tag"] and t["count"] < min_items]

    print(f"Found {len(normalized)} tag(s) total.")
    print(
        f"Tags with fewer than {min_items} item(s): {len(to_delete)}"
    )

    if not to_delete:
        print("Nothing to delete.")
        return

    if args.dry_run:
        print("Dry run: the following tags would be deleted:")
        for t in to_delete:
            print(f"  - {t['tag']} (items: {t['count']})")
        return

    if not args.yes:
        print("About to delete these tags:")
        for t in to_delete:
            print(f"  - {t['tag']} (items: {t['count']})")
        resp = input("Proceed? [y/N]: ").strip().lower()
        if resp not in {"y", "yes"}:
            print("Aborted.")
            return

    # Fetch the latest library version for conditional delete
    try:
        version = str(int(client.get_library_version()) + 1)
    except ZoteroAPIError:
        version = None
    
    for i in range(0, len(to_delete), 50):
        client._zot.delete_tags(*[t["tag"] for t in to_delete[i:i+50]])

    print(f"Finished. Deleted {len(to_delete)} tag(s).")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)

