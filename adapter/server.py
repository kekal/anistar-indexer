"""Turns AniStar into a flat list of releases for Jackett.

A Jackett definition reads one page per search, but AniStar search returns titles and keeps the
torrents of the episodes on the page of each title. This service follows the links and answers in JSON:
  GET /search?q=...       one item per torrent
  GET /download/<id>      the .torrent file
"""
import html
import json
import os
import re
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, wait
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SITE = os.environ.get("SITE_URL", "https://v16.astar.bz").rstrip("/")
CACHE = Path(os.environ.get("CACHE_DIR", "/cache"))
MAX_TITLES = int(os.environ.get("MAX_TITLES", "5"))    # titles opened per search
LATEST_PER_TITLE = 3                                   # torrents per title in the feed without a query
NAMES_BUDGET = float(os.environ.get("NAMES_BUDGET", "25"))  # seconds for reading .torrent files
PAGE_TTL = 600
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/140.0 Safari/537.36"
UNITS = {"kb": 2**10, "mb": 2**20, "gb": 2**30, "tb": 2**40}

requests_to_site = ThreadPoolExecutor(4)  # the most requests the site gets at once
pages = {}


def log(*words):
    print(*words, file=sys.stderr, flush=True)


def fetch(path):
    request = urllib.request.Request(urllib.parse.urljoin(SITE + "/", path), headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=20) as response:
        return response.read()


def page(path):
    saved = pages.get(path)
    if saved and time.time() - saved[0] < PAGE_TTL:
        return saved[1]
    text = fetch(path).decode("cp1251", "replace")
    for old in [key for key, value in list(pages.items()) if time.time() - value[0] >= PAGE_TTL]:
        pages.pop(old, None)
    pages[path] = (time.time(), text)
    return text


def bdecode(data, i=0):
    kind = data[i:i + 1]
    if kind == b"i":
        end = data.index(b"e", i)
        return int(data[i + 1:end]), end + 1
    if kind in (b"l", b"d"):
        items, i = [], i + 1
        while data[i:i + 1] != b"e":
            item, i = bdecode(data, i)
            items.append(item)
        return (items if kind == b"l" else dict(zip(items[::2], items[1::2]))), i + 1
    colon = data.index(b":", i)
    end = colon + 1 + int(data[i:colon])
    return data[colon + 1:end], end


def torrent_file(torrent_id):
    """The .torrent never changes under the same id, so it is kept forever."""
    saved = CACHE / f"{torrent_id}.torrent"
    if saved.exists():
        return saved.read_bytes()
    data = fetch(f"/engine/gettorrent.php?id={torrent_id}")
    if b"4:info" not in data:
        raise ValueError(f"torrent {torrent_id}: the site did not return a .torrent file")
    part = saved.with_suffix(f".{threading.get_ident()}.part")
    part.write_bytes(data)
    part.replace(saved)
    return data


def torrent_info(torrent_id):
    info = bdecode(torrent_file(torrent_id))[0][b"info"]
    size = info.get(b"length") or sum(item[b"length"] for item in info[b"files"])
    return info[b"name"].decode("utf-8", "replace"), size


def find_titles(text):
    found = re.findall(r'class="title_left"><a href="([^"]+\.html)"\s*>([^<]+)', text)
    return [(urllib.parse.urlparse(link).path, html.unescape(name).strip()) for link, name in found]


def search_titles(words):
    # The site reads the query as windows-1251.
    story = urllib.parse.quote_plus(words.encode("cp1251", "ignore"))
    return find_titles(page(f"/index.php?do=search&subaction=search&story={story}"))


def torrents_of(path, name):
    text = page(path)
    year = re.search(r"/filter/year/(\d{4})/", text)
    result = []
    for block in re.split(r'(?=<div id="torrent_\d+_info")', text)[1:]:
        torrent_id = re.search(r"gettorrent\.php\?id=(\d+)", block)
        label = re.search(r'class="info_d1">([^<]+?)\s*\(([\d.]+)\s*([KMGT]b)\)', block, re.I)
        date = re.search(r"Дата:\s*</b>\s*(\d{2})-(\d{2})-(\d{4})", block)
        if not (torrent_id and label and date):
            log("skipped a torrent with unknown markup on", path)
            continue

        def number(css):
            value = re.search(rf'class="{css}">\s*(\d+)', block)
            return int(value.group(1)) if value else 0

        text_label = html.unescape(label.group(1)).strip()
        episodes = re.match(r"Сери[яи]\s+(\d+)(?:\s*-\s*(\d+))?", text_label)
        first = int(episodes.group(1)) if episodes else None
        result.append({
            "id": int(torrent_id.group(1)),
            "label": text_label,
            "first": first,
            "last": int(episodes.group(2) or first) if episodes else None,
            "category": "movie" if text_label.startswith("Фильм") else "anime",
            "size": int(float(label.group(2)) * UNITS[label.group(3).lower()]),
            "date": f"{date.group(3)}-{date.group(2)}-{date.group(1)}",
            "seeders": number("li_distribute"),
            "leechers": number("li_swing"),
            "grabs": number("li_download"),
            "year": year.group(1) if year else "",
            "name": name,
            "details": SITE + path,
            "download": f"/download/{torrent_id.group(1)}",
        })
    return result


