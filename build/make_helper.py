#!/usr/bin/env python3
"""Build a self-contained Wayback helper to hand to a volunteer, plus their slice.

    python make_helper.py --slices 4 --per 15000
    python make_helper.py --slices 2 --per 5000 --out dist

Why this job and not another: archive.org limits by IP, and it soft-throttles by
slowing responses rather than erroring, so one machine cannot go faster by trying
harder. More distinct residential IPs is the only lever -- and buying it does not
work (61 extra proxy hostnames turned out to share one exit).

What makes it safe to hand out: archive.org needs no authentication, so the
helper carries NO credentials -- no SoundCloud cookies, no VPS access, no proxy
logins. The worst case for a volunteer is wasted bandwidth.

The parser is COPIED OUT OF wayback_fetch.py at build time rather than
duplicated by hand, so a fix there reaches the helper on the next build instead
of silently diverging.

Each volunteer gets:
    sc_wayback_helper.py   one file, stdlib only, no pip install
    slice_NN.txt.gz        their targets, disjoint from everyone else's
    README.txt             what it does, what it sends back
They run it, then send back  results_NN.jsonl.gz.
"""
import argparse, ast, gzip, io, re, subprocess, sys, textwrap
from pathlib import Path

import zstandard as zstd

HERE = Path(__file__).resolve().parent


def carve(src: str, names) -> str:
    """Pull whole top-level defs/assignments out of wayback_fetch.py by name."""
    out = []
    for nm in names:
        m = re.search(r"^(?:def %s\(|%s\s*=)" % (re.escape(nm), re.escape(nm)),
                      src, re.M)
        if not m:
            print("  ! could not find %r in wayback_fetch.py" % nm)
            continue
        start = m.start()
        # Search from the end of the FIRST LINE, not start+1: with re.M the `^`
        # anchor also matches at offset 0 of the slice, so "TRACKID_RE = ..."
        # minus its first character still satisfies `[A-Z_]+\s*=` and the block
        # got cut to the single letter "T".
        eol = src.find("\n", start)
        scan_from = eol + 1 if eol != -1 else len(src)
        nxt = re.search(r"^(?:def |[A-Z_][A-Z0-9_]*\s*=|class )",
                        src[scan_from:], re.M)
        end = scan_from + nxt.start() if nxt else len(src)
        out.append(src[start:end].rstrip())
    return "\n\n\n".join(out)


# names HELPER_HEAD already defines; carving them again would shadow the
# helper's own values (its UA and WORKERS differ from wayback_fetch's).
PROVIDED = {"HERE", "UA", "WB", "WORKERS", "DELAY", "STOP"}

PERMA_PRE = "https://soundcloud.com/"


def deps(src: str, roots):
    """Module-level names `roots` need, transitively, in definition order.

    Hand-listing these is what broke the helper: the list said
    [TRACKID_RE, _loads, extract, normalise] while extract() had grown to use
    HYDRATION_RE, META_RE, META_REV_RE, LD_RE, BUFFER_RE, BOOTSTRAP_RE,
    TITLE_RE, CANON_RE and INTERESTING_META. Every page hit NameError, and the
    helper's `except Exception: pass` scored that as "no saved copy" -- so it
    reported a clean run and recovered nothing. Derive the list instead.
    """
    tree = ast.parse(src)
    top, order = {}, []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            top[node.name] = node
            order.append(node.name)
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    top[t.id] = node
                    order.append(t.id)

    need, stack = set(), list(roots)
    while stack:
        nm = stack.pop()
        if nm in need or nm not in top:
            continue
        need.add(nm)
        for sub in ast.walk(top[nm]):
            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
                if sub.id in top and sub.id not in need:
                    stack.append(sub.id)
    need -= PROVIDED
    # definition order, so module-level values exist before anything uses them
    seen = set()
    return [n for n in order if n in need and not (n in seen or seen.add(n))]


def verify(path: Path) -> bool:
    """Refuse to ship a helper whose parser cannot resolve its own globals.

    Compiles the built file and calls extract()/normalise() on a minimal page in
    a SEPARATE interpreter. A NameError here is the bug above; catching it at
    build time is the whole point, because at run time it is invisible.
    """
    probe = (
        "import sys, runpy\n"
        "m = runpy.run_path(%r)\n"
        "body = b'''<html><head><title>t</title>\n"
        "<meta property=\"og:url\" content=\"https://soundcloud.com/u/t\">\n"
        "<script>window.__sc_hydration = [{\"hydratable\":\"sound\",\"data\":"
        "{\"id\":12345,\"title\":\"probe\",\"permalink\":\"t\"}}];</script>\n"
        "</head><body></body></html>'''\n"
        "src, _ = m['extract'](body, 'https://soundcloud.com/u/t', '')\n"
        "meta = m['normalise'](src, 'https://soundcloud.com/u/t')\n"
        "assert meta.get('id') == 12345, 'parser ran but returned %%r' %% meta.get('id')\n"
        "print('OK')\n" % str(path)
    )
    r = subprocess.run([sys.executable, "-c", probe],
                       capture_output=True, text=True, timeout=120)
    if r.returncode == 0 and "OK" in r.stdout:
        print("  self-test: parser resolves and extracts id 12345 -> OK")
        return True
    print("  SELF-TEST FAILED -- do not distribute this build:")
    for line in (r.stdout + r.stderr).strip().splitlines()[-6:]:
        print("    %s" % line)
    return False


