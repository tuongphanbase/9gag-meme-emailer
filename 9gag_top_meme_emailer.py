#!/usr/bin/env python3
"""
9gag Top Memes of the Day -> Email (HTML digest, 3 sections, hosted images)

Fetches posts from 9gag's "hot" feed and emails a digest split into three
sections — Static Images, Videos, and GIFs — each showing its own top
MEMES_PER_SECTION (default 30) posts ranked by upvote count (90 total by
default).

Images are hosted on GitHub (pushed to a public "meme-assets" branch of this
repo) and referenced by normal https:// URLs in the email, rather than
embedded as raw inline CID attachments. Gmail (and most webmail clients) is
known to be unreliable when a single email embeds a large number of raw
inline CID images sent via SMTP — some render, some silently don't, and it's
not predictable which. Hosting externally and linking by URL is the standard
way bulk-image emails (newsletters, digests) solve this.

This script runs in two phases so the workflow can push the images to GitHub
*between* them (see the accompanying GitHub Actions workflow):

    python 9gag_top_meme_emailer.py generate
        -> downloads/classifies/compresses media, saves it under ./previews/,
           and writes the composed email (subject/html/text) under ./email/

    python 9gag_top_meme_emailer.py digest
        -> saves those memes (title, link, hosted image) to docs/digest.json
           for emailer-dashboard's morning summary email, then records them as
           sent. Since 30/12/2026 this is what the workflow runs, once a day:
           no email of its own.

    python 9gag_top_meme_emailer.py send
        -> reads ./email/* and sends it via Gmail SMTP (kept for an email
           sent by hand)

SETUP
-----
1. Install dependencies:
       pip install requests Pillow

2. Create a Gmail "App Password" (regular Gmail passwords won't work with SMTP):
       - Go to https://myaccount.google.com/apppasswords
       - You need 2-Step Verification turned on first.
       - Create an app password for "Mail" and copy the 16-character code.

3. Make this repo PUBLIC (Settings -> General -> Danger Zone -> Change
   visibility). This only exposes the meme image files pushed to the
   "meme-assets" branch — your Gmail credentials stay protected as encrypted
   repo secrets regardless of repo visibility.

4. Set these as environment variables:
       export GMAIL_ADDRESS="youraddress@gmail.com"
       export GMAIL_APP_PASSWORD="16-char-app-password"
       export MEME_RECIPIENT="where-to-send@example.com"
       export MEMES_PER_SECTION="30"       # optional, top N per section
       export GRID_COLUMNS="3"             # optional, cards per row
       export TIMEZONE="Asia/Ho_Chi_Minh"  # optional, for the subject line
       export GITHUB_REPOSITORY="yourname/9gag-meme-emailer"  # owner/repo,
                                            # auto-set already inside GitHub Actions
       export IMAGE_BRANCH="meme-assets"   # optional, branch images are hosted on

SCHEDULING
----------
See README.md / GitHub Actions workflow in this repo for running this daily
in the cloud without needing your own computer on.
"""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from html import escape, unescape

import requests
from PIL import Image
from urllib.parse import quote

import botkit

# 9gag's unofficial hot-feed API (no auth required for SFW content)
# Format is /group-posts/group/<GROUP>/type/<SECTION> — "default" is the
# main 9gag group, "hot" is the section (hot/fresh/trending).
NINEGAG_HOT_URL = "https://9gag.com/v1/group-posts/group/default/type/hot"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://9gag.com/hot",
}

# How many feed pages to scan when building the candidate pool. We need
# enough pages to find MEMES_PER_SECTION posts in each of the 3 categories,
# and videos/gifs are much rarer than photos in the hot feed. Each page is
# ~10 posts.
MAX_CANDIDATE_PAGES = 60

# Media download reliability tuning. 9gag's CDN occasionally rate-limits or
# hotlink-blocks a fraction of rapid-fire requests, returning a small error
# response with a 200 status instead of the real file.
DOWNLOAD_RETRIES = 3
DOWNLOAD_RETRY_BACKOFF_SECONDS = 1.5
MIN_VALID_IMAGE_BYTES = 500
REQUEST_DELAY_SECONDS = 0.3

