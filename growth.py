#!/usr/bin/env python3
"""
Growth engine — the "completely free" daily marketing loop, automated.

  1. AI writes the posts          -> ChatGPT or Claude (llm.py), templates if no key
  2. Images/videos                -> local quote cards (Pillow) + Canva Bulk Create CSV
  3. Post daily on TikTok, Instagram Reels, Facebook, Pinterest (+ Reddit drafts)
                                  -> Buffer queue (webhook via Zapier/Make) or CSV
  4. Repurpose 1 piece -> 10 posts (one per platform/format)
  + HubSpot free CRM: sync reader/ARC/newsletter contacts, blog + email drafts
  + TikTok Creative Center: weekly trend check feeds hashtags/sounds (trends.json)

Commands:
  python growth.py plan30                 # 30-day daily plan, all platforms, all drafts
  python growth.py repurpose "text"       # one idea -> 10 platform-native posts
  python growth.py images                 # quote cards + out/canva_bulk.csv
  python growth.py blog                   # HubSpot/website blog drafts
  python growth.py hubspot [--live]       # leads.csv -> HubSpot contacts (dry-run default)
  python growth.py publish [--live]       # send today's items to Buffer webhook
  python growth.py daily [--live]         # what cron/GitHub Actions runs every morning
  python growth.py reschedule 2026-12-01  # move the plan so day 1 is that date
  python growth.py status                 # show the plan's first/last day
  python growth.py buffer-check           # test BUFFER_API_KEY and list connected channels
  python growth.py requeue reels          # re-send Instagram posts from today on (after switching accounts)
  python growth.py tiktok-images          # give every TikTok post from today on its own image
  python growth.py set-asin B0HW9KDSZ9    # switch the ebook ASIN in book.json and every post
  python growth.py load-refresh           # swap in out/refresh.json (a hand-made batch of posts)
  python growth.py clear-buffer [--live]  # delete posts still waiting in Buffer (dry run first)
  python growth.py pause-tiktok 2026-12-26  # no TikTok posts until that date
  python growth.py add-platform x         # write posts for one more platform into the current plan
  python growth.py drop-platform pinterest

Everything passes promo_bot.compliance() first; blocked items are never queued.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import random
import re
import sys
import urllib.request
from pathlib import Path

from promo_bot import OUT, HERE, compliance, load_book, store_link  # noqa: E402  (also sets UTF-8)
import llm

# ---------------------------------------------------------------------------
# Platforms: the 10 repurposing targets. Auto = Buffer can schedule it.
# ---------------------------------------------------------------------------
PLATFORMS = {
    "tiktok":    {"auto": True,  "limit": 2200, "fmt": "TikTok PHOTO post caption (it goes under an image card, not a video): hook as the first line, 2–4 short lines in a BookTok voice, CTA 'link in bio', then 2–3 hashtags including #BookTok. Never mention other books, films or authors"},
    "reels":     {"auto": True,  "limit": 2200, "fmt": "Instagram Reel script + caption, hook first line, 3–5 hashtags"},
    "facebook":  {"auto": True,  "limit": 1500, "fmt": "conversational Facebook post ending in a question"},
    "pinterest": {"auto": True,  "limit": 500,  "fmt": "Pin title (≤100 chars) + keyword-rich description (≤500 chars)"},
    "x":         {"auto": True,  "limit": 280,  "fmt": "single post ≤280 chars"},
    "bluesky":   {"auto": True,  "limit": 300,  "fmt": "single post ≤300 chars"},
    "mastodon":  {"auto": True,  "limit": 500,  "fmt": "single post ≤500 chars, CamelCase hashtags"},
    "reddit":    {"auto": False, "limit": 3000, "fmt": "value-first Reddit post (title + body), no hard sell, link only if the community allows"},
    "email":     {"auto": False, "limit": 3000, "fmt": "newsletter section with Subject: line"},
    "blog":      {"auto": False, "limit": 6000, "fmt": "300-word blog post with H2s for author site/HubSpot"},
}
DAILY = ["tiktok", "reels", "facebook", "pinterest"]  # default; override with growth.daily_platforms in book.json
EXTRA = ["x", "bluesky", "mastodon"]

# 10 content pillars rotated over 30 days
PILLARS = [
    ("hook",      "The premise in one gripping line"),
    ("excerpt",   "A short, spoiler-free excerpt"),
    ("character", "Meet a character"),
    ("trope",     "'If you liked X, try this' / tropes in the book"),
    ("bts",       "Behind the scenes of writing it"),
    ("aesthetic", "Mood board / setting aesthetic"),
    ("question",  "Engagement question for readers of the genre"),
    ("reaction",  "Reader reaction / honest review highlight"),
    ("offer",     "Where to get it (KU, deal or free day if live)"),
    ("author",    "Author life / why I wrote this"),
]


def trends(book: dict) -> dict:
    """TikTok Creative Center has no public API — paste weekly findings into trends.json."""
    p = HERE / "trends.json"
    t = json.loads(p.read_text()) if p.exists() else {}
    t.setdefault("hashtags", [])
    t.setdefault("sounds", [])
    t.setdefault("formats", [])
    t["all_tags"] = list(dict.fromkeys(t["hashtags"] + book.get("hashtags", [])))
    return t


def seed_for(book: dict, pillar: str, i: int) -> str:
    pick = lambda key, alt: (book.get(key) or [alt])[i % len(book.get(key) or [alt])]
    return {
        "hook": book["hook"],
        "excerpt": pick("excerpts", book["hook"]),
        "character": pick("characters", f"The protagonist of {book['title']}"),
        "trope": f"For fans of {', '.join(book.get('comparable_titles', [])[:2])}: "
                 f"{', '.join(book.get('themes', []))}.",
        "bts": pick("behind_the_scenes", f"How {book['title']} started as a single image."),
        "aesthetic": f"The world of {book['title']}: {', '.join(book.get('themes', []))}.",
        "question": f"What's the best {book.get('genre', 'book')} you read this year?",
        "reaction": pick("reader_quotes", "Early readers are finishing it in one sitting."),
        "offer": f"{book['title']} is on Kindle"
                 + (" and free with Kindle Unlimited" if book.get("kdp_select") else "") + ".",
        "author": f"Why I wrote {book['title']}.",
    }[pillar]


# ---------------------------------------------------------------------------
# Step 4: repurpose one piece into 10
# ---------------------------------------------------------------------------
def template_post(book: dict, platform: str, seed: str, tags: list[str]) -> str:
    link, t4 = store_link(book), " ".join(tags[:4])
    T = book["title"]
    return {
        "tiktok": f"{seed}\n\n{T} by {book['author']}. {book.get('tagline', '')}\nLink in bio.\n\n{t4}",
        "reels": f"{seed}\n\n{T} by {book['author']}. Link in bio.\n\n{t4}",
        "facebook": f"{seed}\n\nThat's the heart of {T}. {link}\n\n{seed_for(book, 'question', 0)}",
        "pinterest": f"TITLE: {T} — {book.get('genre', '')} for {book['audience'][:40]}\n"
                     f"DESCRIPTION: {seed} {book.get('blurb', '')[:250]} {link}",
        "x": f"{seed[:180]} {link} {' '.join(tags[:2])}",
        "bluesky": f"{seed[:200]} {link}",
        "mastodon": f"{seed}\n\n{T} by {book['author']}: {link}\n\n"
                    + " ".join(h if h.startswith("#") else "#" + h for h in tags[:3]),
        "reddit": f"TITLE: {seed_for(book, 'question', 0)}\nBODY: I've been thinking about this while "
                  f"writing {book.get('genre', 'fiction')}. {seed}\n(Only add your link where the "
                  f"community's self-promo rules allow it.)",
        "email": f"Subject: {seed[:60]}\n\n{seed}\n\n{book.get('blurb', '')}\n\nRead it: {link}\n— {book['author']}",
        "blog": f"# {seed[:70]}\n\n## The idea\n{seed}\n\n## About the book\n{book.get('blurb', '')}\n\n"
                f"## Get it\n[{T} on Amazon]({link})",
    }[platform]


LONG = {"reddit", "email", "blog"}


def _ai_batch(book: dict, seed: str, platforms: list[str], tr: dict) -> dict:
    """One AI call for a group of platforms; retries once if the JSON comes back broken."""
    if not platforms:
        return {}
    prompt = ("Repurpose this single idea into platform-native posts. Return ONLY a JSON object "
              f"whose keys are {platforms} and values are the post text.\n"
              + "\n".join(f"- {p}: {PLATFORMS[p]['fmt']} (max {PLATFORMS[p]['limit']} chars)" for p in platforms)
              + f"\nIdea: {seed}\nBook: {json.dumps({k: book.get(k) for k in ('title','author','genre','hook','tagline','blurb','audience','setting','tone','characters','spoiler_guard')})}"
              + f"\nLink: {store_link(book)}\nTrending hashtags: {tr['all_tags'][:8]}"
              + (f"\nTrending sounds/formats (TikTok/Reels): {tr['sounds'][:3] + tr['formats'][:3]}" if tr['sounds'] or tr['formats'] else ""))
    for attempt in (1, 2):
        ai = llm.write(prompt, max_tokens=8000)
        if not ai:
            return {}
        try:
            data = json.loads(ai[ai.find("{"): ai.rfind("}") + 1])
            if isinstance(data, dict):
                return data
        except ValueError:
            pass
        print(f"  [repurpose] AI reply wasn't valid JSON (attempt {attempt}/2)")
    return {}


def repurpose(book: dict, seed: str, platforms: list[str] | None = None) -> dict[str, dict]:
    platforms = platforms or list(PLATFORMS)
    tr = trends(book)
    tags = tr["all_tags"]
    parsed = _ai_batch(book, seed, [p for p in platforms if p not in LONG], tr)
    parsed.update(_ai_batch(book, seed, [p for p in platforms if p in LONG], tr))
    out = {}
    for p in platforms:
        text = str(parsed.get(p) or template_post(book, p, seed, tags))[: PLATFORMS[p]["limit"]]
        blocked, flags = compliance(text)
        out[p] = {"text": text, "source": "ai" if parsed.get(p) else "template",
                  "auto": PLATFORMS[p]["auto"], "status": "blocked" if blocked else "ready",
                  "blocked_reasons": blocked, "review_flags": flags}
    return out


# ---------------------------------------------------------------------------
# 30-day daily plan
# ---------------------------------------------------------------------------
def plan30(book: dict) -> list[dict]:
    g = book.get("growth", {})
    start = dt.date.fromisoformat(g.get("start_date") or dt.date.today().isoformat())
    days = int(g.get("days", 30))
    plats = [p for p in g.get("daily_platforms", DAILY) if p in PLATFORMS] \
        + [p for p in EXTRA if p in g.get("extra_platforms", EXTRA)]
    reddit_day = int(g.get("reddit_weekday", 2))  # 0=Mon; one value-first post a week max
    queue = []
    (OUT / "daily").mkdir(parents=True, exist_ok=True)
    for n in range(days):
        day = start + dt.timedelta(days=n)
        key, label = PILLARS[n % len(PILLARS)]
        seed = seed_for(book, key, n // len(PILLARS))
        targets = plats + (["reddit"] if day.weekday() == reddit_day else []) \
            + (["email"] if day.weekday() == 3 else []) + (["blog"] if day.weekday() == 0 else [])
        posts = repurpose(book, seed, targets)
        md = [f"# Day {n+1} — {day} — {label}\n", f"**Seed:** {seed}\n"]
        if day.weekday() == 0:
            md.append("**Weekly task:** open TikTok Creative Center → Trends → hashtags/songs "
                      "(filter Books/Entertainment); paste winners into trends.json.\n")
        for p, item in posts.items():
            mode = "auto (Buffer)" if item["auto"] else "manual"
            md.append(f"## {p} — {mode} — {item['status']}\n```\n{item['text']}\n```")
            for f in item["review_flags"]:
                md.append(f"> review: {f}")
            queue.append({"date": day.isoformat(), "time": g.get("post_times", {}).get(p, "18:00"),
                          "platform": p, "pillar": key, "image": f"out/images/{key}_{p}.{'jpg' if p == 'tiktok' else 'png'}"
                          if p in ("pinterest", "reels", "tiktok", "facebook") else "", **item})
        (OUT / "daily" / f"day{n+1:02d}.md").write_text("\n\n".join(md) + "\n")
    (OUT / "queue.json").write_text(json.dumps(queue, indent=2, ensure_ascii=False))
    with open(OUT / "buffer_queue.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["date", "time", "platform", "text", "image", "status"])
        for q in queue:
            if q["auto"]:
                w.writerow([q["date"], q["time"], q["platform"], q["text"], q["image"], q["status"]])
    if any(x["platform"] == "tiktok" for x in queue):
        try:
            tiktok_images(book, start)
            queue = json.loads((OUT / "queue.json").read_text())
        except Exception as ex:
            print(f"  (tiktok images skipped: {ex})")
    ready = sum(q["status"] == "ready" for q in queue)
    print(f"plan30: {days} days, {len(queue)} posts ({ready} ready) -> out/daily/, "
          f"out/queue.json, out/buffer_queue.csv")
    return queue


# ---------------------------------------------------------------------------
# Images: local cards (free, no account) + Canva Bulk Create CSV
# ---------------------------------------------------------------------------
SIZES = {"tiktok": (1080, 1920), "reels": (1080, 1350), "pinterest": (1000, 1500),
         "facebook": (1080, 1080)}


def _font(size: int, bold: bool = False):
    from PIL import ImageFont
    for name in (["DejaVuSerif-Bold.ttf", "georgiab.ttf", "timesbd.ttf", "Georgia Bold.ttf", "DejaVuSans-Bold.ttf"] if bold
                 else ["DejaVuSerif.ttf", "georgia.ttf", "times.ttf", "Georgia.ttf", "DejaVuSans.ttf"]):
        for base in ("/usr/share/fonts/truetype/dejavu/", "C:/Windows/Fonts/", "/Library/Fonts/", ""):
            try:
                return ImageFont.truetype(base + name, size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def images(book: dict) -> None:
    rows = []
    for i, (key, label) in enumerate(PILLARS):
        rows.append({"pillar": key, "headline": seed_for(book, key, 0)[:140],
                     "subtext": f"{book['title']} · {book['author']}",
                     "cta": "Read free with Kindle Unlimited" if book.get("kdp_select") else "Available on Kindle",
                     "label": label})
    with open(OUT / "canva_bulk.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        print("images: Pillow not installed (pip install pillow) — wrote out/canva_bulk.csv only")
        return
    pal = book.get("brand", {})
    bg, fg, accent = pal.get("bg", "#14161c"), pal.get("fg", "#f2efe8"), pal.get("accent", "#c9a35b")
    cover = HERE / pal.get("cover_image", "cover.jpg")
    (OUT / "images").mkdir(parents=True, exist_ok=True)
    count = 0
    for r in rows:
        for p, (W, H) in SIZES.items():
            img = Image.new("RGB", (W, H), bg)
            dr = ImageDraw.Draw(img)
            y = int(H * 0.12)
            if cover.exists():
                c = Image.open(cover).convert("RGB")
                c.thumbnail((int(W * 0.45), int(H * 0.38)))
                img.paste(c, ((W - c.width) // 2, y))
                y += c.height + int(H * 0.05)
            fs = int(W * 0.065)
            f, fb = _font(fs, True), _font(int(fs * 0.55))
            maxw = W * 0.84

            def wrap(text, font):
                lines, cur = [], ""
                for word in text.split():
                    t = (cur + " " + word).strip()
                    if dr.textlength(t, font=font) <= maxw:
                        cur = t
                    else:
                        lines.append(cur)
                        cur = word
                return lines + [cur] if cur else lines

            head = wrap(r["headline"], f)
            block = len(head) * fs * 1.3 + fs * 1.4 + 2 * fs * 0.9
            if not cover.exists():
                y = int((H - block) / 2)
            for line in head:
                dr.text(((W - dr.textlength(line, font=f)) / 2, y), line, font=f, fill=fg)
                y += int(fs * 1.3)
            y += int(fs * 0.6)
            dr.line([(W * 0.35, y), (W * 0.65, y)], fill=accent, width=4)
            y += int(fs * 0.8)
            for line in (r["subtext"], r["cta"]):
                for sub in wrap(line, fb):
                    dr.text(((W - dr.textlength(sub, font=fb)) / 2, y), sub, font=fb,
                            fill=accent if line == r["cta"] else fg)
                    y += int(fs * 0.9)
            if p == "tiktok":  # TikTok photo posts take JPEG/WebP, not PNG
                img.save(OUT / "images" / f"{r['pillar']}_{p}.jpg", quality=92)
            else:
                img.save(OUT / "images" / f"{r['pillar']}_{p}.png")
            count += 1
    print(f"images: {count} cards -> out/images/ ; Canva Bulk Create data -> out/canva_bulk.csv"
          + ("" if cover.exists() else " (add cover.jpg next to book.json to include your cover)"))


# ---------------------------------------------------------------------------
# HubSpot free CRM + blog drafts
# ---------------------------------------------------------------------------
TT_CROPS = [  # (centre x, centre y, width) on cover.jpg, below the title lettering
    (150, 720, 300), (200, 640, 280), (520, 660, 250), (505, 745, 310), (420, 790, 240),
    (560, 745, 300), (360, 760, 311), (280, 700, 270), (560, 720, 220)]
TT_TINTS = [(0.85, 0.95, 1.12), (1.10, 0.95, 0.80), (0.95, 0.95, 1.0), (1.12, 0.85, 0.82), (0.90, 1.0, 1.05)]


def tiktok_images(book: dict, start: dt.date) -> None:
    """Give every TikTok post from `start` on its own image (crop, colour, headline, layout differ
    each day), so TikTok never sees the same picture twice."""
    from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageOps
    p = OUT / "queue.json"
    q = json.loads(p.read_text())
    cover = Image.open(HERE / book.get("brand", {}).get("cover_image", "cover.jpg")).convert("RGB")
    sx = cover.width / 716
    heads = [book.get("hook", ""), book.get("tagline", "")] + list(book.get("excerpts", []))
    heads = [h.strip('"\u201c\u201d ') for h in heads if h and len(h) <= 120]
    out_dir = OUT / "images" / "tiktok"; out_dir.mkdir(parents=True, exist_ok=True)
    W, H = 1080, 1920
    gold, white = (214, 168, 92), (236, 232, 222)
    items = sorted((x for x in q if x["platform"] == "tiktok" and x["date"] >= start.isoformat()),
                   key=lambda x: x["date"])
    for i, x in enumerate(items):
        n = dt.date.fromisoformat(x["date"]).toordinal()
        r = random.Random(n)
        cx, cy, w = TT_CROPS[n % len(TT_CROPS)]
        w = w * r.uniform(0.90, 1.0); cx += r.uniform(-25, 25)
        h = w * 16 / 9
        cy = min(max(cy + r.uniform(-20, 20), 470 + h / 2), 1024 - h / 2)
        cx = min(max(cx, w / 2), 716 - w / 2)
        im = cover.crop(tuple(int(v * sx) for v in (cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2)))
        im = im.resize((W, H), Image.LANCZOS).filter(ImageFilter.GaussianBlur(1.0))
        if (n // len(TT_CROPS)) % 2:
            im = ImageOps.mirror(im)
        tr, tg, tb = TT_TINTS[n % len(TT_TINTS)]
        rch, gch, bch = im.split()
        im = Image.merge("RGB", (rch.point(lambda v: min(255, int(v * tr))), gch.point(lambda v: min(255, int(v * tg))),
                                 bch.point(lambda v: min(255, int(v * tb)))))
        im = ImageEnhance.Brightness(im).enhance(r.uniform(0.62, 0.8))
        d = ImageDraw.Draw(im)
        head = heads[n % len(heads)] if heads else book["title"]
        f = _font(int(W * 0.062), True); fs = _font(int(W * 0.036))
        lines, cur = [], ""
        for word in head.split():
            t = (cur + " " + word).strip()
            if d.textlength(t, font=f) <= W * 0.82: cur = t
            else: lines.append(cur); cur = word
        lines.append(cur)
        lh = int(f.size * 1.25); block = lh * len(lines) + int(fs.size * 2.2)
        pos = n % 3
        y = int(H * 0.14) if pos == 0 else int(H * 0.40 - block / 2) if pos == 1 else int(H * 0.62)
        shade = Image.new("L", (W, H), 0); sd = ImageDraw.Draw(shade)
        sd.rectangle([0, y - 70, W, y + block + 70], fill=150)
        im = Image.composite(Image.new("RGB", (W, H), (12, 13, 16)), im, shade.filter(ImageFilter.GaussianBlur(60)))
        d = ImageDraw.Draw(im)
        for line in lines:
            d.text(((W - d.textlength(line, font=f)) / 2, y), line, font=f, fill=white); y += lh
        y += int(fs.size * 0.6)
        tag = f"{book['title'].upper()}  \u00b7  {book['author'].upper()}"
        d.text(((W - d.textlength(tag, font=fs)) / 2, y), tag, font=fs, fill=gold)
        name = f"{x['date']}.jpg"
        im.save(out_dir / name, quality=90)
        x["image"] = f"out/images/tiktok/{name}"
    p.write_text(json.dumps(q, indent=2, ensure_ascii=False))
    print(f"tiktok-images: {len(items)} unique TikTok images from {start} -> out/images/tiktok/")


def blog(book: dict) -> None:
    (OUT / "blog").mkdir(parents=True, exist_ok=True)
    topics = ["bts", "trope", "character", "author"]
    for k in topics:
        seed = seed_for(book, k, 0)
        text = llm.write(f"Write a 400–600 word blog post (markdown, H2s, ends with a soft CTA to {store_link(book)}) "
                         f"for the author's website about: {seed}. Tone: {book.get('tone','')}. Spoiler rule: {book.get('spoiler_guard','')}. Book: {book['title']} by {book['author']}, "
                         f"{book.get('genre')}. Blurb: {book.get('blurb')}", 1500) \
            or template_post(book, "blog", seed, [])
        blocked, _ = compliance(text)
        (OUT / "blog" / f"{k}.md").write_text(("<!-- BLOCKED: review copy -->\n" if blocked else "") + text)
    print(f"blog: {len(topics)} drafts -> out/blog/ (paste into HubSpot's free blog or your site)")


def hubspot(book: dict, live: bool) -> None:
    """Contacts must have opted in (newsletter signup, ARC form). leads.csv: email,firstname,lastname,source"""
    p = HERE / "leads.csv"
    if not p.exists():
        p.write_text("email,firstname,lastname,source\n")
        print("hubspot: created empty leads.csv — add opted-in readers and rerun")
        return
    rows = [r for r in csv.DictReader(p.open(encoding="utf-8-sig")) if r.get("email")]
    token = os.environ.get(book.get("hubspot", {}).get("token_env", "HUBSPOT_TOKEN"), "")
    for r in rows:
        props = {"email": r["email"], "firstname": r.get("firstname", ""), "lastname": r.get("lastname", ""),
                 "lifecyclestage": "subscriber"}
        if not live or not token:
            print(f"[dry-run] HubSpot contact {r['email']} ({r.get('source', '')})")
            continue
        req = urllib.request.Request("https://api.hubapi.com/crm/v3/objects/contacts",
                                     data=json.dumps({"properties": props}).encode(),
                                     headers={"Content-Type": "application/json",
                                              "Authorization": f"Bearer {token}"})
        try:
            urllib.request.urlopen(req, timeout=20)
            print(f"hubspot: added {r['email']}")
        except urllib.error.HTTPError as ex:
            print(f"hubspot: {r['email']} -> {ex.code} ({'already exists' if ex.code == 409 else ex.reason})")
    if live and not token:
        print("hubspot: set HUBSPOT_TOKEN (private app token, crm.objects.contacts.write scope)")


# ---------------------------------------------------------------------------
# Publish to Buffer (via Zapier/Make webhook) — Buffer then posts to
# TikTok, Instagram, Facebook, Pinterest, X, Bluesky, Mastodon.
# ---------------------------------------------------------------------------
def _section(text: str, label: str) -> str | None:
    """Text after a 'LABEL:' line (e.g. CAPTION:, Description:), up to the next ALLCAPS label."""
    m = re.search(rf"(?ims)^\W*{label}\W*:[ \t]*(.*?)(?=^\W*[A-Z][A-Z /()-]{{2,}}:|\Z)", text)
    return m.group(1).strip() if m and m.group(1).strip() else None


TIKTOK_TAGS = [["#BookTok", "#SciFiBooks"], ["#BookTok", "#FirstContact"], ["#SciFiThriller", "#BookTok"],
               ["#BookTok", "#ScienceFiction", "#NewRead"], ["#BookTok", "#SpyThriller"], ["#BookTok", "#SciFiReads"]]
TIKTOK_CTA = ["Link in bio.", "", "Out now on Kindle.", "Would you answer the signal?", "",
              "Sample the first pages on Amazon.", "Now on Kindle and in paperback.", ""]


def tiktok_caption(book: dict, text: str, day: str) -> str:
    """TikTok-safe caption: no other books/authors, 2-3 rotating hashtags, varied call to action."""
    n = dt.date.fromisoformat(day).toordinal()
    comps = [c.lower() for c in book.get("comparable_titles", [])]
    lines = []
    for line in text.splitlines():
        low = line.lower()
        if any(c in low for c in comps) or re.search(r"\bfans\b.*\bfor you\b", low):
            continue
        line = re.sub(r"(?i)\s*link in bio\.?", "", line)
        line = re.sub(r"#\w+", "", line).strip()
        lines.append(line)
    body = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    cta = TIKTOK_CTA[n % len(TIKTOK_CTA)]
    tags = " ".join(TIKTOK_TAGS[n % len(TIKTOK_TAGS)])
    return "\n\n".join(p for p in (body, cta, tags) if p)[:2200]


def payload_for(book: dict, x: dict) -> dict:
    """What Zapier receives: ready-to-map fields for Buffer's 'Add to Buffer' action."""
    text, plat = x["text"], x["platform"]
    caption, title, script = text, "", ""
    if x.get("final"):
        pass  # hand-written refresh posts go out exactly as written
    elif plat in ("reels", "tiktok"):
        caption = _section(text, "CAPTION") or text
        if plat == "tiktok":
            caption = tiktok_caption(book, caption, x["date"])
        script = text.split("CAPTION")[0].strip() if "CAPTION" in text else ""
    elif plat == "pinterest":
        title = _section(text, "TITLE") or ""
        desc = _section(text, "DESCRIPTION")
        if not title:
            lines = [l for l in text.splitlines() if l.strip()]
            title, desc = (lines[0] if lines else book["title"]), "\n".join(lines[1:])
        title = re.sub(r"(?i)^\W*title\W*:\s*", "", title).split("\n")[0][:100]
        caption = (desc or text)[:500]
    base = book.get("image_base_url", "").rstrip("/")
    img = x.get("image", "")
    return {"platform": plat, "date": x["date"], "caption": caption, "title": title,
            "link": store_link(book), "image_url": (f"{base}/{img[len('out/images/'):]}" if img.startswith("out/images/")
                                               else f"{base}/{Path(img).name}") if base and img else "",
            "reel_script": script}