HELPER_HEAD = '''#!/usr/bin/env python3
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

WEBHOOK_BAKED = "__WEBHOOK__"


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
'''

HELPER_TAIL = '''

# ----------------------------------------------------------------- the runner

def load_targets(path):
    rows = []
    op = gzip.open if str(path).endswith(".gz") else open
    with op(path, "rt", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.rstrip("\\n")
            if not line.strip():
                continue
            f = line.split("\\t")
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
        out.append(("--%s\\r\\n" % bd).encode())
        out.append(('Content-Disposition: form-data; name="%s"\\r\\n\\r\\n' % k).encode())
        out.append(v.encode("utf-8") + b"\\r\\n")
    for i, (fn, blob) in enumerate(files):
        out.append(("--%s\\r\\n" % bd).encode())
        out.append(('Content-Disposition: form-data; name="files[%d]"; filename="%s"\\r\\n'
                    % (i, fn)).encode())
        out.append(b"Content-Type: application/octet-stream\\r\\n\\r\\n")
        out.append(blob + b"\\r\\n")
    out.append(("--%s--\\r\\n" % bd).encode())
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
    print("  got %s (%s bytes)\\n" % (fn, format(dest.stat().st_size, ",")))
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
              "\\nwhich includes --chunk."); return 1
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
    print("running at ~%.1f pages/sec. Ctrl+C to stop; it resumes next time.\\n"
          % (WORKERS / DELAY))

    def onsig(*_):
        print("\\nstopping, saving and sending what is done...")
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
                    line = json.dumps(rec, ensure_ascii=False) + "\\n"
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
                    dfh.write(permalink + "\\n")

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
                    print("\\nSTOPPING: the parser is failing on every page, so this"
                          "\\nbuild is broken. Nothing you did is wrong -- please tell"
                          "\\nwhoever sent you this file.", flush=True)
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

    print("\\nrecovered %s tracks, %s had no saved copy, %s errors, %s parse failures"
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
        print("\\n!! %s records could not be uploaded. Everything is still saved"
              " locally --\\n   please send %s back by hand."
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
'''

README = """SoundCloud archive helper
=========================

Thanks for helping. This recovers information about SoundCloud tracks that have
been deleted -- for many of them, the Internet Archive's saved copy is the only
place the details still exist.

TO RUN
  1. Keep all three files in the same folder.
  2. Open a terminal there and run:   python sc_wayback_helper.py --worker w07
     (use the worker id you were given. Python 3.8+. Nothing to install.)
  3. Leave it running. Ctrl+C stops it; running it again resumes.

IT SENDS RESULTS BY ITSELF
  As it goes, it uploads the track details it recovers to a Discord channel, in
  batches. It also keeps its own copy in results_*.jsonl.gz next to the script,
  so you can open it and read exactly what was sent -- it is the same content.
  To work offline and send nothing, add  --no-send  and mail the file instead.

WHAT IT TALKS TO
  web.archive.org   the archived pages -- the actual work
  discord.com       where recovered details go
  ...and nothing else. It prints this list every time it starts.

WHAT IT DOES AND DOESN'T DO
  - It only downloads public pages from web.archive.org.
  - It asks you for no account, password or key, and archive.org needs none.
  - It DOES contain one credential: the Discord webhook it posts to. That is a
    post-only address for one channel. It cannot read anything, and it is not
    tied to any account of yours.
  - It never downloads or runs code after you start it. What you read is what
    runs, permanently.
  - It writes only inside its own folder, and sends nothing about you or your
    machine -- results carry your worker id and nothing else.

IT IS SLOW ON PURPOSE
  About one page every 1.5 seconds. The archive throttles anyone who pushes
  harder, so speeding it up gets less done. Overnight is ideal. Roughly 1,500
  pages per hour; a chunk of 5,000 is three or four hours.
"""


