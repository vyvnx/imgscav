#!/usr/bin/env python3
# pip install playwright aiohttp pillow imagehash tqdm
# python -m playwright install

import argparse
import asyncio
import csv
import hashlib
import io
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple
from urllib.parse import quote_plus, urlparse

import aiohttp
from PIL import Image, UnidentifiedImageError
import imagehash
from tqdm import tqdm
from playwright.async_api import async_playwright, TimeoutError as PWTimeout

from logger import logger

# ------------------------- const -------------------------

DEFAULT_HEADERS = {
    "user-agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "accept": "*/*",
}

ALLOWED_FORMATS_DEFAULT = {"jpg", "jpeg", "png", "webp"}
GOOGLE_IMG_THUMB = "img.YQ4gaf"
GOOGLE_SIDEPANEL_IMG = "img.sFlh5c"
BING_TILE = "a.iusc"

MANIFEST_FIELDS = [
    "timestamp","query","engine","status","file_path","source_url",
    "content_type","width","height","format","sha256","phash","error",
]

# ------------------------- utils -------------------------
def now_iso() -> str:
    return datetime.datetime.now(datetime.UTC) + "Z"

def file_ext_from_ct(ct: str) -> str:
    ct = (ct or "").lower()
    if "png" in ct: return ".png"
    if "webp" in ct: return ".webp"
    return ".jpg"

def guess_ext(url: str) -> Optional[str]:
    p = urlparse(url).path.lower()
    for ext in (".jpg",".jpeg",".png",".webp"):
        if p.endswith(ext): return ext
    return None

def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()

def aspect_ok(w: int, h: int, min_ar: float, max_ar: float) -> bool:
    if w <= 0 or h <= 0: return False
    ar = w / h
    return min_ar <= ar <= max_ar

def mkdirs(p: Path):
    p.mkdir(parents=True, exist_ok=True)

def chunked(it, n):
    if n <= 0:
        yield list(it); return
    buf = []
    for x in it:
        buf.append(x)
        if len(buf) == n:
            yield buf; buf = []
    if buf: yield buf

# ------------------------- manifest -------------------------

class Manifest:
    def __init__(self, path: Path):
        self.path = path
        self._sha: Set[str] = set()
        self._ph: Set[str] = set()
        self._load()

    def _load(self):
        if not self.path.exists(): return
        try:
            with self.path.open("r", newline="", encoding="utf-8") as f:
                rdr = csv.DictReader(f)
                for r in rdr:
                    if r.get("sha256"): self._sha.add(r["sha256"])
                    if r.get("phash"): self._ph.add(r["phash"])
        except Exception:
            logger.log("warn: manifest read failed, continuing")

    def has_sha(self, d: str) -> bool: return d in self._sha
    def has_ph(self, p: str) -> bool: return p in self._ph

    def append(self, rows: List[Dict]):
        new = not self.path.exists()
        with self.path.open("a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=MANIFEST_FIELDS)
            if new: w.writeheader()
            for r in rows:
                w.writerow(r)
                if r.get("sha256"): self._sha.add(r["sha256"])
                if r.get("phash"): self._ph.add(r["phash"])

# ------------------------- engines -------------------------

async def google_urls(page, query: str, limit: int, max_scrolls: int = 30) -> List[str]:
    logger.log(f"[google] start query='{query}' limit={limit} max_scrolls={max_scrolls}")
    q = quote_plus(query)
    url = f"https://www.google.com/search?hl=en&tbm=isch&q={q}"

    try:
        logger.log(f"[google] goto {url}")
        await page.goto(url, wait_until="domcontentloaded")
        logger.log("[google] page loaded")
    except Exception as e:
        logger.log(f"[google] error on goto: {e}")
        return []

    # consent (best-effort)
    try:
        logger.log("[google] checking consent dialog")
        for label in ["accept all","i agree","aceitar tudo","eu concordo","accept"]:
            btn = page.get_by_role("button", name=re.compile(rf"^{label}$", re.I))
            if await btn.count() > 0:
                logger.log(f"[google] clicking consent '{label}'")
                await btn.first.click()
                await page.wait_for_load_state("networkidle", timeout=5000)
                break
    except Exception as e:
        logger.log(f"[google] consent skip ({e})")
        

    try:
        await page.wait_for_selector(GOOGLE_IMG_THUMB, timeout=6000)
        logger.log("[google] thumbnails selector ready")
    except PWTimeout:
        logger.log("[google] timeout waiting thumbnails")

    found, seen = [], set()
    scrolls = 0
    while len(found) < limit and scrolls <= max_scrolls:
        logger.log(f"[google] scroll {scrolls} found={len(found)}")
        thumbs = await page.query_selector_all(GOOGLE_IMG_THUMB)
        logger.log(f"[google] found {len(thumbs)} thumbs")

        for t in thumbs[:4]:
            try:
                await t.scroll_into_view_if_needed()
                await t.click(timeout=800)
                await page.wait_for_timeout(120)
            except Exception:
                pass

        # side panel images
        side = await page.evaluate(
            f"() => Array.from(document.querySelectorAll('{GOOGLE_SIDEPANEL_IMG}')).map(img => img.src || img.getAttribute('data-iurl') || '')"
        )
        logger.log(f"[google] side panel urls {len(side)}")
        for u in side:

            if u and u.startswith("http") and u not in seen:
                seen.add(u); found.append(u)
                if len(found) % 10 == 0:
                    logger.log(f"[google] collected {len(found)} so far")
                if len(found) >= limit: break

        # grid images
        grid = await page.evaluate(
            f"() => Array.from(document.querySelectorAll('{GOOGLE_IMG_THUMB}')).map(img => img.src || img.getAttribute('data-src') || img.getAttribute('data-iurl') || '')"
        )
        logger.log(f"[google] grid urls {len(grid)}")
        for u in grid:

            if u and u.startswith("http") and u not in seen:
                seen.add(u); found.append(u)
                if len(found) % 10 == 0:
                    logger.log(f"[google] collected {len(found)} so far")
                if len(found) >= limit: break

        if len(found) >= limit:
            logger.log(f"[google] reached limit {len(found)}")
            break

        await page.keyboard.press("End")
        await page.wait_for_timeout(250)
        scrolls += 1

        try:
            more = page.get_by_role("button", name=re.compile(r"(show more results|mais resultados|more results)", re.I))
            if await more.count() > 0:
                logger.log("[google] clicking 'show more results'")
                await more.first.click()
                await page.wait_for_timeout(250)
        except Exception:
            pass

    logger.log(f"[google] done total={len(found)}")
    return found[:limit]

async def bing_urls(page, query: str, limit: int, max_pages: int = 30) -> List[str]:
    logger.log(f"[bing] start query='{query}' limit={limit} max_pages={max_pages}")
    q = quote_plus(query)
    url = f"https://www.bing.com/images/search?q={q}&form=HDRSC3&first=1&tsc=ImageBasicHover"

    try:
        logger.log(f"[bing] goto {url}")
        await page.goto(url, wait_until="domcontentloaded")
        logger.log("[bing] page loaded")
    except Exception as e:
        logger.log(f"[bing] error on goto: {e}")
        return []

    found, seen = [], set()
    pages = 0

    while len(found) < limit and pages < max_pages:
        logger.log(f"[bing] page_cycle {pages} found={len(found)}")

        try:
            await page.wait_for_selector(BING_TILE, timeout=6000)
            logger.log("[bing] tiles ready")
        except PWTimeout:
            logger.log("[bing] timeout waiting tiles")

        metas = await page.eval_on_selector_all(
            BING_TILE, "els => els.map(a => a.getAttribute('m'))"
        )
        logger.log(f"[bing] meta blobs {len(metas)}")

        added_this_cycle = 0
        for m in metas:
            if not m:
                continue
            try:
                d = json.loads(m)
                u = d.get("murl") or d.get("turl")
                if u and u.startswith("http") and u not in seen:
                    seen.add(u)
                    found.append(u)
                    added_this_cycle += 1
                    if len(found) % 10 == 0:
                        logger.log(f"[bing] collected {len(found)} so far")
                    if len(found) >= limit:
                        logger.log(f"[bing] reached limit {len(found)}")
                        break
            except Exception:
                # malformed blob; skip
                continue

        logger.log(f"[bing] added_this_cycle {added_this_cycle}")

        if len(found) >= limit:
            break

        await page.keyboard.press("End")
        await page.wait_for_timeout(650)
        pages += 1

    logger.log(f"[bing] done total={len(found)}")
    return found[:limit]

# ------------------------- downloader -------------------------

class Downloader:
    def __init__(self, out_dir: Path, manifest: Manifest, allowed: Set[str],
                 min_w: int, min_h: int, min_ar: float, max_ar: float,
                 workers: int = 16, timeout: int = 20, retries: int = 2,
                 by_query_subdir: bool = False):
        self.out = out_dir
        self.manifest = manifest
        self.allowed = {e.lower() for e in allowed}
        self.min_w, self.min_h = min_w, min_h
        self.min_ar, self.max_ar = min_ar, max_ar
        self.workers, self.timeout, self.retries = workers, timeout, retries
        self.by_query_subdir = by_query_subdir

    async def _fetch(self, sess: aiohttp.ClientSession, url: str):
        attempt, last = 0, None
        while attempt <= self.retries:
            try:
                async with sess.get(url, timeout=self.timeout, allow_redirects=True) as r:
                    if r.status != 200: raise RuntimeError(f"http {r.status}")
                    return await r.read(), r.headers.get("content-type","")
            except Exception as e:
                last = str(e); attempt += 1
                await asyncio.sleep(min(1.2 * attempt, 4))
        return None, last

    def _check(self, b: bytes):
        try:
            im = Image.open(io.BytesIO(b)); im.load()
            fmt = (im.format or "").lower()
            w, h = im.size
            if w < self.min_w or h < self.min_h: return None, "too_small", f"{w}x{h}"
            if not aspect_ok(w, h, self.min_ar, self.max_ar): return None, "bad_aspect", f"{w}x{h}"
            ext_map = {"jpeg":"jpg","jpg":"jpg","png":"png","webp":"webp"}
            ext = ext_map.get(fmt)
            if not ext or ext not in self.allowed: return None, "bad_format", fmt
            return im, ext, None
        except UnidentifiedImageError:
            return None, "unidentified", None
        except Exception as e:
            return None, "decode_error", str(e)

    def _hashes(self, b: bytes, im: Image.Image) -> Tuple[str,str]:
        return sha256_bytes(b), str(imagehash.phash(im))

    def _path(self, query: str, idx: int, ext: str) -> Path:
        base = self.out / query if self.by_query_subdir else self.out
        mkdirs(base)
        return base / f"{query.replace(' ','_')}_{idx:06d}.{ext}"

    async def _download_chunk(self, query: str, engine: str, urls: List[str]) -> Tuple[int,int]:
        ok, total = 0, 0
        rows: List[Dict] = []
        sem = asyncio.Semaphore(self.workers)
        async with aiohttp.ClientSession(headers=DEFAULT_HEADERS) as sess:
            pbar = tqdm(total=len(urls), desc=f"dl[{query}/{engine}]", unit="img", leave=False)

            async def one(idx: int, url: str):
                nonlocal ok, total
                async with sem:
                    total += 1
                    ts = now_iso()
                    row = {"timestamp":ts,"query":query,"engine":engine,"status":"error",
                           "file_path":"","source_url":url,"content_type":"",
                           "width":"","height":"","format":"","sha256":"","phash":"","error":""}

                    data, meta = await self._fetch(sess, url)
                    if data is None:
                        row["error"] = f"fetch:{meta}"; rows.append(row); pbar.update(1); return
                    row["content_type"] = meta or ""

                    im, ext_or_reason, extra = self._check(data)
                    if im is None:
                        row["error"] = f"invalid:{ext_or_reason}:{extra or ''}"; rows.append(row); pbar.update(1); return

                    sha, ph = self._hashes(data, im)
                    if self.manifest.has_sha(sha) or self.manifest.has_ph(ph):
                        row["error"] = "dup"; rows.append(row); pbar.update(1); return

                    w,h = im.size
                    row["width"], row["height"] = str(w), str(h)
                    row["format"], row["sha256"], row["phash"] = ext_or_reason, sha, ph

                    ext = f".{ext_or_reason}" if ext_or_reason else (guess_ext(url) or file_ext_from_ct(meta))
                    path = self._path(query, idx, (ext or ".jpg").lstrip("."))
                    try:
                        with path.open("wb") as f: f.write(data)
                        row["file_path"] = str(path); row["status"] = "ok"; ok += 1
                    except Exception as e:
                        row["error"] = f"write:{e}"

                    rows.append(row); pbar.update(1)

            await asyncio.gather(*[asyncio.create_task(one(i+1, u)) for i,u in enumerate(urls)])
            pbar.close()
        self.manifest.append(rows)
        logger.log(f"[downloader] wrote {len([r for r in rows if r['status']=='ok'])} / {len(rows)} rows to manifest for '{query}/{engine}'")
        return ok, total

    async def download_many(self, query: str, engine: str, urls: List[str],
                            batch_size: int = 0, sleep_between: float = 0.0) -> Tuple[int,int]:
        if batch_size <= 0:
            logger.log(f"[downloader] start {query}/{engine} items={len(urls)}")
            return await self._download_chunk(query, engine, urls)

        total_ok, total_try = 0, 0
        total_batches = (len(urls)+batch_size-1)//batch_size
        for i, chunk in enumerate(chunked(urls, batch_size), start=1):
            logger.log(f"[downloader] {query}/{engine} batch {i}/{total_batches} size={len(chunk)}")
            ok, tot = await self._download_chunk(query, engine, chunk)
            total_ok += ok; total_try += tot
            if sleep_between > 0:
                await asyncio.sleep(sleep_between)
        logger.log(f"[downloader] done {query}/{engine} ok={total_ok} tried={total_try}")
        return total_ok, total_try

# ------------------------- orchestrator -------------------------

async def collect_urls(page, query: str, limit: int) -> List[Tuple[str, str]]:
    logger.log(f"[collect] start query='{query}' limit={limit}")
    pairs, seen = [], set()

    # try google
    try:
        logger.log("[collect] calling google")
        g = await google_urls(page, query, limit)
        logger.log(f"[collect] google returned {len(g)} urls")
    except Exception as e:
        logger.log(f"[collect] google error: {e}")
        g = []

    for u in g:
        if u not in seen:
            seen.add(u)
            pairs.append(("google", u))
            if len(pairs) % 10 == 0:
                logger.log(f"[collect] google collected {len(pairs)} so far")
        if len(pairs) >= limit:
            logger.log(f"[collect] reached limit with google ({len(pairs)})")
            return pairs

    # try bing
    try:
        logger.log("[collect] calling bing")
        b = await bing_urls(page, query, limit)
        logger.log(f"[collect] bing returned {len(b)} urls")
    except Exception as e:
        logger.log(f"[collect] bing error: {e}")
        b = []

    for u in b:
        if u not in seen:
            seen.add(u)
            pairs.append(("bing", u))
            if len(pairs) % 10 == 0:
                logger.log(f"[collect] bing collected {len(pairs)} so far")
        if len(pairs) >= limit:
            logger.log(f"[collect] reached limit with bing ({len(pairs)})")
            break

    logger.log(f"[collect] done total={len(pairs)}")
    return pairs[:limit]

async def run_once(args):
    out = Path(args.out); mkdirs(out)
    manifest = Manifest(out / "manifest.csv")

    queries: List[str] = []
    if args.query: queries.append(args.query.strip())
    if args.queries_file:
        with open(args.queries_file, "r", encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if s: queries.append(s)
    queries = list(dict.fromkeys(queries))
    if not queries:
        logger.log("err: no queries"); sys.exit(2)

    async with async_playwright() as p:
        launch_args = ["--disable-dev-shm-usage", "--no-sandbox"]
        if args.disable_gpu:
            launch_args.append("--disable-gpu")

        browser = await p.chromium.launch(
            headless=not args.show,
            slow_mo=250 if args.show else 0,
            args=launch_args
        )
        context = await browser.new_context(
            viewport={"width": 1420, "height": 950},
            user_agent=DEFAULT_HEADERS["user-agent"],
        )
        page = await context.new_page()
        await context.route("**/*", lambda route, req: (
            route.abort() if req.resource_type in {"font","stylesheet","media"} else route.continue_()
        ))
        page.on("framenavigated", lambda frame: None)  
        page.set_default_timeout(15000)

        logger.log(f"[playwright] chromium ui: {'on' if args.show else 'off'} gpu: {'off' if args.disable_gpu else 'on'}")
        logger.log(f"[playwright] output dir: {out}")

        dl = Downloader(
            out_dir=out, manifest=manifest, allowed=set(e.lower() for e in args.allowed_formats),
            min_w=args.min_width, min_h=args.min_height, min_ar=args.min_ar, max_ar=args.max_ar,
            workers=args.workers, timeout=args.timeout, retries=args.retries, by_query_subdir=args.by_query_subdir
        )

        tot_ok, tot_seen = 0, 0
        for q in queries:
            logger.log(f"[collect] query: {q} (limit {args.limit})")
            pairs = await collect_urls(page, q, args.limit)
            logger.log(f"[collect] pairs gathered: {len(pairs)}")
            by = {"google": [], "bing": []}
            for eng,u in pairs: by.setdefault(eng,[]).append(u)
            for eng, urls in by.items():
                if not urls: continue
                ok, tried = await dl.download_many(
                    q, eng, urls, batch_size=args.batch_size, sleep_between=args.sleep_between_batches
                )
                tot_ok += ok; tot_seen += tried

        await context.close(); await browser.close()

    logger.log(f"done: ok {tot_ok} / tried {tot_seen}")
    logger.log(f"out: {out}")
    logger.log(f"manifest: {out / 'manifest.csv'}")