# Static photo images are resized/recompressed before hosting — full-res
# originals aren't necessary for a small digest card.
IMAGE_MAX_WIDTH = 640
IMAGE_JPEG_QUALITY = 80

# Tuning for the animated-GIF preview generated from each video/gif post.
GIF_MAX_SECONDS = 6
GIF_WIDTH = 380
GIF_FPS = 10
FFMPEG_AVAILABLE = shutil.which("ffmpeg") is not None

SECTIONS = [
    ("photo", "Static Images", "\U0001F5BC"),
    ("video", "Videos", "\U0001F3A5"),
    ("gif", "GIFs", "\U0001F39E"),
]

PREVIEWS_ROOT = "previews"
EMAIL_DIR = "email"

# Every run gets its own subfolder (based on the unique GitHub Actions run
# ID) instead of overwriting the same file paths each day. raw.githubuser
# content.com (and Gmail's own image-proxy fetching it) is a CDN with edge
# caching — reusing the same path daily can serve stale/inconsistent
# results right after a fresh push, since different edges pick up the
# update at different times. A path that's never been requested before has
# nothing stale to collide with.
RUN_ID = os.environ.get("GITHUB_RUN_ID") or datetime.now().strftime("%Y%m%d%H%M%S")
PREVIEWS_DIR = f"{PREVIEWS_ROOT}/{RUN_ID}"


def fetch_media_bytes(url, expect="image", retries=DOWNLOAD_RETRIES):
    """GET a URL and return its bytes, retrying if the response doesn't look
    like real media (wrong content-type or suspiciously small — a common
    sign of a CDN rate-limit/error page returned with a 200 status).
    """
    last_error = None
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(url, headers=HEADERS, timeout=30)
            resp.raise_for_status()
            content_type = resp.headers.get("Content-Type", "")
            content = resp.content

            looks_valid = (
                len(content) >= MIN_VALID_IMAGE_BYTES
                and (expect in content_type or content_type == "")
            )
            if looks_valid:
                return content
            last_error = f"unexpected response (content-type={content_type!r}, size={len(content)})"
        except requests.RequestException as e:
            last_error = str(e)

        if attempt < retries:
            time.sleep(DOWNLOAD_RETRY_BACKOFF_SECONDS * attempt)

    raise RuntimeError(f"Failed to download valid {expect} from {url}: {last_error}")


def clean_title(raw):
    """9gag sends titles HTML-escaped and sometimes empty; return readable
    text, with a fallback so no card shows a blank caption."""
    title = unescape(raw or "").strip()
    return title or "Untitled meme"


FEED_FETCH_ATTEMPTS = 3


def get_feed_page(url):
    """GET one page of the hot feed, retrying a timeout, a dropped connection
    or a 429/5xx answer (with a growing wait) before giving up. (The retry
    loop is botkit.http_get, shared by all the bots.)"""
    try:
        return botkit.http_get(url, headers=HEADERS, timeout=15, attempts=FEED_FETCH_ATTEMPTS,
                               wait=DOWNLOAD_RETRY_BACKOFF_SECONDS, label="9gag feed")
    except requests.HTTPError as e:
        print(f"9gag API returned {e.response.status_code}: {e.response.text[:500]}", file=sys.stderr)
        raise


def fetch_hot_pages(max_pages=MAX_CANDIDATE_PAGES):
    """Yield successive pages of the hot feed's post list."""
    next_cursor = None
    for _ in range(max_pages):
        url = NINEGAG_HOT_URL
        if next_cursor:
            url = f"{NINEGAG_HOT_URL}?{next_cursor}"

        resp = get_feed_page(url)
        data = resp.json().get("data", {})

        posts = data.get("posts", [])
        if not posts:
            break
        yield posts

        next_cursor = data.get("nextCursor")
        if not next_cursor:
            break


def compress_image(image_bytes, max_width=IMAGE_MAX_WIDTH, quality=IMAGE_JPEG_QUALITY):
    """Resize + recompress an image for lightweight hosting.
    Returns (jpeg_bytes, 'jpg'), or (original_bytes, None) if it fails.
    """
    try:
        img = Image.open(io.BytesIO(image_bytes))
        img = img.convert("RGB")
        if img.width > max_width:
            new_height = int(img.height * (max_width / img.width))
            img = img.resize((max_width, new_height), Image.LANCZOS)
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=quality, optimize=True)
        return out.getvalue(), "jpg"
    except Exception as e:
        print(f"  image compression failed, using original - {e}", file=sys.stderr)
        return None, None


