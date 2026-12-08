#!/usr/bin/env python3
"""oiapeda: a tiny jukebox for your home Wi-Fi.

Run this on the computer that is connected to the speaker:

    python3 oiapeda.py

It opens the player page in your browser. Everyone else on the Wi-Fi scans the
QR code on that page, searches YouTube, adds songs and votes. Nobody logs in.

Standard library only. Works with Python 3.8 or newer.
"""

import argparse
import json
import os
import random
import re
import socket
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"

VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
TOKEN = re.compile(r"[A-Za-z0-9_-]{8,64}")
YOUTUBE_LINK = re.compile(
    r"(?:youtu\.be/|youtube\.com/(?:watch\?(?:\S*?&)?v=|shorts/|embed/|live/))([A-Za-z0-9_-]{11})"
)

# YouTube player error codes that mean "this video will never play in an embed":
# 100 is removed or private, 101 and 150 are "the owner does not allow embedding".
DEAD_VIDEO_ERRORS = {100, 101, 150}

# A guest still counts as being around for this long after their page was last
# open. Phones drop the connection when they lock, but their owner is still in
# the room and their votes should still count.
PRESENCE_SECONDS = 10 * 60

# How often an idle live connection gets a ping.
PING_SECONDS = 15


class Refused(Exception):
    """A request the jukebox turns down. The page turns `code` into a message."""

    def __init__(self, code, status=400):
        super().__init__(code)
        self.code = code
        self.status = status


# --------------------------------------------------------------------------
# The jukebox: every queue rule lives here, and nothing here touches the
# network, so the rules can be tested on their own.
# --------------------------------------------------------------------------


def blank_track():
    return {
        "id": "",
        "title": "",
        "channel": "",
        "duration": None,  # seconds, or None when unknown
        "votes": [],  # tokens of the guests who want it; empty means "not queued"
        "skips": [],  # tokens of the guests who asked to skip it while it plays
        "queued": 0,  # order it entered the queue, to break ties between equal votes
        "by": "",  # nickname of whoever added it
        "by_token": "",
        "plays": 0,
        "shuffled": False,  # already had its turn in the current Auto-DJ round
        "unplayable": False,  # YouTube refused to play it here
        "no_auto": False,  # the host told Auto-DJ to leave it alone
    }


