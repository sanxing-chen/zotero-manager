Usage

- Set required environment variables: `ZOTERO_API_KEY`, `ZOTERO_LIBRARY_ID`, and optionally `ZOTERO_LIBRARY_TYPE` (`user` or `group`).
- Install dependencies with [uv](https://github.com/astral-sh/uv) (recommended fast Python package manager):
  - `uv pip install -e .`

Generate a multi-year visualization with smoothing, caching, and CSV export:

- `uv run python visualize_interests.py --start-year 2018 --end-year 2025 --top-n 8 --smooth-window 3 --out interest_trends_2018_2025.png --csv interest_trends_2018_2025.csv`

Useful flags

- `--start-year`, `--end-year` Inclusive year range to analyze (defaults 2018-2025)
- `--top-n` Number of tag curves to draw (default 8)
- `--smooth-window` Trailing moving-average window in months (default 3, set to 1 to disable)
- `--cache` Override the JSON cache path for Zotero items (defaults to `interest_items_{start}_{end}.json`)
- `--refresh` Force refetching from the Zotero API even if the cache exists
- `--out` Output PNG path (defaults to `interest_trends_{start}_{end}.png`)
- `--csv` Optional CSV summary output path

Other scripts for streamlined processing

- `main.py` automatically tags your most recent Zotero items with the help of OpenAI. Example:
  - `uv run python main.py --limit 15 --openai-model gpt-5-nano --dry-run`
- `prune_tags.py` lists all Zotero tags and optionally deletes low-usage ones to keep the library tidy. Example:
  - `uv run python prune_tags.py --min-items 3 --dry-run`

Tip: run the tag automation first (`main.py`), prune noisy tags if needed (`prune_tags.py`), then generate the interest visualization to see how topics evolve over time.