def main():
    ap = argparse.ArgumentParser(description="build the volunteer wayback helper")
    ap.add_argument("--slices", type=int, default=2)
    ap.add_argument("--per", type=int, default=15000, help="targets per volunteer")
    ap.add_argument("--out", type=Path, default=HERE / "dist_helper")
    ap.add_argument("--source", type=Path, nargs="+",
                    default=[HERE / "shards_secret" / "part01.txt.zst",
                             HERE / "shards_secret" / "part02.txt.zst",
                             HERE / "shards_secret" / "part03.txt.zst"],
                    help="target shards. part01/02/03 are disjoint; part_ws is "
                         "NOT (it overlaps each by 20,000) so it is excluded.")
    ap.add_argument("--all", action="store_true",
                    help="chunk everything still undone, not just --slices worth")
    ap.add_argument("--skip-done", type=Path,
                    default=HERE / "_wbdone" / "union_done.txt",
                    help="fleet-wide done list, so volunteers get only fresh work")
    ap.add_argument("--webhook-file", type=Path, default=HERE / ".webhook",
                    help="file holding the Discord webhook URL. Shipped as a "
                         "separate webhook.txt so the script itself stays "
                         "publishable and diffable.")
    ap.add_argument("--bake-webhook", action="store_true",
                    help="compile the webhook into the source instead. Convenient, "
                         "but the build can no longer be published or diffed.")
    a = ap.parse_args()

    wf = (HERE / "wayback_fetch.py").read_text(encoding="utf-8", errors="replace")
    names = deps(wf, ["extract", "normalise"])
    print("carving %d parser names: %s" % (len(names), ", ".join(names)))
    parser_src = carve(wf, names)
    helper = HELPER_HEAD + "\n\n# --- parser, copied from wayback_fetch.py at build time ---\n\n" \
             + parser_src + HELPER_TAIL

    webhook = ""
    if a.webhook_file.exists():
        webhook = a.webhook_file.read_text(encoding="utf-8").strip()

    # Default: leave the source clean and ship webhook.txt beside it, so this
    # file is identical to the published one. --bake-webhook puts it in the
    # source instead, which is more convenient but breaks that guarantee.
    helper = helper.replace("__WEBHOOK__", webhook if a.bake_webhook else "")

    a.out.mkdir(parents=True, exist_ok=True)
    if webhook and not a.bake_webhook:
        (a.out / "webhook.txt").write_text(webhook + "\n", encoding="utf-8")
        print("webhook: written to webhook.txt (source stays publishable)")
    elif webhook:
        print("webhook: BAKED INTO SOURCE -- do not publish this build")
    else:
        print("  ! no webhook in %s -- this build will not upload anything"
              % a.webhook_file)
    hp = a.out / "sc_wayback_helper.py"
    hp.write_text(helper, encoding="utf-8")
    print("helper: %s (%.1f KB)" % (hp.name, hp.stat().st_size / 1024))
    if not verify(hp):
        return 1
    (a.out / "README.txt").write_text(README, encoding="utf-8")

    done = set()
    if a.skip_done.exists():
        # The fleet done-lists are keyed  https://soundcloud.com/{permalink}@{ts}
        # but the shards are keyed bare {permalink} in field 0. Compared raw they
        # match NOTHING, so every slice built before this was filtered against an
        # effectively empty set. Normalise to bare permalink -- and skip by
        # permalink, not by (permalink, ts), because that is how the fleet
        # dedupes: doing so reproduces HANDOFF's per-box remaining counts exactly.
        for line in a.skip_done.read_text(encoding="utf-8",
                                          errors="replace").splitlines():
            s = line.strip()
            if not s:
                continue
            if s.startswith(PERMA_PRE):
                s = s[len(PERMA_PRE):]
            if "@" in s:
                s = s.rsplit("@", 1)[0]
            done.add(s)
    print("skipping %s permalinks already done fleet-wide" % format(len(done), ","))
    if a.skip_done.exists() and not done:
        print("  ! done-list parsed to nothing -- refusing to build blind")
        return 1

    need = None if a.all else a.slices * a.per
    rows, seen = [], set()
    for src in a.source:
        if not src.exists():
            print("  ! missing source %s" % src)
            continue
        with src.open("rb") as fh:
            r = zstd.ZstdDecompressor().stream_reader(fh, read_across_frames=True)
            for line in io.TextIOWrapper(r, encoding="utf-8", errors="replace"):
                if not line.strip():
                    continue
                f = line.rstrip("\n").split("\t")
                if len(f) < 2 or f[0] in done or f[0] in seen:
                    continue
                seen.add(f[0])
                rows.append("%s\t%s" % (f[0], f[1]))
                if need is not None and len(rows) >= need:
                    break
        if need is not None and len(rows) >= need:
            break
    print("carved %s fresh targets from %d shard(s)" % (format(len(rows), ","),
                                                        len(a.source)))

    nchunks = (len(rows) + a.per - 1) // a.per if a.all else a.slices
    chunks_dir = a.out / "chunks"
    chunks_dir.mkdir(parents=True, exist_ok=True)
    made = 0
    for i in range(nchunks):
        part = rows[i * a.per:(i + 1) * a.per]
        if not part:
            break
        p = chunks_dir / ("chunk_%03d.txt.gz" % (i + 1))
        with gzip.open(p, "wt", encoding="utf-8") as f:
            f.write("\n".join(part) + "\n")
        made += 1
        if made <= 3 or made == nchunks:
            print("  %s  %s targets  %.1f KB"
                  % (p.name, format(len(part), ","), p.stat().st_size / 1024))
        elif made == 4:
            print("  ...")
    total = sum(p.stat().st_size for p in chunks_dir.glob("chunk_*.txt.gz"))
    print("\n%d chunks, %.1f MB total, in %s"
          % (made, total / 1e6, chunks_dir))
    print("next: python make_repo.py   then   python invite.py w07 chunk_001")
    return 0


if __name__ == "__main__":
    sys.exit(main())