class Jukebox:
    def __init__(self, path=None, auto_dj=True, max_per_person=0, rng=None):
        self.path = Path(path) if path else None
        self.auto_dj = auto_dj
        self.max_per_person = max_per_person
        self.rng = rng or random.Random()
        self.time = time.time  # replaceable in tests

        self.cond = threading.Condition()  # guards everything below
        self.version = 0  # goes up on every change and wakes the live connections
        self.tracks = {}  # video id -> track: the queue and the history together
        self.now = None  # video id of the song that should be playing
        self.seq = 0  # goes up every time a song starts
        self.auto = False  # the current song was picked by Auto-DJ
        self.paused = False
        self.clock = 0
        self.listeners = {}  # guest token -> number of open pages
        self.seen = {}  # guest token -> when their last page closed
        self.players = 0  # open player pages
        self._load()

    # ---- what guests do --------------------------------------------------

    def add(self, token, details, name=""):
        """Queue a song. If it is already queued or playing, this is a vote for it."""
        with self.cond:
            self._touch(token)
            track = self.tracks.get(details["id"])
            if track and track["unplayable"]:
                raise Refused("unplayable")
            if track and (track["votes"] or track["id"] == self.now):
                self._vote(track, token)
            else:
                waiting = sum(t["by_token"] == token for t in self.queue())
                if self.max_per_person and waiting >= self.max_per_person:
                    raise Refused("limit")
                if not track:
                    track = self.tracks[details["id"]] = blank_track()
                    track.update(
                        id=details["id"],
                        title=details["title"],
                        channel=details.get("channel", ""),
                        duration=details.get("duration"),
                    )
                self.clock += 1
                track.update(votes=[token], skips=[], queued=self.clock, by=name, by_token=token)
            if self.now is None:
                self._advance()
            self._changed()

    def vote(self, token, video_id):
        with self.cond:
            self._touch(token)
            self._vote(self._active(video_id), token)
            self._changed()

    def unvote(self, token, video_id):
        """Take a vote back. A waiting song with no votes left leaves the queue."""
        with self.cond:
            self._touch(token)
            track = self._active(video_id)
            if token in track["votes"]:
                track["votes"].remove(token)
            if video_id != self.now and not track["votes"]:
                self._retire(track)
            self._skip_if_due()
            self._changed()

    def request_skip(self, token, seq):
        """Ask to skip the song numbered `seq`. It goes once enough people ask."""
        with self.cond:
            self._touch(token)
            track = self.tracks.get(self.now)
            if not track or seq != self.seq:
                return  # that song is already over
            if token in track["votes"]:
                track["votes"].remove(token)  # you cannot want a song and want it gone
            if token not in track["skips"]:
                track["skips"].append(token)
            self._skip_if_due()
            self._changed()

    # ---- what the player page does ---------------------------------------

    def start(self):
        """The host pressed Start: make sure something is playing."""
        with self.cond:
            if self.now is None:
                self._advance()
                self._changed()

    def finished(self, seq, error=None, no_auto=False):
        """Song number `seq` ended, failed to play, or was skipped by the host."""
        with self.cond:
            track = self.tracks.get(self.now)
            if not track or seq != self.seq:
                return  # a late or repeated report about a song that is already over
            if error in DEAD_VIDEO_ERRORS:
                track["unplayable"] = True
            if no_auto:
                track["no_auto"] = True
            self._advance()
            self._changed()

    def set_paused(self, paused):
        with self.cond:
            if paused != self.paused:
                self.paused = paused
                self._changed(save=False)

    # ---- who is here -----------------------------------------------------

    def join(self, token, player=False):
        with self.cond:
            if player:
                self.players += 1
            else:
                self.listeners[token] = self.listeners.get(token, 0) + 1
                self.seen.pop(token, None)
            self._changed(save=False)

    def leave(self, token, player=False):
        with self.cond:
            if player:
                self.players -= 1
            else:
                self.listeners[token] -= 1
                if not self.listeners[token]:
                    del self.listeners[token]
                    self.seen[token] = self.time()
            self._changed(save=False)

    def settle(self):
        """Called now and then: as people drift away, a pending skip may become due."""
        with self.cond:
            if self._skip_if_due():
                self._changed()

    # ---- what the pages see ----------------------------------------------

    def details(self, video_id):
        """Title and length of a song the jukebox already knows, else None."""
        with self.cond:
            track = self.tracks.get(video_id)
            return {k: track[k] for k in ("id", "title", "channel", "duration")} if track else None

    def queue(self):
        """Waiting songs: most votes first, then whichever was queued first."""
        with self.cond:
            waiting = [t for t in self.tracks.values() if t["votes"] and t["id"] != self.now]
            return sorted(waiting, key=lambda t: (-len(t["votes"]), t["queued"]))

    def snapshot(self, token=""):
        """Everything a page needs to draw itself, from one guest's point of view."""
        with self.cond:

            def view(track):
                return {
                    "id": track["id"],
                    "title": track["title"],
                    "channel": track["channel"],
                    "duration": track["duration"],
                    "by": track["by"],
                    "votes": len(track["votes"]),
                    "voted": token in track["votes"],
                }

            state = {
                "now": None,
                "queue": [view(t) for t in self.queue()],
                "paused": self.paused,
                "player": self.players > 0,
                "listeners": len(self.listeners),
            }
            playing = self.tracks.get(self.now)
            if playing:
                state["now"] = dict(
                    view(playing),
                    seq=self.seq,
                    auto=self.auto,
                    skips=len(playing["skips"]),
                    skipped=token in playing["skips"],
                    needed=self._skips_needed(playing),
                )
            return state

    # ---- the rules -------------------------------------------------------

    def _active(self, video_id):
        """A song people can vote on: one that is waiting or playing."""
        track = self.tracks.get(video_id)
        if not track or not (track["votes"] or video_id == self.now):
            raise Refused("not_found", 404)
        return track

    def _vote(self, track, token):
        if token not in track["votes"]:
            track["votes"].append(token)
        if token in track["skips"]:
            track["skips"].remove(token)

    def _touch(self, token):
        """Doing anything counts as being around, even with no page connected."""
        if token not in self.listeners:
            self.seen[token] = self.time()

    def _around(self):
        """How many guests are here: page open now, or open a few minutes ago."""
        cutoff = self.time() - PRESENCE_SECONDS
        self.seen = {t: at for t, at in self.seen.items() if at >= cutoff and t not in self.listeners}
        return len(self.listeners) + len(self.seen)

    def _skips_needed(self, track):
        """The hub.rocks rule: one more skip request than the song has votes.

        Capped at the number of guests around, so votes left behind by people
        who went home cannot make a song impossible to skip.
        """
        return max(1, min(len(track["votes"]) + 1, self._around()))

    def _skip_if_due(self):
        track = self.tracks.get(self.now)
        if track and track["skips"] and len(track["skips"]) >= self._skips_needed(track):
            self._advance()
            return True
        return False

    def _retire(self, track):
        """Take a song out of the queue. Only songs that have played stay in the history."""
        track.update(votes=[], skips=[], by="", by_token="")
        if not track["plays"]:
            del self.tracks[track["id"]]

    def _advance(self):
        """Move on: the most-voted waiting song, else an Auto-DJ pick, else silence."""
        ended = self.tracks.get(self.now)
        if ended:
            self._retire(ended)
        self.now = None
        waiting = self.queue()
        upcoming = waiting[0] if waiting else None
        self.auto = False
        if not upcoming and self.auto_dj:
            upcoming = self._shuffle(skip=ended)
            self.auto = upcoming is not None
        self.paused = False
        if upcoming:
            self.now = upcoming["id"]
            self.seq += 1
            upcoming["plays"] += 1
            upcoming["shuffled"] = True

    def _shuffle(self, skip=None):
        """A random song from the history. Nothing repeats until all have had a turn."""
        pool = [
            t
            for t in self.tracks.values()
            if t["plays"] and not t["unplayable"] and not t["no_auto"] and t is not skip
        ]
        fresh = [t for t in pool if not t["shuffled"]]
        if not fresh:
            for track in pool:
                track["shuffled"] = False
            fresh = pool
        return self.rng.choice(fresh) if fresh else None

    # ---- remembering between runs ----------------------------------------

    def _changed(self, save=True):
        self.version += 1
        if save:
            self._save()
        self.cond.notify_all()

    def _save(self):
        if not self.path:
            return
        data = {
            "now": self.now,
            "seq": self.seq,
            "auto": self.auto,
            "clock": self.clock,
            "tracks": list(self.tracks.values()),
        }
        scratch = self.path.with_name(self.path.name + ".tmp")
        scratch.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(scratch, self.path)  # the old file is never left half-written

    def _load(self):
        if not self.path or not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            for saved in data["tracks"]:
                track = blank_track()
                track.update(saved)
                self.tracks[track["id"]] = track
            self.now = data.get("now") if data.get("now") in self.tracks else None
            self.seq = int(data.get("seq", 0))
            self.auto = bool(data.get("auto"))
            self.clock = int(data.get("clock", 0))
        except (ValueError, KeyError, TypeError, AttributeError) as problem:
            broken = self.path.with_name(self.path.name + ".broken")
            os.replace(self.path, broken)
            self.tracks, self.now = {}, None
            print(f"Could not read {self.path} ({problem}). Kept it as {broken.name}, starting empty.", file=sys.stderr)