def convert_video_to_gif(video_bytes):
    """Convert mp4 bytes to a compact animated GIF using ffmpeg's two-pass
    palette method. Returns gif bytes, or None if unavailable/failed.
    """
    if not FFMPEG_AVAILABLE:
        return None

    with tempfile.TemporaryDirectory() as tmp:
        in_path = os.path.join(tmp, "in.mp4")
        palette_path = os.path.join(tmp, "palette.png")
        out_path = os.path.join(tmp, "out.gif")

        with open(in_path, "wb") as f:
            f.write(video_bytes)

        vf_common = f"fps={GIF_FPS},scale={GIF_WIDTH}:-1:flags=lanczos"

        try:
            subprocess.run(
                ["ffmpeg", "-i", in_path, "-t", str(GIF_MAX_SECONDS),
                 "-vf", f"{vf_common},palettegen", "-y", palette_path],
                check=True, capture_output=True, timeout=60,
            )
            subprocess.run(
                ["ffmpeg", "-i", in_path, "-i", palette_path, "-t", str(GIF_MAX_SECONDS),
                 "-filter_complex", f"{vf_common}[x];[x][1:v]paletteuse",
                 "-y", out_path],
                check=True, capture_output=True, timeout=60,
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            print(f"  ffmpeg gif conversion failed: {e}", file=sys.stderr)
            return None

        with open(out_path, "rb") as f:
            return f.read()


STATE_DIR = "state"
STATE_FILE = os.path.join(STATE_DIR, "sent_ids.json")
# How long a post is remembered as "already sent" before it's eligible to be
# picked again. With 4 sends/day (every 6h), 26h comfortably covers a full
# day's worth of runs with a little overlap margin.
SENT_RETENTION_HOURS = float(os.environ.get("SENT_RETENTION_HOURS") or "26")


def load_sent_ids():
    """Return {post_id: iso_timestamp} for posts sent within the retention
    window, read from the local state file (present after checkout if it
    exists in the repo). Missing/corrupt file = no history (first run).
    """
    if not os.path.exists(STATE_FILE):
        return {}
    try:
        with open(STATE_FILE) as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}

    cutoff = time.time() - SENT_RETENTION_HOURS * 3600
    fresh = {}
    for post_id, ts_str in data.items():
        try:
            ts = datetime.fromisoformat(ts_str).timestamp()
        except ValueError:
            continue
        if ts >= cutoff:
            fresh[post_id] = ts_str
    return fresh