# ------------------------- cli -------------------------

def build_parser():
    p = argparse.ArgumentParser(description="dataset image scraper (playwright)")
    gq = p.add_mutually_exclusive_group(required=True)
    gq.add_argument("--query", type=str, help="one query")
    gq.add_argument("--queries-file", type=str, help="file with one query per line")

    p.add_argument("--limit", type=int, default=300, help="max images per query (combined)")
    p.add_argument("--out", type=str, default="./images", help="output dir")
    p.add_argument("--by-query-subdir", action="store_true", help="store per-query subdir")

    p.add_argument("--workers", type=int, default=24, help="concurrent downloads")
    p.add_argument("--timeout", type=int, default=20, help="http timeout sec")
    p.add_argument("--retries", type=int, default=2, help="download retries")

    p.add_argument("--min-width", type=int, default=256, help="min width")
    p.add_argument("--min-height", type=int, default=256, help="min height")
    p.add_argument("--min-ar", type=float, default=0.25, help="min aspect ratio w/h")
    p.add_argument("--max-ar", type=float, default=4.0, help="max aspect ratio w/h")
    p.add_argument("--allowed-formats", type=str, nargs="+", default=list(ALLOWED_FORMATS_DEFAULT),
                   help="allowed: jpg jpeg png webp")

    p.add_argument("--show", action="store_true", help="show browser ui")
    p.add_argument("--disable-gpu", action="store_true", help="force disable gpu in chromium")
    p.add_argument("--batch-size", type=int, default=0, help="sequential batch size (e.g., 50)")
    p.add_argument("--sleep-between-batches", type=float, default=0.0, help="sleep seconds between batches")
    return p

def main():
    args = build_parser().parse_args()
    try:
        asyncio.run(run_once(args))
    except KeyboardInterrupt:
        logger.log("stopped")

if __name__ == "__main__":
    main()