# --------------------------------------------------------------------------
# YouTube
# --------------------------------------------------------------------------

BROWSER = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"


def fetch_json(url, body=None, timeout=8):
    headers = {"User-Agent": BROWSER, "Accept-Language": "en"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def innertube(endpoint, **body):
    """Call the API the YouTube website itself uses. No key needed, but unofficial."""
    body["context"] = {"client": {"clientName": "WEB", "clientVersion": "2.20250101.00.00", "hl": "en"}}
    return fetch_json(f"https://www.youtube.com/youtubei/v1/{endpoint}?prettyPrint=false", body)


def find_all(node, key):
    """Every value stored under `key`, however deep, in a decoded JSON document."""
    if isinstance(node, dict):
        for name, value in node.items():
            if name == key:
                yield value
            else:
                yield from find_all(value, key)
    elif isinstance(node, list):
        for item in node:
            yield from find_all(item, key)


def text_of(node):
    """YouTube writes text as {"simpleText": "..."} or {"runs": [{"text": "..."}]}."""
    if not isinstance(node, dict):
        return ""
    return node.get("simpleText") or "".join(run.get("text", "") for run in node.get("runs", []))


def clock_seconds(text):
    """'4:09' -> 249 and '1:02:03' -> 3723."""
    total = 0
    for part in text.split(":"):
        total = total * 60 + int(part)
    return total


def iso_seconds(text):
    """'PT4M9S' -> 249. Live streams come as 'P0D', which gives 0."""
    found = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", text or "")
    if not found:
        return 0
    days, hours, minutes, seconds = (int(part or 0) for part in found.groups())
    return ((days * 24 + hours) * 60 + minutes) * 60 + seconds


def read_search(document):
    """Pick the videos out of an innertube search response."""
    results = []
    for video in find_all(document, "videoRenderer"):
        length = text_of(video.get("lengthText"))
        if not VIDEO_ID.fullmatch(str(video.get("videoId"))) or not re.fullmatch(r"\d+(:\d+)+", length):
            continue  # live streams have no length, and they never end
        results.append(
            {
                "id": video["videoId"],
                "title": text_of(video.get("title")),
                "channel": text_of(video.get("ownerText") or video.get("longBylineText")),
                "duration": clock_seconds(length),
            }
        )
    return results


def search_keyless(query):
    return read_search(innertube("search", query=query, params="EgIQAQ=="))  # params: videos only


def search_official(query, key):
    """The official YouTube Data API. One search costs 101 of the 10,000 free daily units."""
    api = "https://www.googleapis.com/youtube/v3/"
    found = fetch_json(
        api
        + "search?"
        + urllib.parse.urlencode(
            {"part": "id", "type": "video", "videoEmbeddable": "true", "maxResults": 15, "q": query, "key": key}
        )
    )
    ids = [item["id"]["videoId"] for item in found.get("items", [])]
    if not ids:
        return []
    listed = fetch_json(
        api + "videos?" + urllib.parse.urlencode({"part": "snippet,contentDetails", "id": ",".join(ids), "key": key})
    )
    return read_official(listed, ids)


def read_official(document, order):
    results = {}
    for item in document.get("items", []):
        duration = iso_seconds(item["contentDetails"].get("duration"))
        if duration:
            results[item["id"]] = {
                "id": item["id"],
                "title": item["snippet"]["title"],
                "channel": item["snippet"].get("channelTitle", ""),
                "duration": duration,
            }
    return [results[video_id] for video_id in order if video_id in results]


def oembed(video_id):
    """Title and channel of one video, from YouTube's official oEmbed service.

    Refuses videos that do not exist or whose owner does not allow embedding,
    which is exactly the set the player page could not play.
    """
    watch = urllib.parse.quote(f"https://www.youtube.com/watch?v={video_id}", safe="")
    try:
        data = fetch_json(f"https://www.youtube.com/oembed?format=json&url={watch}")
    except urllib.error.HTTPError as problem:
        if problem.code in (401, 403):
            raise Refused("not_embeddable") from None
        if problem.code in (400, 404):
            raise Refused("not_found", 404) from None
        raise
    return {"id": video_id, "title": data.get("title") or video_id, "channel": data.get("author_name", "")}


def length_of(video_id):
    """Length in seconds of one video, or None if YouTube would not say."""
    try:
        return int(innertube("player", videoId=video_id)["videoDetails"]["lengthSeconds"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def video_id_in(text):
    """The video id, if `text` contains a YouTube link."""
    found = YOUTUBE_LINK.search(text)
    return found.group(1) if found else None


# --------------------------------------------------------------------------
# The app: the jukebox plus YouTube lookups, with a little caching.
# --------------------------------------------------------------------------


class Recent(dict):
    """A dict that forgets its oldest entries once it holds `limit` of them."""

    def __init__(self, limit):
        super().__init__()
        self.limit = limit
        self.lock = threading.Lock()

    def put(self, key, value):
        with self.lock:
            self.pop(key, None)
            self[key] = value
            while len(self) > self.limit:
                del self[next(iter(self))]


class Throttle:
    """Per caller: `burst` requests at once, refilled at `rate` per second."""

    def __init__(self, rate, burst):
        self.rate = rate
        self.burst = burst
        self.buckets = {}
        self.lock = threading.Lock()

    def allow(self, who):
        now = time.monotonic()
        with self.lock:
            left, then = self.buckets.get(who, (self.burst, now))
            left = min(self.burst, left + (now - then) * self.rate)
            allowed = left >= 1
            self.buckets[who] = (left - allowed, now)
            return allowed


def clean_name(name):
    """A nickname is short plain text: no control characters, no line breaks."""
    printable = "".join(ch if ch.isprintable() else " " for ch in str(name or ""))
    return " ".join(printable.split())[:20]


def lan_address():
    """This computer's address on the home network."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))  # sends nothing: it only picks the outgoing interface
            return probe.getsockname()[0]
        except OSError:
            return "127.0.0.1"


class App:
    def __init__(self, jukebox, port=8080, url=None, max_seconds=600, api_key=None):
        self.jukebox = jukebox
        self.port = port
        self.url = url
        self.max_seconds = max_seconds
        self.api_key = api_key
        self.known = Recent(2000)  # video id -> details, from recent searches
        self.searches = Recent(200)  # query -> (when, results)
        self.throttle = Throttle(rate=2, burst=10)
        self.verbose = False

    def join_url(self):
        """The address guests type or scan."""
        return self.url or f"http://{lan_address()}:{self.port}"

    def too_long(self, details):
        return bool(self.max_seconds and (details.get("duration") or 0) > self.max_seconds)

    def search(self, query):
        query = " ".join(query.split())[:100]
        if not query:
            return []
        cached = self.searches.get(query.lower())
        if cached and time.time() - cached[0] < 600:
            results = cached[1]
        else:
            pasted = video_id_in(query)
            if pasted:
                results = [self.lookup(pasted)]
            elif self.api_key:
                results = search_official(query, self.api_key)
            else:
                results = search_keyless(query)
            results = results[:12]
            for details in results:
                self.known.put(details["id"], details)
            self.searches.put(query.lower(), (time.time(), results))
        return [dict(details, too_long=self.too_long(details)) for details in results]

    def lookup(self, video_id):
        """Details of a video that did not come from a search, such as a pasted link."""
        details = oembed(video_id)
        details["duration"] = length_of(video_id)
        if details["duration"] == 0:
            raise Refused("live")
        self.known.put(video_id, details)
        return details

    def add(self, token, video_id, name):
        if not VIDEO_ID.fullmatch(video_id):
            raise Refused("bad_request")
        details = self.jukebox.details(video_id)  # it has been queued here before
        if details is None:
            details = self.known.get(video_id)
            try:
                if details:
                    oembed(video_id)  # refuses videos that cannot be embedded
                else:
                    details = self.lookup(video_id)
            except (OSError, ValueError):
                if not details:
                    raise Refused("search_failed", 502) from None
                # YouTube did not answer the check. Let the song in: if it turns
                # out to be unplayable, the player page skips it.
        if self.too_long(details):
            raise Refused("too_long")
        self.jukebox.add(token, details, clean_name(name))


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
}


def on_this_computer(address, host_header):
    """True for a browser on the host computer that asked for localhost.

    This is the whole "host login": only the computer running the jukebox can
    open the player page or control playback. Checking the Host header as well
    stops a web page elsewhere from reaching the player by pointing its own
    name at 127.0.0.1.
    """
    name = (host_header or "").rsplit(":", 1)[0].lower()
    local = address.startswith("127.") or address in ("::1", "::ffff:127.0.0.1")
    return local and name in ("localhost", "127.0.0.1", "[::1]")


def drop_dead_peers(connection, seconds=30):
    """Have the kernel close a connection whose phone vanished without a goodbye (Linux only)."""
    if hasattr(socket, "TCP_USER_TIMEOUT"):
        connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT, seconds * 1000)


class Handler(BaseHTTPRequestHandler):
    server_version = "oiapeda"
    protocol_version = "HTTP/1.1"
    timeout = 30  # a connection that says nothing for this long is dropped

    def do_GET(self):
        self.close_connection = True
        self.streaming = False
        address = urllib.parse.urlsplit(self.path)
        self.query = dict(urllib.parse.parse_qsl(address.query))
        parts = [part for part in address.path.split("/") if part]
        try:
            self.route(self.command, parts)
        except Refused as refusal:
            self.send_error_code(refusal.code, refusal.status)
        except OSError:
            pass  # the browser went away mid-answer
        except Exception:
            traceback.print_exc()
            self.send_error_code("server", 500)

    do_POST = do_DELETE = do_GET

    def send_error_code(self, code, status):
        if self.streaming:
            return  # a live connection has no way to carry an error answer
        try:
            self.send_json({"error": code}, status)
        except OSError:
            pass

    def route(self, method, parts):
        app = self.server.app
        jukebox = app.jukebox
        if method == "GET":
            if not parts:
                return self.send_file("index.html")
            if parts == ["player"]:
                return self.send_file("player.html") if self.is_host() else self.redirect("/")
            if len(parts) == 2 and parts[0] == "static":
                return self.send_file(parts[1])
            if parts == ["api", "events"]:
                return self.stream()
            if parts == ["api", "search"]:
                if not app.throttle.allow(self.client_address[0]):
                    raise Refused("slow_down", 429)
                try:
                    results = app.search(self.query.get("q", ""))
                except (OSError, ValueError, KeyError, TypeError):  # YouTube is down or changed its answer
                    raise Refused("search_failed", 502) from None
                return self.send_json({"results": results})
            raise Refused("not_found", 404)

        body = self.read_body()  # read it before refusing anything, so the answer is not lost
        if parts[:1] != ["api"]:
            raise Refused("not_found", 404)
        # Every change must carry the X-Token header. Besides saying who is
        # asking, it means a form on some other website cannot send changes.
        token = self.headers.get("X-Token") or ""
        if not TOKEN.fullmatch(token):
            raise Refused("bad_request")
        rest = parts[1:]
        if method == "POST" and rest == ["tracks"]:
            app.add(token, str(body.get("id")), body.get("name"))
        elif method == "POST" and len(rest) == 3 and rest[0] == "tracks" and rest[2] == "vote":
            jukebox.vote(token, rest[1])
        elif method == "DELETE" and len(rest) == 3 and rest[0] == "tracks" and rest[2] == "vote":
            jukebox.unvote(token, rest[1])
        elif method == "POST" and rest == ["skip"]:
            jukebox.request_skip(token, body.get("seq"))
        elif method == "POST" and rest in (["player", "start"], ["player", "next"], ["player", "status"]):
            if not self.is_host():
                raise Refused("forbidden", 403)
            if rest[1] == "start":
                jukebox.start()
            elif rest[1] == "next":
                error = body.get("error")
                jukebox.finished(
                    body.get("seq"),
                    error=error if isinstance(error, int) else None,
                    no_auto=body.get("no_auto") is True,
                )
            else:
                jukebox.set_paused(body.get("paused") is True)
        else:
            raise Refused("not_found", 404)
        self.send_json({"ok": True})

    def is_host(self):
        return on_this_computer(self.client_address[0], self.headers.get("Host"))

    def read_body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 <= length <= 4096:
                self.rfile.read(max(0, min(length, 65536)))
                raise ValueError
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            raise Refused("bad_request") from None
        if not isinstance(body, dict):
            raise Refused("bad_request")
        return body

    def stream(self):
        """A live connection: send this guest the state every time it changes."""
        jukebox = self.server.app.jukebox
        token = self.query.get("token", "")
        if not TOKEN.fullmatch(token):
            raise Refused("bad_request")
        player = self.query.get("role") == "player" and self.is_host()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.streaming = True
        drop_dead_peers(self.connection)
        jukebox.join(token, player)
        sent = -1
        try:
            while True:
                with jukebox.cond:
                    jukebox.cond.wait_for(lambda: jukebox.version != sent, timeout=PING_SECONDS)
                    changed = jukebox.version != sent
                    sent = jukebox.version
                    state = jukebox.snapshot(token) if changed else None
                if state:
                    if player:
                        state["join_url"] = self.server.app.join_url()
                    self.wfile.write(b"data: " + json.dumps(state).encode() + b"\n\n")
                else:
                    jukebox.settle()
                    self.wfile.write(b"event: ping\ndata: \n\n")
        finally:
            jukebox.leave(token, player)

    def send_file(self, name):
        kind = CONTENT_TYPES.get(Path(name).suffix)
        if not kind or name not in os.listdir(STATIC):  # only files that really are in static/
            raise Refused("not_found", 404)
        self.send_bytes((STATIC / name).read_bytes(), kind)

    def send_json(self, data, status=200):
        self.send_bytes(json.dumps(data).encode(), "application/json", status)

    def send_bytes(self, body, kind, status=200):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def redirect(self, where):
        self.send_response(302)
        self.send_header("Location", where)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def log_message(self, format, *args):
        if self.server.app.verbose:
            super().log_message(format, *args)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, address, app):
        super().__init__(address, Handler)
        self.app = app


def main():
    parser = argparse.ArgumentParser(description="A tiny jukebox for your home Wi-Fi.")
    parser.add_argument("--port", type=int, default=8080, help="port to listen on (default 8080)")
    parser.add_argument("--bind", default="0.0.0.0", help="address to listen on (default: every interface)")
    parser.add_argument("--url", help="address to show in the QR code, if the detected one is wrong")
    parser.add_argument("--max-minutes", type=float, default=10, help="longest song allowed; 0 for no limit (default 10)")
    parser.add_argument("--max-per-person", type=int, default=0, help="songs one guest may have waiting; 0 for no limit (default)")
    parser.add_argument("--no-auto-dj", action="store_true", help="stay silent when the queue runs out")
    parser.add_argument("--no-browser", action="store_true", help="do not open the player page")
    parser.add_argument("--data", default=str(ROOT / "data.json"), help="file that keeps the queue and history")
    parser.add_argument("--verbose", action="store_true", help="log every request")
    args = parser.parse_args()

    jukebox = Jukebox(args.data, auto_dj=not args.no_auto_dj, max_per_person=args.max_per_person)
    app = App(
        jukebox,
        port=args.port,
        url=args.url,
        max_seconds=int(args.max_minutes * 60),
        api_key=os.environ.get("YOUTUBE_API_KEY") or None,
    )
    app.verbose = args.verbose
    try:
        server = Server((args.bind, args.port), app)
    except OSError as problem:
        sys.exit(f"Could not listen on port {args.port}: {problem}. Try another one with --port.")

    player_url = f"http://localhost:{args.port}/player"
    print("oiapeda is running.\n")
    print(f"  Player, on this computer:  {player_url}")
    print(f"  Guests, on the same Wi-Fi: {app.join_url()}")
    print(f"  Search: {'YouTube Data API key' if app.api_key else 'no key needed'}")
    print("\nPress Ctrl+C to stop.", flush=True)
    if not args.no_browser:
        threading.Timer(0.5, webbrowser.open, [player_url]).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