def _hook_url(book: dict, plat: str) -> str:
    names = book.get("buffer", {}).get("webhooks", {})
    return os.environ.get(names.get(plat, f"BUFFER_WEBHOOK_{plat.upper()}"), "") \
        or os.environ.get("BUFFER_WEBHOOK_URL", "")


# ---------------------------------------------------------------------------
# Buffer API (free on every Buffer plan): post straight to Buffer, no Zapier.
# ---------------------------------------------------------------------------
BUFFER_API = "https://api.buffer.com"
SERVICE = {"tiktok": "tiktok", "reels": "instagram", "facebook": "facebook",
           "pinterest": "pinterest", "x": "twitter", "bluesky": "bluesky", "mastodon": "mastodon"}


def _gql(query: str, variables: dict | None = None) -> dict:
    key = os.environ.get("BUFFER_API_KEY", "").strip()
    req = urllib.request.Request(BUFFER_API, data=json.dumps({"query": query, "variables": variables or {}}).encode(),
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            out = json.loads(r.read())
    except urllib.error.HTTPError as ex:
        raise RuntimeError(f"Buffer API HTTP {ex.code}: {ex.read()[:300]!r}") from None
    if out.get("errors"):
        raise RuntimeError("Buffer API: " + "; ".join(e.get("message", "?") for e in out["errors"]))
    return out["data"]


def tiktok_pause_until(book: dict, channels: dict[str, str], today: dt.date) -> dt.date | None:
    """If TikTok rejected a post in the last 3 days, pause TikTok until 3 days after that failure."""
    pf = OUT / "tiktok_pause.json"
    saved = json.loads(pf.read_text()).get("until") if pf.exists() else None
    until = dt.date.fromisoformat(saved) if saved else None
    cid = channels.get("tiktok")
    org = channels.get("_org")
    if cid and org:
        since = (dt.datetime.combine(today - dt.timedelta(days=3), dt.time()).strftime("%Y-%m-%dT00:00:00.000Z"))
        try:
            data = _gql("query { posts(first: 20, input: { organizationId: %s, filter: { status: [error], "
                        "channelIds: [%s], startDate: %s } }) { edges { node { id dueAt } } } }"
                        % (json.dumps(org), json.dumps(cid), json.dumps(since)))
            for e in data["posts"]["edges"]:
                due = e["node"].get("dueAt") or ""
                if due:
                    utc = dt.datetime.fromisoformat(due.replace("Z", "+00:00"))
                    tzname = book.get("growth", {}).get("timezone", "America/Chicago")
                    local_day = (utc + (_local_to_utc(utc.date(), "12:00", tzname).replace(tzinfo=None)
                                        - dt.datetime(utc.year, utc.month, utc.day, 12, 0)) * -1).date()
                    u = local_day + dt.timedelta(days=3)
                    if not until or u > until:
                        until = u
        except Exception as ex:
            print(f"  (couldn't check TikTok failures: {ex})")
    if until and until > today:
        pf.write_text(json.dumps({"until": until.isoformat()}))
        return until
    return None


def buffer_channels() -> dict[str, str]:
    """{service: channel id} for every channel in the Buffer account."""
    found: dict[str, str] = {}
    orgs = _gql("query { account { organizations { id name } } }")["account"]["organizations"]
    for org in orgs:
        chans = _gql("query { channels(input: { organizationId: %s }) { id name service } }"
                     % json.dumps(org["id"]))["channels"]
        found.setdefault("_org", org["id"])
        for c in chans:
            found.setdefault(c["service"].lower(), c["id"])
            print(f"  Buffer channel: {c['service']:10} {c['name']}")
    return found


def _local_to_utc(day: dt.date, hhmm: str, tzname: str) -> dt.datetime:
    """Local wall-clock time on `day` -> aware UTC datetime. Works on Windows without tzdata."""
    h, m = (int(v) for v in hhmm.split(":"))
    naive = dt.datetime(day.year, day.month, day.day, h, m)
    try:
        from zoneinfo import ZoneInfo
        return naive.replace(tzinfo=ZoneInfo(tzname)).astimezone(dt.timezone.utc)
    except Exception:
        # US rule fallback (Central by default): DST from 2nd Sunday of March to 1st Sunday of November
        std = {"America/Chicago": -6, "America/New_York": -5, "America/Denver": -7,
               "America/Los_Angeles": -8}.get(tzname, -6)
        mar = dt.date(day.year, 3, 8); mar += dt.timedelta(days=(6 - mar.weekday()) % 7)
        nov = dt.date(day.year, 11, 1); nov += dt.timedelta(days=(6 - nov.weekday()) % 7)
        off = std + (1 if mar <= day < nov else 0)
        return (naive - dt.timedelta(hours=off)).replace(tzinfo=dt.timezone.utc)


def buffer_create(book: dict, plat: str, channel_id: str, body: dict,
                  when: dt.datetime | None = None) -> str:
    meta = {}
    if plat == "reels":
        meta = {"instagram": {"type": "post", "shouldShareToFeed": True}}
    elif plat == "facebook":
        meta = {"facebook": {"type": "post"}}
    elif plat == "tiktok":
        meta = {"tiktok": {"title": body["caption"].split("\n")[0][:90]}}
    elif plat == "pinterest":
        meta = {"pinterest": {"title": body["title"][:100], "url": body["link"]}}
    inp = {"text": body["caption"], "channelId": channel_id, "schedulingType": "automatic",
           "mode": "customScheduled" if when else "shareNow", "needsApproval": False,
           "assets": [{"image": {"url": body["image_url"]}}] if body["image_url"] else []}
    if when:
        inp["dueAt"] = when.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    if meta:
        inp["metadata"] = meta
    res = _gql("""mutation($input: CreatePostInput!) { createPost(input: $input) {
        ... on PostActionSuccess { post { id dueAt } }
        ... on MutationError { message } } }""", {"input": inp})["createPost"]
    if res.get("message"):
        raise RuntimeError(res["message"])
    return (res.get("post") or {}).get("dueAt") or "queued"


def publish(book: dict, live: bool, today: dt.date) -> int:
    p = OUT / "queue.json"
    if not p.exists():
        sys.exit("No queue — run `plan30` first.")
    q = json.loads(p.read_text())
    use_api = bool(os.environ.get("BUFFER_API_KEY", "").strip())
    g = book.get("growth", {})
    tzname = g.get("timezone", "America/Chicago")
    # With the Buffer API, each run also schedules the next `lead_days` days at their exact
    # times, so a late or skipped GitHub run can't push posts off schedule.
    lead = int(g.get("lead_days", 1)) if use_api else 0
    window = {(today + dt.timedelta(days=i)).isoformat() for i in range(lead + 1)}
    due = [x for x in q if x["status"] == "ready" and
           ((x["auto"] and x["date"] in window) or (not x["auto"] and x["date"] == today.isoformat()))]
    due.sort(key=lambda x: (x["date"], x["platform"]))
    now_utc = dt.datetime.now(dt.timezone.utc)
    if os.environ.get("PROMO_NOW"):  # testing hook: pretend it's this UTC time
        now_utc = dt.datetime.fromisoformat(os.environ["PROMO_NOW"]).replace(tzinfo=dt.timezone.utc)
    failed = 0
    if live and not use_api and not any(_hook_url(book, x["platform"]) for x in due if x["auto"]) \
            and any(x["auto"] for x in due):
        print("ERROR: BUFFER_API_KEY is empty, so nothing can reach Buffer. "
              "On GitHub: Settings > Secrets and variables > Actions > add BUFFER_API_KEY.")
        return sum(1 for x in due if x["auto"])
    channels: dict[str, str] = {}
    if use_api and live and any(x["auto"] for x in due):
        try:
            channels = buffer_channels()
        except Exception as ex:
            print(f"ERROR: couldn't reach Buffer ({ex}). Check the BUFFER_API_KEY secret.")
            return sum(1 for x in due if x["auto"])
    paused = tiktok_pause_until(book, channels, today) if (use_api and live and channels) else None
    if paused:
        print(f"TikTok paused until {paused} (TikTok flagged a recent post). Skipping TikTok posts before then.")
    for x in due:
        if paused and x["platform"] == "tiktok" and x["date"] < paused.isoformat():
            x["status"] = "skipped"
            continue
        if not x["auto"]:
            print(f"[manual] {x['platform']}: copy today's draft from out/daily/ and post it yourself")
            continue
        body, url = payload_for(book, x), _hook_url(book, x["platform"])
        if use_api:
            cid = book.get("buffer", {}).get("channel_ids", {}).get(x["platform"]) \
                or channels.get(SERVICE.get(x["platform"], x["platform"]), "")
            day = dt.date.fromisoformat(x["date"])
            hhmm = g.get("post_times", {}).get(x["platform"], x.get("time", "18:00"))
            when = _local_to_utc(day, hhmm, tzname)
            if when <= now_utc + dt.timedelta(minutes=5):
                when = None  # its time today has passed: post right away
            label = f"{x['date']} {hhmm}" if when else "now (its time has passed)"
            if not live:
                print(f"[dry-run] {x['platform']:9} {label:26} {body['caption'][:50]!r}"
                      + (f"\n          image: {body['image_url']}" if body["image_url"] else ""))
                continue
            if not cid:
                print(f"ERROR {x['platform']}: no {SERVICE.get(x['platform'])} channel connected in Buffer")
                failed += 1
                continue
            try:
                buffer_create(book, x["platform"], cid, body, when)
                x["status"] = "queued"
                print(f"added to Buffer: {x['platform']:9} for {label}")
            except Exception as ex:
                x["status"], x["error"] = "error", str(ex)
                print(f"ERROR {x['platform']}: {ex}")
                failed += 1
            continue
        if x["platform"] in ("reels", "pinterest", "tiktok") and not body["image_url"]:
            print(f"  warning: {x['platform']} needs an image — set image_base_url in book.json")
        if not live or not url:
            why = "" if live else "[dry-run] "
            if live and not url:
                failed += 1
            print(f"{why}{x['platform']:9} -> {body['caption'][:70]!r}"
                  + (f"\n          image: {body['image_url']}" if body["image_url"] else "")
                  + ("  (no webhook set for this platform)" if live and not url else ""))
            continue
        req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            urllib.request.urlopen(req, timeout=20)
            x["status"] = "queued"
            print(f"sent to Zapier -> Buffer: {x['platform']}")
        except Exception as ex:
            x["status"], x["error"] = "error", str(ex)
            print(f"ERROR {x['platform']}: {ex}")
            failed += 1
    if live:
        p.write_text(json.dumps(q, indent=2, ensure_ascii=False))
    auto_due = [x for x in due if x["auto"] and x["status"] != "skipped"]
    if not auto_due:
        done = [x for x in q if x["date"] in window and x["status"] == "queued"]
        if done:
            print(f"publish: all {len(done)} posts for {', '.join(sorted(window))} are already in Buffer; nothing to do.")
        else:
            print(f"publish: nothing scheduled for {today}. Run `python growth.py status` to see the plan's dates.")
    elif live:
        sent = sum(1 for x in due if x["status"] == "queued")
        print(f"publish: {sent} of {len(auto_due)} posts for {', '.join(sorted({x['date'] for x in auto_due}))} are in Buffer.")
    return failed


def reschedule(start: dt.date) -> None:
    """Shift the whole 30-day plan so day 1 lands on `start`."""
    p = OUT / "queue.json"
    q = json.loads(p.read_text())
    old = sorted({x["date"] for x in q})
    remap = {d: (start + dt.timedelta(days=i)).isoformat() for i, d in enumerate(old)}
    for x in q:
        x["date"] = remap[x["date"]]
        if x["status"] in ("queued", "error"):
            x["status"] = "ready"
    p.write_text(json.dumps(q, indent=2, ensure_ascii=False))
    for i, f in enumerate(sorted((OUT / "daily").glob("day*.md"))):
        t = f.read_text()
        f.write_text(re.sub(r"^# Day (\d+) — \d{4}-\d{2}-\d{2}",
                            lambda m: f"# Day {m.group(1)} — {remap.get(old[int(m.group(1)) - 1], '')}", t, count=1))
    print(f"reschedule: day 1 = {start}, day {len(old)} = {start + dt.timedelta(days=len(old) - 1)}")


def add_platform(book: dict, plat: str) -> None:
    """Write posts for one more platform into every day of the current plan."""
    p = OUT / "queue.json"
    q = json.loads(p.read_text())
    dates = sorted({x["date"] for x in q})
    q = [x for x in q if x["platform"] != plat]
    g = book.get("growth", {})
    for n, day in enumerate(dates):
        pillar = next(x["pillar"] for x in q if x["date"] == day)
        seed = seed_for(book, pillar, n // len(PILLARS))
        item = repurpose(book, seed, [plat])[plat]
        q.append({"date": day, "time": g.get("post_times", {}).get(plat, "18:00"), "platform": plat,
                  "pillar": pillar, "image": f"out/images/{pillar}_{plat}.{'jpg' if plat == 'tiktok' else 'png'}"
                  if plat in SIZES else "", **item})
        f = OUT / "daily" / f"day{n+1:02d}.md"
        if f.exists():
            t = re.sub(rf"\n## {plat} — .*?```\n.*?```\n*", "\n", f.read_text(), flags=re.S)
            mode = "auto (Buffer)" if item["auto"] else "manual"
            f.write_text(t.rstrip() + f"\n\n## {plat} — {mode} — {item['status']}\n```\n{item['text']}\n```\n")
        print(f"  day {n+1:2d} {day}: {plat} {item['source']}")
    q.sort(key=lambda x: (x["date"], x["platform"]))
    p.write_text(json.dumps(q, indent=2, ensure_ascii=False))
    _write_buffer_csv(q)


def drop_platform(plat: str) -> None:
    p = OUT / "queue.json"
    q = [x for x in json.loads(p.read_text()) if x["platform"] != plat]
    p.write_text(json.dumps(q, indent=2, ensure_ascii=False))
    for f in (OUT / "daily").glob("day*.md"):
        f.write_text(re.sub(rf"## {plat} — .*?```\n.*?```\n*", "", f.read_text(), flags=re.S))
    _write_buffer_csv(q)
    print(f"drop-platform: removed {plat}; {len(q)} posts left")


def _write_buffer_csv(q: list) -> None:
    with open(OUT / "buffer_queue.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["date", "time", "platform", "text", "image", "status"])
        for x in q:
            if x["auto"]:
                w.writerow([x["date"], x.get("time", ""), x["platform"], x["text"], x.get("image", ""), x["status"]])


def requeue(plat: str, start: dt.date) -> None:
    """Mark one platform's posts from `start` onward as not-yet-sent, e.g. after switching
    the Buffer account (Buffer drops a disconnected channel's queue)."""
    p = OUT / "queue.json"
    q = json.loads(p.read_text())
    n = 0
    for x in q:
        if x["platform"] == plat and x["date"] >= start.isoformat() and x["status"] in ("queued", "error"):
            x["status"] = "ready"; x.pop("error", None); n += 1
    p.write_text(json.dumps(q, indent=2, ensure_ascii=False))
    print(f"requeue: {n} {plat} post(s) from {start} will be sent again on the next run")


def set_asin(book: dict, new: str) -> None:
    """Switch the ebook ASIN everywhere: book.json and every post, plan and export file in out/."""
    new = new.strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{10}", new):
        sys.exit(f"'{new}' doesn't look like an ASIN (10 letters/numbers, e.g. B0HW9KDSZ9)")
    old = (book.get("asin_ebook") or "").strip()
    bj = HERE / "book.json"
    data = json.loads(bj.read_text())
    data["asin_ebook"] = new
    bj.write_text(json.dumps(data, indent=2, ensure_ascii=False))
    changed, hits = 0, 0
    if old and old != new:
        for f in list(OUT.rglob("*")):
            if f.is_file() and f.suffix.lower() in (".json", ".csv", ".md", ".ics", ".txt"):
                t = f.read_text(errors="ignore")
                if old in t:
                    hits += t.count(old); f.write_text(t.replace(old, new)); changed += 1
    print(f"set-asin: {old or '(none)'} -> {new}; updated book.json and {changed} files ({hits} links)")


def pause_platform(plat: str, until: dt.date) -> None:
    if plat != "tiktok":
        sys.exit("Only TikTok can be paused this way: python growth.py pause-tiktok 2026-12-26")
    (OUT / "tiktok_pause.json").write_text(json.dumps({"until": until.isoformat()}))
    print(f"pause-tiktok: no TikTok posts before {until}. Delete out/tiktok_pause.json to resume sooner.")


def load_refresh(path: Path) -> None:
    """Swap in a hand-made batch of posts (out/refresh.json): every old post from the batch's
    first day onward is retired, and the new ones take their place."""
    new = json.loads(path.read_text())
    start = min(x["date"] for x in new)
    src = new[0].get("source")
    p = OUT / "queue.json"
    q = [x for x in json.loads(p.read_text()) if x.get("source") != src]
    retired = 0
    for x in q:
        if x["date"] >= start and x["status"] in ("ready", "queued", "error", "skipped"):
            x["status"] = "replaced"; retired += 1
    q += new
    q.sort(key=lambda x: (x["date"], x["platform"]))
    p.write_text(json.dumps(q, indent=2, ensure_ascii=False))
    _write_buffer_csv(q)
    print(f"load-refresh: retired {retired} old posts from {start}; added {len(new)} new posts "
          f"({start} to {max(x['date'] for x in new)})")


def clear_buffer(book: dict, live: bool) -> None:
    """Delete every post still waiting in Buffer (scheduled or failed) on the bot's channels."""
    if not os.environ.get("BUFFER_API_KEY", "").strip():
        sys.exit("BUFFER_API_KEY is empty in .env")
    ch = buffer_channels()
    ids = [v for k, v in ch.items() if not k.startswith("_")]
    found = []
    for status in ("scheduled", "error"):
        after = None
        while True:
            page = _gql("query { posts(first: 50%s, input: { organizationId: %s, filter: { status: [%s], channelIds: %s } }) "
                        "{ edges { node { id dueAt channelId text } } pageInfo { hasNextPage endCursor } } }"
                        % ((", after: %s" % json.dumps(after)) if after else "", json.dumps(ch["_org"]), status,
                           json.dumps(ids)))["posts"]
            found += [(status, e["node"]) for e in page["edges"]]
            if not page["pageInfo"]["hasNextPage"]:
                break
            after = page["pageInfo"]["endCursor"]
    names = {v: k for k, v in ch.items()}
    for status, n in found:
        label = (f"{names.get(n['channelId'], '?'):9} {(n.get('dueAt') or '')[:16]:16} {status:9} "
                 f"{(n.get('text') or '')[:50]!r}")
        if not live:
            print("[dry-run] would delete", label); continue
        try:
            _gql("mutation($input: DeletePostInput!) { deletePost(input: $input) { __typename } }",
                 {"input": {"id": n["id"]}})
            print("deleted", label)
        except Exception as ex:
            print("ERROR deleting", label, "->", ex)
    print(f"clear-buffer: {len(found)} waiting/failed post(s) {'deleted' if live else 'found (add --live to delete them)'}")


def status() -> None:
    q = json.loads((OUT / "queue.json").read_text())
    dates = sorted({x["date"] for x in q})
    left = [d for d in dates if d >= dt.date.today().isoformat()]
    print(f"plan runs {dates[0]} to {dates[-1]}; {len(left)} days left")
    if not left:
        print("plan finished: run `python growth.py plan30` for a new month")


# ---------------------------------------------------------------------------
def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("cmd", choices=["plan30", "repurpose", "images", "blog", "hubspot", "publish",
                                    "daily", "reschedule", "status", "add-platform", "drop-platform",
                                    "buffer-check", "requeue", "tiktok-images", "set-asin", "pause-tiktok", "load-refresh", "clear-buffer"])
    ap.add_argument("text", nargs="?")
    ap.add_argument("--book", default=str(HERE / "book.json"))
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--today")
    a = ap.parse_args()
    book = load_book(Path(a.book))
    OUT.mkdir(exist_ok=True)
    today = dt.date.fromisoformat(a.today) if a.today else dt.date.today()
    if a.cmd == "plan30":
        plan30(book)
    elif a.cmd == "repurpose":
        res = repurpose(book, a.text or book["hook"])
        (OUT / "repurposed.json").write_text(json.dumps(res, indent=2, ensure_ascii=False))
        for p, item in res.items():
            print(f"--- {p} [{item['status']}]\n{item['text']}\n")
    elif a.cmd == "images":
        images(book)
    elif a.cmd == "blog":
        blog(book)
    elif a.cmd == "hubspot":
        hubspot(book, a.live)
    elif a.cmd == "publish":
        publish(book, a.live, today)
    elif a.cmd == "reschedule":
        if not a.text:
            sys.exit("Usage: python growth.py reschedule YYYY-MM-DD")
        reschedule(dt.date.fromisoformat(a.text))
    elif a.cmd == "load-refresh":
        load_refresh(OUT / (a.text or "refresh.json"))
    elif a.cmd == "clear-buffer":
        clear_buffer(book, a.live)
    elif a.cmd == "set-asin":
        if not a.text:
            sys.exit("Usage: python growth.py set-asin B0HW9KDSZ9")
        set_asin(book, a.text)
    elif a.cmd == "pause-tiktok":
        if not a.text:
            sys.exit("Usage: python growth.py pause-tiktok 2026-12-26")
        pause_platform("tiktok", dt.date.fromisoformat(a.text))
    elif a.cmd == "tiktok-images":
        tiktok_images(book, today)
    elif a.cmd == "requeue":
        if not a.text:
            sys.exit("Usage: python growth.py requeue reels   (platforms: reels, facebook, tiktok)")
        requeue(a.text, today)
    elif a.cmd == "buffer-check":
        if not os.environ.get("BUFFER_API_KEY", "").strip():
            sys.exit("BUFFER_API_KEY is empty in .env")
        ch = buffer_channels()
        need = {p: SERVICE[p] for p in book.get("growth", {}).get("daily_platforms", DAILY)}
        for p, svc in need.items():
            print(f"{'OK     ' if svc in ch else 'MISSING'} {p} -> Buffer {svc} channel")
    elif a.cmd == "add-platform":
        add_platform(book, a.text)
    elif a.cmd == "drop-platform":
        drop_platform(a.text)
    elif a.cmd == "status":
        status()
    elif a.cmd == "daily":
        if not (OUT / "queue.json").exists():
            plan30(book)
            images(book)
        failed = publish(book, a.live, today)
        if a.live and failed:
            print(f"daily: {failed} post(s) did not reach Buffer (see ERROR lines above).")
            sys.exit(1)


if __name__ == "__main__":
    main()
