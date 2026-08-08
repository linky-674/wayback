#!/usr/bin/env python3
"""SoundCloud archive helper -- recovers metadata for deleted tracks.

WHAT THIS DOES
  Reads the list of targets that came with it. For each one it asks the Internet
  Archive (web.archive.org) for its stored copy of a SoundCloud page, and pulls
  the track details out of that saved copy. Many of these tracks no longer exist
  on SoundCloud at all -- the archive is the only place the information survives.

WHAT IT SENDS, AND WHERE
  Recovered track details go to a Discord channel, in batches, as gzipped JSON.
  Nothing else leaves your machine. It also keeps its own copy next to itself, so
  you can read exactly what was sent. It contacts three hosts and no others; it
  prints them when it starts.

WHAT IT NEEDS
  Python 3.8+. Nothing to install. No account, no password, no API key.

HOW TO RUN
  Put this file and your chunk_*.txt.gz in the same folder, then:
      python sc_wayback_helper.py --worker w07
  Stop any time with Ctrl+C -- it saves as it goes and resumes where it left off.

IT IS DELIBERATELY SLOW
  About one page every 1.5 seconds, two at a time. The archive slows down
  requests from anyone who pushes harder, so going faster gets less done, not
  more. Expect roughly 1,500 pages an hour. Leaving it running overnight is the
  intended way to use it.
"""
import argparse, gzip, html, io, json, os, re, signal, sys, threading, time
import urllib.error, urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
WB = "https://web.archive.org/web/{ts}id_/{url}"
UA = {"User-Agent": "sc-archive-volunteer/1.0 (metadata recovery)",
      "Accept-Encoding": "gzip"}

# Every host this program will ever contact. Printed at startup so you can check
# the claim against what it does.
CONTACTS = [
    ("raw.githubusercontent.com", "downloads your list of pages"),
    ("web.archive.org", "downloads the archived pages -- the actual work"),
    ("discord.com", "sends recovered track details back"),
]

REPO_RAW = "https://raw.githubusercontent.com/linky-674/wayback/main"

WEBHOOK_BAKED = ""


def _resolve_webhook():
    """Prefer webhook.txt sitting next to this script.

    Keeping the address out of the source is what lets the published copy of this
    file be BYTE-IDENTICAL to the one you were sent -- so you can diff them and
    the diff is empty. A URL compiled into the source would make that impossible.
    """
    p = HERE / "webhook.txt"
    if p.exists():
        s = p.read_text(encoding="utf-8", errors="replace").strip()
        if s.startswith("https://"):
            return s
    return "" if WEBHOOK_BAKED.startswith("__") else WEBHOOK_BAKED


WEBHOOK = _resolve_webhook()

WORKERS = 2          # deliberately not configurable: see the note above
DELAY   = 1.2
BATCH   = 1000       # records per upload; ~275 KB gzipped
HEARTBEAT_EVERY = 500
MAX_UPLOAD = 7 * 1024 * 1024      # Discord's ceiling is 10 MiB; stay clear of it
STOP = threading.Event()


# --- parser, copied from wayback_fetch.py at build time ---

HYDRATION_RE = re.compile(r"__sc_hydration\s*=\s*(\[.*?\])\s*;", re.S)


META_RE = re.compile(
    r'<meta[^>]+?(?:property|name)\s*=\s*["\']([^"\']+)["\'][^>]*?content\s*=\s*["\']([^"\']*)["\']',
    re.I)


META_REV_RE = re.compile(
    r'<meta[^>]+?content\s*=\s*["\']([^"\']*)["\'][^>]*?(?:property|name)\s*=\s*["\']([^"\']+)["\']',
    re.I)


LD_RE = re.compile(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', re.S | re.I)


TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)


CANON_RE = re.compile(r'<link[^>]+rel=["\']canonical["\'][^>]+href=["\']([^"\']+)', re.I)


BUFFER_RE = re.compile(r"bufferTracks\.push\((\{.*?\})\)\s*;", re.S)


BOOTSTRAP_RE = re.compile(r"(?:bootstrapData|SC\.Bootstrap(?:\.data)?)\s*=\s*(\[.*?\]|\{.*?\})\s*;", re.S)