def save_sent_ids(sent_ids, newly_sent_ids):
    """Merge newly-sent post IDs into the existing history and write it back
    to the local state file (a separate workflow step commits this to the
    repo's main branch afterward).
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    merged = dict(sent_ids)
    for post_id in newly_sent_ids:
        merged[str(post_id)] = now_iso

    os.makedirs(STATE_DIR, exist_ok=True)
    with open(STATE_FILE, "w") as f:
        json.dump(merged, f, indent=2)


def classify_post(post):
    """Return 'photo', 'video', 'gif', or None (skip) for a 9gag post."""
    if post.get("nsfw", 0):
        return None

    post_type = post.get("type")
    if post_type == "Photo":
        return "photo"

    if post_type == "Animated":
        images = post.get("images", {})
        video_info = images.get("image460sv")
        if not video_info or not video_info.get("url"):
            return None
        # 9gag marks silent animations (hasAudio=0) as GIFs, with-sound ones
        # (hasAudio=1) as Videos.
        return "video" if video_info.get("hasAudio") else "gif"

    return None


def collect_candidates(per_section_target, excluded_ids):
    """Gather SFW post metadata (no downloads yet), grouped by category,
    skipping any post ID present in `excluded_ids` (already sent recently).

    Pages through the hot feed until each category has at least
    `per_section_target` candidates, or MAX_CANDIDATE_PAGES is reached.
    """
    global LAST_FEED_POST_COUNT
    buckets = {"photo": [], "video": [], "gif": []}
    seen_ids = set()
    LAST_FEED_POST_COUNT = 0

    for posts in fetch_hot_pages():
        LAST_FEED_POST_COUNT += len(posts)
        for post in posts:
            post_id = post.get("id")
            if post_id in seen_ids:
                continue
            seen_ids.add(post_id)

            if str(post_id) in excluded_ids:
                continue

            category = classify_post(post)
            if category is None:
                continue

            images = post.get("images", {})
            thumb_url = (images.get("image700") or images.get("image460") or {}).get("url")
            if not thumb_url:
                continue

            video_url = None
            if category in ("video", "gif"):
                # Some video/gif posts have no mp4; fall back to the still image.
                video_url = (images.get("image460sv") or {}).get("url")

            buckets[category].append({
                "id": post_id,
                "category": category,
                "title": clean_title(post.get("title")),
                "votes": post.get("upVoteCount", 0),
                "thumb_url": thumb_url,
                "video_url": video_url,
                "post_url": post.get("url") or f"https://9gag.com/gag/{post_id}",
            })

        if all(len(buckets[cat]) >= per_section_target for cat in buckets):
            break

    return buckets


def download_meme(candidate, rank, output_dir):
    """Download the media for this post, save it under output_dir, and
    return a meme dict with a `filename` (relative to output_dir) for the
    final hosted file — a compressed static image for photos, or an
    animated GIF preview (converted from the video) for video/gif posts.

    Returns None if even retries couldn't get a valid file for this post.
    """
    try:
        raw_bytes = fetch_media_bytes(candidate["thumb_url"], expect="image")
    except RuntimeError as e:
        print(f"  {candidate['category']} #{rank}: thumbnail failed, skipping - {e}", file=sys.stderr)
        return None

    safe_title = "".join(c if c.isalnum() else "_" for c in candidate["title"])
    safe_title = "_".join(filter(None, safe_title.split("_")))[:50]  # collapse repeats, trim
    base_name = f"{candidate['category']}_{rank:02d}_{candidate['votes']}_{safe_title or candidate['id']}"

    file_bytes, ext = compress_image(raw_bytes)
    if file_bytes is None:
        file_bytes, ext = raw_bytes, "jpg"

    has_gif_preview = False

    if candidate["video_url"]:
        try:
            video_bytes = fetch_media_bytes(candidate["video_url"], expect="video")
            gif_bytes = convert_video_to_gif(video_bytes)
            if gif_bytes:
                file_bytes, ext = gif_bytes, "gif"
                has_gif_preview = True
            else:
                print(f"  {candidate['category']} #{rank}: gif conversion failed, using static image")
        except RuntimeError as e:
            print(f"  {candidate['category']} #{rank}: video download failed, using static image - {e}", file=sys.stderr)

    filename = f"{base_name}.{ext}"
    with open(os.path.join(output_dir, filename), "wb") as f:
        f.write(file_bytes)

    time.sleep(REQUEST_DELAY_SECONDS)

    return {
        "id": candidate["id"],
        "rank": rank,
        "category": candidate["category"],
        "title": candidate["title"],
        "votes": candidate["votes"],
        "post_url": candidate["post_url"],
        "has_gif_preview": has_gif_preview,
        "filename": filename,
    }


# How many posts the hot feed returned in the last collect_candidates(), and
# how many of them were new candidates: tells "feed broken" from "nothing new".
LAST_FEED_POST_COUNT = None
LAST_CANDIDATE_COUNT = None


def get_top_memes_by_section(per_section, output_dir, excluded_ids):
    """Return {'photo': [...], 'video': [...], 'gif': [...]}, each the top
    `per_section` posts of that category ranked by upvotes, media saved to
    output_dir. Posts in `excluded_ids` (already sent recently) are skipped.
    Candidates that fail to download validly (even after retries) are
    skipped in favor of the next-highest-voted one.
    """
    global LAST_CANDIDATE_COUNT
    buckets = collect_candidates(per_section, excluded_ids)
    LAST_CANDIDATE_COUNT = sum(len(v) for v in buckets.values())

    result = {}
    for category in ("photo", "gif", "video"):
        candidates = sorted(buckets[category], key=lambda c: c["votes"], reverse=True)
        memes = []
        rank = 1
        for candidate in candidates:
            if len(memes) >= per_section:
                break
            meme = download_meme(candidate, rank, output_dir)
            if meme is None:
                continue
            memes.append(meme)
            tag = "gif preview" if meme["has_gif_preview"] else "image"
            print(f"  {category} #{rank} [{tag}]: {meme['title']} ({meme['votes']} upvotes)")
            rank += 1
        result[category] = memes

    return result


# Email look shared by all the bots: system fonts, neutral greys, one blue accent.
FONT = "-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,'Helvetica Neue',Arial,sans-serif"
H2_STYLE = f"margin:24px 8px 4px; font-size:16px; font-weight:600; color:#1D2129; font-family:{FONT};"


def build_section_html(title, emoji, memes, columns, image_base_url):
    # emoji is still listed in SECTIONS but no longer drawn: headings stay plain text.
    if not memes:
        return f"""