def split_query(query):
    """'Title S02E05' -> ('Title', 2, 5); 'Title S02' -> ('Title', 2, None)."""
    query = " ".join(query.split())
    match = re.search(r"\s*\bS(\d{1,2})(?:E(\d{1,4}))?\b", query, re.I)
    if not match:
        return query, None, None
    words = " ".join((query[:match.start()] + " " + query[match.end():]).split())
    return words, int(match.group(1)), int(match.group(2)) if match.group(2) else None


def release_title(item, file_name):
    """'[Anistar.org] Name [TV-2] - 05 [720p].mkv' -> '[AniStar] Name S02E05 [720p] [RUS]'."""
    numbers = ""
    if item["first"] is not None:
        numbers = f"{item['first']:02d}"
        if item["last"] != item["first"]:
            numbers += f"-{item['last']:02d}"
    if file_name:
        name = re.sub(r"^\[anistar[^\]]*\]\s*", "", file_name, flags=re.I)
        name = re.split(r"\s*\[TV-\d+\]|\s+-\s+\d|\s*\[\d{3,4}p\]", name, maxsplit=1, flags=re.I)[0]
        name = re.sub(r"\.(mkv|mp4|avi)$", "", name, flags=re.I).replace("\uff1a", ":").strip()
        quality = re.search(r"\b\d{3,4}p\b", file_name)
    else:
        parts = [part.strip() for part in item["name"].split(" / ")]
        name = next((part for part in parts if not re.search("[а-яё]", part, re.I)), parts[0])
        quality = None
    if item["category"] == "movie":
        note = " ".join(re.findall(r"\[[^\]]+\]", item["label"]))
        name = re.sub(rf"\s+-\s+{re.escape(note.strip('[]'))}$", "", name) if note else name
        title = " ".join(f"{name} {item['year']} {note}".split())
    elif not numbers:
        title = f"{name} - {item['label']}"
    elif item["season"] and item["season"] > 1:
        first, *last = numbers.split("-")
        title = f"{name} S{item['season']:02d}E{first}" + (f"-E{last[0]}" if last else "")
    else:
        title = f"{name} - {numbers}"
    return f"[AniStar] {title}" + (f" [{quality.group(0)}]" if quality else "") + " [RUS]"


def add_names(items):
    """The resolution and the season are written only in the .torrent. Newest first, until the time is out."""
    def read(item):
        if time.monotonic() < deadline:
            item["file"], item["size"] = torrent_info(item["id"])

    deadline = time.monotonic() + NAMES_BUDGET
    jobs = {requests_to_site.submit(read, item): item for item in items}
    wait(jobs)
    for job, item in jobs.items():
        if job.exception():
            log("torrent", item["id"], "not read:", job.exception())
        season = re.search(r"\[TV-(\d+)\]", item.get("file", ""), re.I)
        item["season"] = int(season.group(1)) if season else None
        item["title"] = release_title(item, item.get("file"))
    missing = sum("file" not in item for item in items)
    if missing:
        log(f"{missing} of {len(items)} titles have no resolution: their .torrent files were not read")


def search(query):
    words, season, episode = split_query(query)
    if words:
        titles = search_titles(words)
        # Sonarr adds the absolute number to the title of an anime. It is cut off only when the site
        # knows no title with it, so that "Kaiju No. 8" stays whole.
        number = re.search(r"^(.+?)\s+(\d{1,4})$", words)
        if not titles and number and episode is None:
            titles, episode = search_titles(number.group(1)), int(number.group(2))
        titles = titles[:MAX_TITLES]
    else:
        titles = find_titles(page("/"))
    titles = list(dict(titles).items())
    items = []
    for found in requests_to_site.map(lambda title: torrents_of(*title), titles):
        items += found if words else sorted(found, key=lambda item: -item["id"])[:LATEST_PER_TITLE]
    if episode is not None:
        items = [item for item in items if item["first"] is not None and item["first"] <= episode <= item["last"]]
    elif season is not None:
        items = [item for item in items if item["first"] is not None]
    items = sorted({item["id"]: item for item in items}.values(), key=lambda item: -item["id"])
    add_names(items)
    if season is not None:
        # Numbers on the site run through all seasons under [TV-1], so S02E05 must not get episode 5 of it.
        items = [item for item in items if (item["season"] or 1) == season]
    return items


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        started = time.monotonic()
        try:
            download = re.fullmatch(r"/download/(\d+)", url.path)
            if download:
                self.answer(200, "application/x-bittorrent", torrent_file(download.group(1)))
            elif url.path == "/search":
                query = urllib.parse.parse_qs(url.query).get("q", [""])[0]
                items = search(query)
                log(f"search {query!r}: {len(items)} releases, {time.monotonic() - started:.1f} s")
                self.answer(200, "application/json", json.dumps({"items": items}, ensure_ascii=False).encode())
            elif url.path == "/health":
                self.answer(200, "text/plain", b"ok")
            else:
                self.answer(404, "text/plain", b"not found")
        except Exception as error:  # Jackett shows the text of the answer to the person
            traceback.print_exc()
            self.answer(502, "text/plain; charset=utf-8", f"AniStar: {error}".encode())

    def answer(self, status, kind, body):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


if __name__ == "__main__":
    CACHE.mkdir(parents=True, exist_ok=True)
    log("serving", SITE)
    ThreadingHTTPServer(("0.0.0.0", 8000), Handler).serve_forever()