TRACKID_RE = re.compile(r"soundcloud(?::|%3A)tracks(?::|%3A)(\d+)|/tracks/(\d+)")


def _loads(s):
    try:
        return json.loads(s)
    except Exception:
        return None


def extract(body: bytes, url: str, ctype: str = ""):
    """Every metadata blob found in one archived body, kept verbatim."""
    src, notes = {}, []
    # api captures are json outright -- no html parsing to do
    head = body[:1].decode("latin-1", "replace") if body else ""
    if head in "{[" or "json" in (ctype or "").lower():
        j = _loads(body.decode("utf-8", "replace"))
        if j is not None:
            src["api_json"] = j
            return src, ["api_json"]

    txt = body.decode("utf-8", "replace")

    m = HYDRATION_RE.search(txt)
    if m:
        h = _loads(m.group(1))
        if isinstance(h, list):
            got = {}
            for d in h:
                if not isinstance(d, dict):
                    continue
                k = d.get("hydratable")
                # DENYLIST, not an allowlist. An allowlist silently drops any
                # hydratable we failed to anticipate -- `webProfiles` alone
                # carries the artist's linked Twitter/Bandcamp/website, which is
                # real metadata we would never have known we were discarding.
                # Only genuine viewer-session noise is excluded, and even then
                # the KEY is recorded below so nothing is unknowable.
                if k and k not in ("anonymousId", "geoip", "features",
                                   "experiments", "privacySettings",
                                   "trackingBrowserTabId", "abTests"):
                    got.setdefault(k, []).append(d.get("data"))
            if got:
                src["hydration"] = got
                notes.append("hydration:" + ",".join(sorted(got)))
            # every hydratable name seen, including the excluded ones, so a
            # future reader can tell what was on the page and never has to
            # guess whether something was missing or merely absent
            src["hydration_kinds"] = sorted(
                {d.get("hydratable") for d in h
                 if isinstance(d, dict) and d.get("hydratable")})
        else:
            notes.append("hydration_unparsed")

    metas = {}
    for k, v in META_RE.findall(txt):
        metas[k.lower()] = v
    for v, k in META_REV_RE.findall(txt):        # attribute order varies by era
        metas.setdefault(k.lower(), v)
    tw = {k: v for k, v in metas.items() if k.startswith("twitter:")}
    og = {k: v for k, v in metas.items()
          if k.startswith(("og:", "music:", "al:", "soundcloud:"))}
    # everything not already filed under twitter:/og:, verbatim. apple-itunes-app
    # carries the app deep link (which embeds the track id), and fb:/al: tags
    # carry more. Filtering to three known names threw the rest away.
    other = {k: v for k, v in metas.items() if not k.startswith(("twitter:",))
             and not k.startswith(("og:", "music:", "al:", "soundcloud:"))}
    if tw:
        src["twitter"] = tw
        notes.append("twitter")
    if og:
        src["og"] = og
        notes.append("og")
    if other:
        src["meta"] = other

    lds = [x for x in (_loads(s.strip()) for s in LD_RE.findall(txt)) if x is not None]
    if lds:
        src["jsonld"] = lds
        notes.append("jsonld")

    bufs = [x for x in (_loads(s) for s in BUFFER_RE.findall(txt)) if x is not None]
    if bufs:
        src["legacy_buffer"] = bufs
        notes.append("legacy_buffer")
    bm = BOOTSTRAP_RE.search(txt)
    if bm:
        b = _loads(bm.group(1))
        if b is not None:
            src["legacy_bootstrap"] = b
            notes.append("legacy_bootstrap")

    t = TITLE_RE.search(txt)
    if t:
        src.setdefault("meta", {})["html_title"] = re.sub(r"\s+", " ", t.group(1)).strip()[:300]
    c = CANON_RE.search(txt)
    if c:
        src.setdefault("meta", {})["canonical"] = c.group(1)
    return src, notes


