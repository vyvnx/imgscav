imgscav
=======

build image datasets from a search query.
scrapes google + bing images, downloads in parallel, filters and dedups.

```
  query ─▶ playwright ─▶ google ──┐
                        bing ────┴─▶ urls ─▶ aiohttp (24 workers)
                                                │
                    size · aspect · format ◀────┘
                                │
                  sha256 + phash dedup ─▶ images/ + manifest.csv
```


run
---

```sh
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m playwright install chromium

python main.py --query "red fox" --limit 300
python main.py --queries-file queries.txt --by-query-subdir --out ./dataset
```


options
-------

```
--limit N               max images per query          300
--workers N             concurrent downloads          24
--min-width/height      drop small images             256
--min-ar / --max-ar     aspect ratio window w/h       0.25 / 4.0
--allowed-formats       jpg jpeg png webp
--batch-size N          download in sequential chunks
--show                  watch the browser work
```


output
------

every download, kept or rejected, lands in `manifest.csv`:

```
timestamp, query, engine, status, file_path, source_url,
content_type, width, height, format, sha256, phash, error
```

the manifest is reloaded on start, so re-runs skip anything already seen,
including near-duplicates caught by perceptual hash.


note
----

for research and personal datasets. respect the search engines' terms and
the image owners' rights.