<h2 style="{H2_STYLE}">New {title}</h2>
<p style="margin:0 8px; color:#6E7581; font-size:13px; font-family:{FONT};">No new qualifying posts since the last check.</p>"""

    cards = []
    for m in memes:
        raw_title = m["title"]
        title_esc = escape(raw_title)
        # Short teaser for the summary bar; full title still shows once expanded.
        teaser_raw = raw_title if len(raw_title) <= 70 else raw_title[:68].rsplit(" ", 1)[0] + "…"
        teaser_esc = escape(teaser_raw)
        img_url = f"{image_base_url}/{quote(m['filename'])}"
        play_badge = (
            '<span style="position:absolute; top:6px; right:6px; background:rgba(29,33,41,0.75); '
            'color:#fff; font-size:12px; padding:2px 6px; border-radius:4px;">&#9654; GIF</span>'
            if m["has_gif_preview"] else ""
        )
        note = (
            '<div style="font-size:12px; color:#3B5BDB; margin-top:4px;">Animated preview</div>'
            if m["has_gif_preview"] else ""
        )
        cards.append(f"""
<td style="padding:6px; vertical-align:top; width:{100 // columns}%;">
<details open style="background:#FFFFFF; border:1px solid #E2E4E8; border-radius:6px; overflow:hidden; font-family:{FONT};">
<summary style="cursor:pointer; padding:10px 12px; background:#F7F8FA; border-bottom:1px solid #E2E4E8; font-size:13px; color:#1D2129;">
<span style="color:#6E7581;">#{m['rank']}</span>&nbsp;{teaser_esc}&nbsp;<span style="color:#596170; white-space:nowrap;">&#9650; {m['votes']:,}</span>
</summary>
<a href="{escape(m['post_url'])}" style="text-decoration:none; color:inherit;">
<div style="position:relative;">
<img src="{escape(img_url)}" alt="{title_esc}" style="display:block; width:100%; height:auto; max-height:500px; object-fit:contain; background:#F7F8FA;">
{play_badge}
</div>
<div style="padding:10px 12px;">
<div style="font-size:14px; color:#1D2129; line-height:1.4;">{title_esc}</div>
<div style="font-size:12px; color:#596170; margin-top:4px;">{m['votes']:,} upvotes</div>
{note}
</div>
</a>
</details>
</td>""")

    # Lower-case ordinary words but keep acronyms: "Static Images" -> "static images", "GIFs" stays.
    noun = " ".join(w if w[1:] != w[1:].lower() else w.lower() for w in title.split())
    if len(memes) == 1:
        noun = noun[:-1]  # "1 new video", not "1 new videos"

    rows = []
    for i in range(0, len(cards), columns):
        row_cards = cards[i:i + columns]
        row_cards += ["<td></td>"] * (columns - len(row_cards))
        rows.append(f"<tr>{''.join(row_cards)}</tr>")

    return f"""
<h2 style="{H2_STYLE}">{len(memes)} new {noun}</h2>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:900px;">
{''.join(rows)}
</table>"""


def build_html(sections, columns, image_base_url):
    body_parts = [
        build_section_html(title, emoji, sections[key], columns, image_base_url)
        for key, title, emoji in SECTIONS
    ]
    total = sum(len(sections[k]) for k, _, _ in SECTIONS)
    return f"""\