def normalise(src: dict, url: str):
    """A flat best-effort view. The verbatim blobs stay in `sources` regardless.

    Preference order is hydration > api_json > og/twitter, because the first two
    are SoundCloud's own objects while the meta tags are display strings that
    have already been truncated and html-escaped for sharing.
    """
    out = {}
    snd = None
    if "hydration" in src and src["hydration"].get("sound"):
        snd = src["hydration"]["sound"][0]
    elif isinstance(src.get("api_json"), dict) and src["api_json"].get("kind") == "track":
        snd = src["api_json"]
    if isinstance(snd, dict):
        for k in ("id", "title", "description", "genre", "tag_list", "duration",
                  "created_at", "display_date", "release_date", "license",
                  "permalink_url", "artwork_url", "waveform_url", "playback_count",
                  "likes_count", "reposts_count", "comment_count", "download_count",
                  "downloadable", "streamable", "sharing", "secret_token", "state",
                  "monetization_model", "label_name", "user_id", "public"):
            if snd.get(k) is not None:
                out[k] = snd[k]
        pm = snd.get("publisher_metadata")
        if isinstance(pm, dict):
            for k in ("isrc", "artist", "album_title", "publisher", "upc_or_ean",
                      "writer_composer", "explicit", "contains_music"):
                if pm.get(k) is not None:
                    out[f"pm_{k}"] = pm[k]
        u = snd.get("user")
        if isinstance(u, dict):
            for k, dst in (("id", "user_id"), ("username", "username"),
                           ("permalink", "user_permalink"),
                           ("followers_count", "user_followers"),
                           ("full_name", "user_full_name"),
                           ("city", "user_city"), ("country_code", "user_country")):
                if u.get(k) is not None:
                    out[dst] = u[k]

    # Pre-2014 pages carry no hydration and no api json, but SC.bufferTracks
    # holds the same facts under different names -- and it is the ONLY source
    # for the oldest material, which is also the most deleted (§5: a 2018
    # capture is 29.5% gone today, and these are older still). Skipping it threw
    # away id, duration, waveform, privacy state and the secret token on 16 of
    # the first 30 dead tracks fetched.
    if not snd:
        legacy = None
        if src.get("legacy_buffer"):
            legacy = src["legacy_buffer"][0]
        elif isinstance(src.get("legacy_bootstrap"), dict):
            legacy = src["legacy_bootstrap"]
        if isinstance(legacy, dict):
            for a, b in (("id", "id"), ("title", "title"), ("duration", "duration"),
                         ("uri", "uri"), ("waveformUrl", "waveform_url"),
                         ("streamUrl", "stream_url"), ("token", "secret_token"),
                         ("isPublic", "public"), ("commentable", "commentable"),
                         ("description", "description"), ("genre", "genre"),
                         ("permalink", "permalink"), ("createdAt", "created_at"),
                         ("artworkUrl", "artwork_url"), ("license", "license"),
                         ("playbackCount", "playback_count"), ("sharing", "sharing")):
                if legacy.get(a) is not None:
                    out[b] = legacy[a]
            lu = legacy.get("user")
            if isinstance(lu, dict):
                for a, b in (("id", "user_id"), ("username", "username"),
                             ("permalink", "user_permalink")):
                    if lu.get(a) is not None:
                        out[b] = lu[a]
            if out.get("public") is False:
                out["was_private"] = True

    og, tw = src.get("og", {}), src.get("twitter", {})
    out.setdefault("title", og.get("og:title") or tw.get("twitter:title"))
    out.setdefault("description", og.get("og:description") or tw.get("twitter:description"))
    out.setdefault("artwork_url", og.get("og:image") or tw.get("twitter:image"))
    if og.get("soundcloud:user"):
        out.setdefault("user_url", og["soundcloud:user"])
    if og.get("music:duration"):
        out.setdefault("duration_s", og["music:duration"])

    if not out.get("id"):
        # the numeric id hides in twitter:player / og:video / og:audio urls even
        # when the page itself never states it
        for cand in (tw.get("twitter:player"), og.get("og:video"), og.get("og:audio"),
                     og.get("twitter:app:url:iphone"), url):
            m = TRACKID_RE.search(cand or "")
            if m:
                out["id"] = int(m.group(1) or m.group(2))
                break
    return {k: v for k, v in out.items() if v is not None}

# ----------------------------------------------------------------- the runner

