from __future__ import annotations

import argparse
import json
import os
import re
import sys
from typing import Any, Dict, List, Optional, Sequence

import requests
from openai import OpenAI
from requests import Response
from requests.exceptions import RequestException


API_ROOT = "https://api.zotero.org"
DEFAULT_OPENAI_MODEL = "gpt-5-nano"
DEFAULT_PAGE_SIZE = 100


class ZoteroAPIError(RuntimeError):
    """Raised when the Zotero API returns an error response."""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Automatically tag recent Zotero items using an OpenAI model."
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
        "--openai-api-key",
        help="OpenAI API key (falls back to OPENAI_API_KEY).",
    )
    parser.add_argument(
        "--openai-model",
        default=DEFAULT_OPENAI_MODEL,
        help=f"OpenAI model to use (default: {DEFAULT_OPENAI_MODEL}).",
    )
    parser.add_argument(
        "--temperature",
        type=float,
        default=None,
        help="Temperature for OpenAI completions (omit to use model default).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=10,
        help="Number of most-recent items to process (default: 10).",
    )
    parser.add_argument(
        "--offset",
        type=int,
        default=0,
        help="Skip this many most-recent items before processing (default: 0).",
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
        help="Show proposed tags without updating Zotero.",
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


def format_creators(creators: Sequence[dict]) -> str:
    formatted: List[str] = []
    for creator in creators:
        last = creator.get("lastName") or ""
        first = creator.get("firstName") or ""
        if first and last:
            formatted.append(f"{first} {last}")
        elif last:
            formatted.append(last)
        elif first:
            formatted.append(first)
    return ", ".join(formatted)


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

    def fetch_recent_top_items(self, limit: int) -> List[dict]:
        items: List[dict] = []
        start = 0
        while len(items) < limit:
            remaining = limit - len(items)
            batch_size = min(self.page_size, remaining)
            params = {
                "sort": "dateModified",
                "direction": "desc",
                "start": str(start),
                "limit": str(batch_size),
            }
            response = self._request("GET", "items/top", params=params)
            batch = response.json()
            if not batch:
                break
            items.extend(batch)
            if len(batch) < batch_size:
                break
            start += len(batch)
        disallowed = {"attachment", "note"}
        return [
            item
            for item in items
            if item.get("data", {}).get("itemType") not in disallowed
        ][:limit]

    def update_item_tags(self, item: dict, new_tags: Sequence[str]) -> Optional[str]:
        data = json.loads(json.dumps(item.get("data", {})))

        unique_tags: List[str] = []
        seen: set[str] = set()
        for tag in new_tags:
            cleaned = tag.strip() if isinstance(tag, str) else ""
            if not cleaned:
                continue
            if cleaned.lower() in seen:
                continue
            unique_tags.append(cleaned)
            seen.add(cleaned.lower())

        formatted_tags = [{"tag": tag} for tag in unique_tags]
        existing_formatted = data.get("tags", []) if isinstance(data.get("tags"), list) else []

        if existing_formatted == formatted_tags:
            return None

        data["tags"] = formatted_tags

        headers = {
            "If-Unmodified-Since-Version": str(item.get("version", 0)),
            "Content-Type": "application/json",
        }
        response = self._request(
            "PUT",
            f"items/{item['key']}",
            headers=headers,
            json_body=data,
        )
        return response.headers.get("Last-Modified-Version")


def build_item_context(item: dict) -> str:
    data = item.get("data", {})
    lines: List[str] = []
    title = data.get("title") or "(Untitled)"
    lines.append(f"Title: {title}")

    creators = format_creators(data.get("creators", []))
    if creators:
        lines.append(f"Authors: {creators}")

    publication = data.get("publicationTitle") or data.get("proceedingsTitle")
    if publication:
        lines.append(f"Publication: {publication}")

    date = data.get("date") or data.get("year")
    if date:
        lines.append(f"Date: {date}")

    abstract = data.get("abstractNote")
    if abstract:
        lines.append("Abstract:")
        lines.append(abstract.strip())

    return "\n".join(lines)


def item_has_tags(item: dict) -> bool:
    data = item.get("data", {})
    tags = data.get("tags")
    if not isinstance(tags, list):
        return False
    for tag in tags:
        if isinstance(tag, dict) and tag.get("tag"):
            return True
        if isinstance(tag, str) and tag.strip():
            return True
    return False


class OpenAITagger:
    def __init__(
        self,
        api_key: str,
        model: str,
        temperature: Optional[float],
        verbose: bool = False,
    ) -> None:
        self.client = OpenAI(api_key=api_key)
        self.model = model
        self.temperature = temperature
        self.verbose = verbose

    def generate_tags(self, item: dict) -> List[str]:
        prompt = build_item_context(item)
        messages = [
            {
                "role": "system",
                "content": [
                    {
                        "type": "input_text",
                        "text": (
                            "You are an assistant that assigns concise topical tags to academic papers. "
                            "Return 3-6 short tags that organize the paper by topic, such as 'reinforcement-learning', 'self-improvement', 'fake-news-detection', 'information-seeking'... "
                            "If it includes disciplines other than computer science, include them as well, such as 'social-science' or 'economics'... "
                            "Avoid too generic tags, such as 'large-language-models', 'machine-learning', 'artificial-intelligence'... "
                            "Avoid personal names and respond with a JSON array of strings only."
                        ),
                    }
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_text",
                        "text": prompt,
                    }
                ],
            },
        ]

        request_kwargs = {
            "model": self.model,
            "input": messages,
        }
        if self.temperature is not None:
            request_kwargs["temperature"] = self.temperature

        try:
            response = self.client.responses.create(**request_kwargs)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"OpenAI request failed: {exc}") from exc

        content = self._extract_response_text(response)
        tags = self._parse_tags(content)

        if self.verbose and not tags:
            print("  [debug] Raw OpenAI response:")
            print(f"  {content}")

        return tags

    @staticmethod
    def _extract_response_text(response: Any) -> str:
        text = getattr(response, "output_text", None)
        if isinstance(text, str) and text.strip():
            return text.strip()

        output = getattr(response, "output", None)
        parts: List[str] = []
        if isinstance(output, list):
            for item in output:
                if isinstance(item, dict):
                    content = item.get("content")
                    if isinstance(content, list):
                        for block in content:
                            if isinstance(block, dict):
                                if block.get("type") == "output_text" and block.get("text"):
                                    parts.append(str(block["text"]))
                                elif block.get("type") == "text" and block.get("text"):
                                    parts.append(str(block["text"]))
                                elif block.get("type") == "text" and block.get("value"):
                                    parts.append(str(block["value"]))
                            elif isinstance(block, str):
                                parts.append(block)
                elif isinstance(item, str):
                    parts.append(item)

        if parts:
            return "\n".join(part.strip() for part in parts if part).strip()

        if hasattr(response, "choices"):
            choices = getattr(response, "choices")
            if isinstance(choices, list) and choices:
                choice = choices[0]
                message = choice.get("message") if isinstance(choice, dict) else None
                if isinstance(message, dict):
                    content = message.get("content")
                    if isinstance(content, str):
                        return content.strip()

        return ""

    @staticmethod
    def _parse_tags(content: str) -> List[str]:
        if not content:
            return []

        parsed: Any
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError:
            match = re.search(r"\[(.*)\]", content, flags=re.DOTALL)
            if match:
                try:
                    parsed = json.loads(f"[{match.group(1)}]")
                except json.JSONDecodeError:
                    parsed = None
            else:
                parsed = None

        tags: List[str] = []
        if isinstance(parsed, list):
            for item in parsed:
                if isinstance(item, str):
                    value = item.strip()
                    if value:
                        tags.append(value)

        if tags:
            return tags

        quoted = re.findall(r'"([^"\n]+)"', content)
        for candidate in quoted:
            cleaned = candidate.strip()
            if cleaned:
                tags.append(cleaned)

        if tags:
            return tags[:6]

        fallback = re.split(r"[\n,;+]", content)
        for candidate in fallback:
            cleaned = candidate.strip().strip("-•*")
            if cleaned:
                tags.append(cleaned)

        return tags[:6]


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

    openai_api_key = args.openai_api_key or get_environment_value("OPENAI_API_KEY")
    if not openai_api_key:
        raise SystemExit("Set OPENAI_API_KEY or pass --openai-api-key.")

    zotero_client = ZoteroClient(library_id, library_type, api_key, args.page_size)
    tagger = OpenAITagger(
        openai_api_key,
        args.openai_model,
        args.temperature,
        verbose=args.verbose,
    )

    limit = max(args.limit, 0)
    offset = max(args.offset, 0)

    if limit == 0:
        print("Nothing to do (limit is 0).")
        return

    total_needed = limit + offset
    try:
        items = zotero_client.fetch_recent_top_items(total_needed)
    except ZoteroAPIError as exc:
        raise SystemExit(str(exc)) from exc

    if offset:
        items = items[offset : offset + limit]
    else:
        items = items[:limit]

    if not items:
        print("No items found to process.")
        return

    processed = 0
    updated = 0

    for item in items:
        if processed >= limit:
            break

        item_key = item.get("key", "")
        title = item.get("data", {}).get("title") or "(Untitled)"
        print(f"Processing {title} [{item_key}]...")

        if item_has_tags(item):
            print("  Skipped because item already has tags.")
            processed += 1
            continue

        try:
            llm_tags = tagger.generate_tags(item)
        except RuntimeError as exc:
            print(f"  Skipped due to OpenAI error: {exc}")
            continue

        if args.dry_run:
            if llm_tags:
                print(f"  Suggested tags (dry run): {', '.join(llm_tags)}")
            else:
                print("  Suggested tags (dry run): [none] — existing tags would be cleared.")
        else:
            try:
                new_version = zotero_client.update_item_tags(item, llm_tags)
            except ZoteroAPIError as exc:
                print(f"  Failed to update tags: {exc}")
            else:
                if new_version is None:
                    if llm_tags:
                        print("  Tags already up to date; no change needed.")
                    else:
                        print("  Tags already cleared; no change needed.")
                else:
                    updated += 1
                    if llm_tags:
                        print(f"  Updated tags (version {new_version}).")
                    else:
                        print(f"  Cleared all tags (version {new_version}).")

        processed += 1

    print(f"Finished. Processed {processed} item(s); updated {updated}.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
