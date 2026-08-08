# wayback

A small helper that recovers information about **deleted SoundCloud tracks** from
the Internet Archive. For a lot of these, the archive's saved copy is the only
place the details still exist — title, artist, duration, upload date, artwork.
Once that's gone, it's gone.

The limit on this work isn't computers, it's IP addresses: archive.org slows down
anyone who asks for too much from one connection, so one machine can't go faster
by trying harder. More people on more home connections is the only thing that
helps. That's the entire reason this exists.

## What it does

You get a list of pages. For each one it asks `web.archive.org` for the saved
copy and pulls the track details out of it. That's the whole job.

## What it talks to

Two hosts, and it prints them every time it starts:

| host | why |
|---|---|
| `raw.githubusercontent.com` | downloads your list of pages (this repo) |
| `web.archive.org` | the archived pages — the actual work |
| `discord.com` | sends recovered track details back |

**It never connects to my machine, and I never see your IP address.** You
download this script from GitHub; nothing phones home.

## What it does NOT do

- No account, password or login. archive.org needs none, and it never asks you for one.
- It never downloads or runs code after you start it. What you read here is what runs, permanently. If it needs to do something new, you get a new version and choose whether to install it.
- It writes only inside its own folder.
- It sends nothing about you or your machine. Results carry a worker id like `w07` and nothing else.

## Read it before you run it

That's the point of this repo.

- [`sc_wayback_helper.py`](sc_wayback_helper.py) is the entire program — one file, standard library only, nothing to install.
- [`CHECKSUMS.txt`](CHECKSUMS.txt) — `sha256sum -c CHECKSUMS.txt` proves what you downloaded matches what's published here.
- [`build/make_helper.py`](build/make_helper.py) is the generator that produced it, so you can see how it was assembled. (It carves the page parser out of another file I haven't published, so this shows you how the script was built rather than letting you rebuild it byte-for-byte — reading the one file you actually run is the stronger check anyway.)
- The commit history is public, so any change to the script is on the record.

**The copy I send you is byte-identical to the one here.** Diff them; it should
come back empty. If it doesn't, don't run it — tell me.

## Running it

I'll send you one command. Make an empty folder, open a terminal in it, and paste.

**Windows (PowerShell):**

```
irm https://raw.githubusercontent.com/linky-674/wayback/main/sc_wayback_helper.py -OutFile sc_wayback_helper.py; python sc_wayback_helper.py --worker w07 --chunk chunk_001 --webhook https://discord.com/api/webhooks/...
```

**macOS / Linux:**

```
curl -sLO https://raw.githubusercontent.com/linky-674/wayback/main/sc_wayback_helper.py && python3 sc_wayback_helper.py --worker w07 --chunk chunk_001 --webhook https://discord.com/api/webhooks/...
```

Your real command has your own worker id, your assigned chunk, and the address
results go to. It downloads the script **to a file** rather than piping it
straight into Python, so you can open and read it before it runs — and you
should.

Python 3.8 or newer, nothing to install. Ctrl+C stops it any time; it saves as it
goes and resumes where it left off. Add `--no-send` to upload nothing and hand me
the results file yourself instead.

**It is slow on purpose.** About one page every 1.5 seconds, two at a time —
roughly 1,500 an hour. Pushing harder makes archive.org throttle you and gets
*less* done. Overnight is the intended way to use it; a 5,000-page chunk is three
or four hours. Disk use is negligible: the list is ~150 KB and results run 1–4 MB.

## What comes back to me

One JSON record per recovered track: the archived metadata, which page it came
from, and your worker id. Nothing else. You can read exactly what was sent — it's
in `results_*.jsonl.gz` in your folder, and it's the same content.

## Thanks

Roughly 88% of these tracks are already unrecoverable. The ones that come back,
come back because someone left this running overnight.