def load_targets(path):
    rows = []
    op = gzip.open if str(path).endswith(".gz") else open
    with op(path, "rt", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.rstrip("\n")
            if not line.strip():
                continue
            f = line.split("\t")
            if len(f) >= 2:
                rows.append((f[0], f[1]))
    return rows


def fetch(url, ts):
    """-> (status, body). Backs off on the archive's throttle signals."""
    back = 4.0
    for attempt in range(4):
        if STOP.is_set():
            return None, b""
        try:
            req = urllib.request.Request(WB.format(ts=ts, url=url), headers=UA)
            with urllib.request.urlopen(req, timeout=90) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    try:
                        raw = gzip.decompress(raw)
                    except Exception:
                        pass
                return r.status, raw
        except urllib.error.HTTPError as e:
            if e.code in (404, 403, 451):
                return e.code, b""          # no capture: a real answer, not a fault
            if e.code in (429, 503):
                STOP.wait(back); back = min(back * 2, 120)
                continue
            return e.code, b""
        except Exception:
            STOP.wait(back); back = min(back * 2, 60)
    return None, b""


def _multipart(fields, files):
    """multipart/form-data, hand-rolled so the helper stays stdlib-only."""
    bd = "----scarchive%d" % int(time.time() * 1000)
    out = []
    for k, v in fields.items():
        out.append(("--%s\r\n" % bd).encode())
        out.append(('Content-Disposition: form-data; name="%s"\r\n\r\n' % k).encode())
        out.append(v.encode("utf-8") + b"\r\n")
    for i, (fn, blob) in enumerate(files):
        out.append(("--%s\r\n" % bd).encode())
        out.append(('Content-Disposition: form-data; name="files[%d]"; filename="%s"\r\n'
                    % (i, fn)).encode())
        out.append(b"Content-Type: application/octet-stream\r\n\r\n")
        out.append(blob + b"\r\n")
    out.append(("--%s--\r\n" % bd).encode())
    return b"".join(out), "multipart/form-data; boundary=%s" % bd


def post(content="", filename=None, blob=None, tries=5):
    """Send one message to Discord. Never raises.

    Uses time.sleep rather than STOP.wait on purpose: the final flush has to go
    out AFTER Ctrl+C has already set STOP, or the last batch is lost.
    """
    if not WEBHOOK or WEBHOOK.startswith("__"):
        return False
    body, ctype = _multipart(
        {"payload_json": json.dumps({"content": content[:1900],
                                     "username": "sc-archive"})},
        [(filename, blob)] if blob else [])
    back = 2.0
    for _ in range(tries):
        try:
            req = urllib.request.Request(
                WEBHOOK, data=body,
                headers={"Content-Type": ctype, "User-Agent": UA["User-Agent"]})
            with urllib.request.urlopen(req, timeout=120) as r:
                if r.status in (200, 204):
                    return True
        except urllib.error.HTTPError as e:
            if e.code == 429:                      # rate limited: obey retry_after
                wait = back
                try:
                    wait = float(json.loads(e.read().decode("utf-8", "replace"))
                                 .get("retry_after", back))
                except Exception:
                    pass
                time.sleep(min(wait + 0.5, 60)); back = min(back * 2, 60)
                continue
            if e.code == 413:                      # too big: caller splits
                return False
            time.sleep(back); back = min(back * 2, 60)
        except Exception:
            time.sleep(back); back = min(back * 2, 60)
    return False


def send_records(recs, worker, tag, seq):
    """Upload a batch, halving it if Discord refuses the size. -> delivered?"""
    if not recs:
        return True
    blob = gzip.compress("".join(recs).encode("utf-8"), 6)
    if len(blob) > MAX_UPLOAD and len(recs) > 1:
        half = len(recs) // 2
        return (send_records(recs[:half], worker, tag, seq)
                and send_records(recs[half:], worker, tag, seq))
    return post("`%s` `%s` +%s records" % (worker, tag, format(len(recs), ",")),
                "%s_%s_%04d.jsonl.gz" % (worker, tag, seq), blob)


def fetch_chunk(name, repo_raw):
    """Download the assigned chunk from the public repo, unless it is already here."""
    fn = name if name.endswith(".txt.gz") else (name + ".txt.gz")
    dest = HERE / fn
    if dest.exists():
        return dest
    url = repo_raw.rstrip("/") + "/chunks/" + fn
    print("fetching your list: %s" % url)
    req = urllib.request.Request(url, headers={"User-Agent": UA["User-Agent"]})
    tmp = dest.with_suffix(dest.suffix + ".part")
    with urllib.request.urlopen(req, timeout=120) as r, tmp.open("wb") as fh:
        while True:
            b = r.read(65536)
            if not b:
                break
            fh.write(b)
    tmp.replace(dest)
    print("  got %s (%s bytes)\n" % (fn, format(dest.stat().st_size, ",")))
    return dest


def main():
    global WEBHOOK
    ap = argparse.ArgumentParser(description="SoundCloud archive helper")
    ap.add_argument("--worker", default="anon",
                    help="the worker id you were given, e.g. w07")
    ap.add_argument("--chunk", default="",
                    help="which list to work, e.g. chunk_007. Downloaded for you.")
    ap.add_argument("--webhook", default="",
                    help="where results go. Given to you with your worker id.")
    ap.add_argument("--repo", default=REPO_RAW,
                    help="where chunks are fetched from")
    ap.add_argument("--no-send", action="store_true",
                    help="work offline; keep results here and send them yourself")
    a = ap.parse_args()
    worker = a.worker
    if a.webhook:
        WEBHOOK = a.webhook

    print("This program contacts exactly these hosts, and no others:")
    for host, why in CONTACTS:
        print("    %-20s %s" % (host, why))
    if a.no_send:
        print("    (--no-send given: nothing is uploaded, results stay in this folder)")
    print()

    if a.chunk:
        try:
            fetch_chunk(a.chunk, a.repo)
        except Exception as e:
            print("Could not download %s: %s" % (a.chunk, e))
            print("Check the name, or ask for a different chunk.")
            return 1

    srcs = (sorted(HERE.glob("chunk_*.txt.gz")) + sorted(HERE.glob("chunk_*.txt"))
            + sorted(HERE.glob("slice_*.txt.gz")) + sorted(HERE.glob("slice_*.txt")))
    if not srcs:
        print("No chunk to work on. Run this with the command you were given,"
              "\nwhich includes --chunk."); return 1
    src = srcs[0]
    tag = src.name.split(".")[0].replace("chunk_", "").replace("slice_", "")
    out_path = HERE / ("results_%s.jsonl.gz" % tag)
    done_path = HERE / ("done_%s.txt" % tag)

    targets = load_targets(src)
    done = set()
    if done_path.exists():
        done = {l.strip() for l in done_path.read_text(
            encoding="utf-8", errors="replace").splitlines() if l.strip()}
    todo = [(u, t) for (u, t) in targets if u not in done]

    print("targets %s   already done %s   to do %s"
          % (format(len(targets), ","), format(len(done), ","), format(len(todo), ",")))
    if not todo:
        print("Nothing left in %s. Thank you!" % src.name); return 0
    print("running at ~%.1f pages/sec. Ctrl+C to stop; it resumes next time.\n"
          % (WORKERS / DELAY))

    def onsig(*_):
        print("\nstopping, saving and sending what is done...")
        STOP.set()
    signal.signal(signal.SIGINT, onsig)

    if not a.no_send:
        post("`%s` starting `%s` -- %s to do"
             % (worker, tag, format(len(todo), ",")))

    out = gzip.open(out_path, "at", encoding="utf-8")
    dfh = done_path.open("a", encoding="utf-8")
    lock = threading.Lock()
    idx = [0]
    stat = {"ok": 0, "gone": 0, "err": 0, "parsefail": 0}
    pending, unsent, seq = [], [], [0]
    t0 = time.time()
    slot = [time.time()]

    def worker():
        while not STOP.is_set():
            with lock:
                i = idx[0]; idx[0] += 1
                due = max(slot[0], time.time()); slot[0] = due + DELAY
            if i >= len(todo):
                return
            d = due - time.time()
            if d > 0:
                STOP.wait(d)
            if STOP.is_set():
                return
            permalink, ts = todo[i]
            st, raw = fetch("https://soundcloud.com/" + permalink, ts)
            rec = perr = None
            if st == 200 and raw:
                try:
                    src_blob, _ = extract(raw, "https://soundcloud.com/" + permalink, "")
                    meta = normalise(src_blob, "https://soundcloud.com/" + permalink)
                    if meta.get("id") or meta.get("title"):
                        rec = {"permalink": permalink, "ts": ts, "track": meta}
                except Exception as e:
                    # NEVER fold this into "no saved copy". A broken parser build
                    # once reported a tidy "15 had no saved copy" while recovering
                    # nothing at all, and looked like a normal low-yield run.
                    perr = "%s: %s" % (type(e).__name__, e)
            with lock:
                if rec:
                    line = json.dumps(rec, ensure_ascii=False) + "\n"
                    out.write(line)
                    pending.append(line)
                    stat["ok"] += 1
                elif perr:
                    stat["parsefail"] += 1
                    if stat["parsefail"] <= 3:
                        print("  ! parse error on %s -> %s" % (permalink, perr),
                              flush=True)
                elif st in (200, 404, 403, 451):
                    stat["gone"] += 1
                else:
                    stat["err"] += 1

                # Only retire a target once the archive gave a real answer. A
                # transient network error used to be written here too, which
                # meant a blip retired the target for good -- 4 of 20 vanished
                # that way in testing. Leaving it out of the done-list is what
                # makes the next run pick it up.
                if rec is not None or perr is not None or st in (200, 404, 403, 451):
                    dfh.write(permalink + "\n")

                n = stat["ok"] + stat["gone"] + stat["err"] + stat["parsefail"]
                if n % 25 == 0:
                    out.flush(); dfh.flush()
                    el = time.time() - t0
                    left = (len(todo) - n) / max(n / el, 1e-9) / 3600
                    print("  %s/%s   recovered %s   %.2f/s   about %.1f h left"
                          % (format(n, ","), format(len(todo), ","),
                             format(stat["ok"], ","), n / el, left), flush=True)
                if len(pending) >= BATCH and not a.no_send:
                    batch = pending[:]; del pending[:]
                    seq[0] += 1
                    if not send_records(batch, worker, tag, seq[0]):
                        unsent.extend(batch)
                if n and n % HEARTBEAT_EVERY == 0 and not a.no_send:
                    el = time.time() - t0
                    post("`%s` `%s` %s/%s done, %s recovered, %.2f/s"
                         % (worker, tag, format(n, ","), format(len(todo), ","),
                            format(stat["ok"], ","), n / max(el, 1e-9)))
                # a build whose parser cannot run is not a slow run, it is a dud.
                # Stop rather than let someone burn a night on it.
                if n >= 25 and stat["ok"] == 0 and stat["parsefail"] >= n * 0.8:
                    print("\nSTOPPING: the parser is failing on every page, so this"
                          "\nbuild is broken. Nothing you did is wrong -- please tell"
                          "\nwhoever sent you this file.", flush=True)
                    STOP.set()
                    return

    ths = [threading.Thread(target=worker, daemon=True) for _ in range(WORKERS)]
    for t in ths:
        t.start()
    try:
        while any(t.is_alive() for t in ths):
            time.sleep(0.5)
    except KeyboardInterrupt:
        STOP.set()
    for t in ths:
        t.join(timeout=10)
    out.flush(); out.close(); dfh.flush(); dfh.close()

    if pending and not a.no_send:
        seq[0] += 1
        if not send_records(pending, worker, tag, seq[0]):
            unsent.extend(pending)
        del pending[:]

    print("\nrecovered %s tracks, %s had no saved copy, %s errors, %s parse failures"
          % (format(stat["ok"], ","), format(stat["gone"], ","),
             format(stat["err"], ","), format(stat["parsefail"], ",")))
    if stat["err"]:
        print("(the %s errors were not marked done -- run this again and it will"
              " retry them)" % format(stat["err"], ","))
    if stat["parsefail"]:
        print("(parse failures mean the SCRIPT is at fault, not the archive --"
              " worth reporting back)")

    if a.no_send:
        print("Nothing was uploaded. Send back:  %s" % out_path.name)
    elif unsent:
        print("\n!! %s records could not be uploaded. Everything is still saved"
              " locally --\n   please send %s back by hand."
              % (format(len(unsent), ","), out_path.name))
    else:
        post("`%s` `%s` finished -- %s recovered, %s no copy, %s errors"
             % (worker, tag, format(stat["ok"], ","), format(stat["gone"], ","),
                format(stat["err"], ",")))
        print("All results uploaded. Your local copy is %s if you want it."
              % out_path.name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
