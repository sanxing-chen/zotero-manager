Usage

- Ensure environment variables are set: `ZOTERO_API_KEY`, `ZOTERO_LIBRARY_ID`, and optionally `ZOTERO_LIBRARY_TYPE` (`user` or `group`).
- Install dependencies in your environment (inside your virtualenv):
  - `pip install -e .` (ensures `matplotlib` is available)

Visualize research interest changes for the current year based on tags and date added:

- Generate a stacked area chart PNG and optional CSV summary:
  - `python visualize_interests.py --year 2025 --top-n 8 --out interest_trends_2025.png --csv interest_trends_2025.csv`

Flags

- `--year` Target year (defaults to current year)
- `--top-n` Number of top tags to show before aggregating the rest into “Other” (default: 8)
- `--out` Output PNG path (default: `interest_trends_{year}.png`)
- `--csv` Optional CSV summary output path