<html>
  <body style="margin:0; padding:24px 12px; background:#F4F5F7; font-family:{FONT}; color:#1D2129;">
    <div style="margin:0 8px; font-size:20px; font-weight:600; line-height:1.3; color:#1D2129;">Today's top {total} memes from 9GAG</div>
    <div style="margin:2px 8px 0; font-size:13px; color:#596170;">Ranked by upvotes within each category on 9GAG's hot feed.</div>
    {''.join(body_parts)}
    <p style="margin:20px 8px 0; color:#6E7581; font-size:12px;">Tap any card to view the original post. GIFs animate automatically in Gmail and most mail apps; some desktop clients like Outlook only show the first frame.</p>
  </body>
</html>"""


def all_memes(sections):
    for key, _, _ in SECTIONS:
        yield from sections[key]


def build_plain_text(sections):
    lines = []
    for key, title, emoji in SECTIONS:
        memes = sections[key]
        lines.append(f"--- Top {len(memes)} {title} ---")
        for m in memes:
            tag = " [animated]" if m["has_gif_preview"] else ""
            lines.append(f"#{m['rank']} - {m['title']} ({m['votes']} upvotes){tag} - {m['post_url']}")
        lines.append("")
    return "\n".join(lines)


def resolve_image_base_url():
    branch = os.environ.get("IMAGE_BRANCH", "meme-assets")
    repo = os.environ.get("GITHUB_REPOSITORY")  # auto-set inside GitHub Actions as "owner/repo"
    if not repo:
        raise RuntimeError(
            "GITHUB_REPOSITORY is not set. Set it manually as 'owner/repo' when running "
            "outside GitHub Actions, or rely on the workflow which sets it automatically."
        )
    return f"https://raw.githubusercontent.com/{repo}/{branch}/{PREVIEWS_DIR}"


LATEST_FILE = os.path.join("docs", "latest.json")


def report_status(level, message):
    """
    Leave a note for the emailer dashboard: a GitHub Actions annotation
    titled "bot-status". Use "error" when nothing could be sent.
    """
    text = " ".join(str(message).split()).replace("%", "%25")
    print(f"::{level} title=bot-status::{text}", flush=True)


def write_latest(item_count, status):
    """Run status for the dashboard in docs/ (committed by the workflow)."""
    os.makedirs(os.path.dirname(LATEST_FILE), exist_ok=True)
    with open(LATEST_FILE, "w") as f:
        json.dump({
            "repo": "9gag-meme-emailer",
            "status": status,
            "item_count": item_count,
            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }, f, indent=2)


def cmd_generate():
    per_section = int(os.environ.get("MEMES_PER_SECTION") or "30")
    columns = int(os.environ.get("GRID_COLUMNS") or "3")

    print(f"ffmpeg available: {FFMPEG_AVAILABLE}"
          + ("" if FFMPEG_AVAILABLE else " -- video/gif posts will fall back to a static thumbnail!"))

    if os.path.exists(PREVIEWS_DIR):
        shutil.rmtree(PREVIEWS_DIR)
    os.makedirs(PREVIEWS_DIR)
    if os.path.exists(EMAIL_DIR):
        shutil.rmtree(EMAIL_DIR)
    os.makedirs(EMAIL_DIR)

    sent_ids = load_sent_ids()
    print(f"Skipping {len(sent_ids)} post(s) already sent in the last {SENT_RETENTION_HOURS:g}h.")

    print(f"Fetching top {per_section} per section (image/video/gif)...")
    sections = get_top_memes_by_section(per_section, PREVIEWS_DIR, sent_ids)

    total = sum(len(sections[k]) for k, _, _ in SECTIONS)
    if total == 0:
        print("No memes found.")
        with open(os.path.join(EMAIL_DIR, "meta.json"), "w") as f:
            json.dump({"total": 0}, f)
        if LAST_FEED_POST_COUNT == 0:
            report_status("error", "9GAG trả về 0 bài, không gửi email.")
            write_latest(0, "9GAG feed returned 0 posts")
        elif LAST_CANDIDATE_COUNT:
            # The feed had new posts but none could be downloaded.
            report_status("error", f"Có {LAST_CANDIDATE_COUNT} meme mới nhưng không tải được cái nào, không gửi email.")
            write_latest(0, "memes found but none downloaded")
        else:
            write_latest(0, "no new memes")
            with open(os.path.join(EMAIL_DIR, "meta.json"), "w") as f:
                json.dump({"total": 0, "status": "no new memes"}, f)
        return

    animated_count = sum(1 for m in all_memes(sections) if m["has_gif_preview"])
    animatable_count = len(sections["video"]) + len(sections["gif"])
    print(f"Animated previews: {animated_count}/{animatable_count} video+gif posts converted successfully.")
    if animatable_count and animated_count < animatable_count:
        print("Some video/gif posts fell back to a static thumbnail — check ffmpeg errors above.", file=sys.stderr)

    image_base_url = resolve_image_base_url()

    timezone_name = os.environ.get("TIMEZONE", "Asia/Ho_Chi_Minh")
    try:
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo(timezone_name))
    except Exception:
        now = datetime.now()
    timestamp = now.strftime("%b %d, %Y %I:%M %p")

    subject = f"Top {total} memes of the day - {timestamp}"
    html = build_html(sections, columns, image_base_url)
    text = build_plain_text(sections)

    with open(os.path.join(EMAIL_DIR, "subject.txt"), "w") as f:
        f.write(subject)
    with open(os.path.join(EMAIL_DIR, "body.html"), "w") as f:
        f.write(html)
    with open(os.path.join(EMAIL_DIR, "body.txt"), "w") as f:
        f.write(text)
    with open(os.path.join(EMAIL_DIR, "meta.json"), "w") as f:
        json.dump({"total": total, "ids": [str(m["id"]) for m in all_memes(sections)],
                   "memes": [{"id": str(m["id"]), "title": m["title"], "url": m["post_url"],
                              "image": f"{image_base_url}/{quote(m['filename'])}",
                              "meta": f"{m['votes']:,} upvotes" + (" · GIF" if m["has_gif_preview"] else "")}
                             for m in all_memes(sections)]}, f, ensure_ascii=False)
    write_latest(total, "ok")

    print(f"Generated {total} meme(s). Images saved to ./{PREVIEWS_DIR}/, email saved to ./{EMAIL_DIR}/")


def cmd_send():
    sender, app_password, recipient = botkit.require_env(
        "GMAIL_ADDRESS", "GMAIL_APP_PASSWORD", "MEME_RECIPIENT")

    with open(os.path.join(EMAIL_DIR, "meta.json")) as f:
        meta = json.load(f)
    if meta.get("total", 0) == 0:
        print("No memes were found in the generate step — not sending an email.")
        return

    draft = botkit.read_draft(EMAIL_DIR)
    msg = botkit.build_email(draft["subject"], sender, recipient, draft["text"], draft["html"])
    botkit.send_email(msg, sender, app_password)

    print(f"Sent to {recipient}!")

    # Only record posts as sent once the email actually went out, so a failed
    # send doesn't hide those posts from the next run.
    save_sent_ids(load_sent_ids(), meta.get("ids", []))
    print(f"Recorded {len(meta.get('ids', []))} post ID(s) in {STATE_FILE}.")


def cmd_digest():
    """Save the generated memes for emailer-dashboard's morning summary email
    (docs/digest.json) and record them as sent. A run whose feed failed saves
    nothing, so the next run tries again."""
    with open(os.path.join(EMAIL_DIR, "meta.json")) as f:
        meta = json.load(f)
    memes = meta.get("memes") or []
    if not memes and meta.get("status") != "no new memes":
        print("No memes this run (the feed failed or nothing could be downloaded) - nothing saved.")
        return
    botkit.save_digest(items=memes, link=("Xem thêm trên 9GAG", "https://9gag.com/hot"))
    save_sent_ids(load_sent_ids(), meta.get("ids", []))
    botkit.mark_daily_done()
    print(f"Saved {len(memes)} meme(s) to {botkit.DIGEST_FILE} and recorded them as sent.")


def main():
    commands = {"generate": cmd_generate, "digest": cmd_digest, "send": cmd_send}
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        print("Usage: python 9gag_top_meme_emailer.py [generate|digest|send]", file=sys.stderr)
        sys.exit(1)
    commands[sys.argv[1]]()


if __name__ == "__main__":
    main()
