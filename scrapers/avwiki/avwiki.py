#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""av-wiki.net scene scraper for Stash.

Modes (JSON payload on stdin), matching the stashapp script contract:
  sceneByURL           {"url": "..."}            -> single ScrapedScene
  sceneByName          {"q": "..."}              -> list of candidates
  sceneByFragment      full scene fragment       -> single ScrapedScene
  sceneByQueryFragment query fragment            -> single ScrapedScene
  performerByURL       {"url": "..."}            -> single ScrapedPerformer
  performerByName      {"name": "..."}           -> list of candidates
  performerByFragment  full performer fragment   -> single ScrapedPerformer

The site is a WordPress (emanon-pro) movie index: every work page is
/<code-lowercase>/ and carries a <dl class="dltable"> spec table, e.g.

  メーカー / レーベル / シリーズ / 素人名義 / AV女優名 /
  メーカー品番 / MGS品番 / FANZA品番 / SOKMIL品番 / 配信開始日

The cover lives in <div class="article-thumbnail"> inside the post header.
Pages of actresses / series / labels have no dltable and are rejected.
Actress pages (/av-actress/<slug>/) are WordPress tag archives: they carry
the name, the number of works and the page URL, but no portrait.
Container already has HTTP(S)_PROXY configured; urllib picks it up.
"""
import base64
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

from lxml import html as LH

BASE = "https://av-wiki.net"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
TIMEOUT = 30
RETRIES = 3
MAX_CANDIDATES = 10
LOG_PATH = os.environ.get("AVWIKI_LOG", "/tmp/avwiki_debug.log")

# Name placeholders used by the site for unidentified / compilation works.
UNKNOWN_NAMES = {"(≥o≤)", "（≥o≤）", "＊＊＊", "***", "???", "？", "不明", "-"}

# Trailing boilerplate of og:title.
TITLE_SUFFIX = re.compile(
    r"(?:に出てるAV女優は誰？\s*名前は？|に出てるAV女優名まとめ|に出てるAV女優は誰？"
    r"|に出てるAV女優名|のAV女優名まとめ)\s*$")

# Code shapes: HAWA-392, 198HAWA-392, 1hawa00392, 200GANA-3479, C-2998
CODE_RE = re.compile(r"^(\d*)([A-Za-z]+)[-_ ]?(\d+)$")

# /av-actress/<slug>/  (slug may be percent-encoded Japanese)
ACTRESS_RE = re.compile(r"/av-actress/([^/?#]+)/?$", re.I)
ACTRESS_TITLE_SUFFIX = re.compile(r"の出演作一覧.*$")


def logline(msg):
    """Always-on trace to /tmp so real UI invocations can be diagnosed."""
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (datetime.now().isoformat(timespec="seconds"), msg))
    except Exception:  # noqa: BLE001
        pass


def squeeze(s):
    return " ".join((s or "").split())


def text_of(el):
    if el is None:
        return ""
    return squeeze(el.text_content())


def norm_image(url):
    """Drop the CDN query string so the original (large) artwork is used.

    DMM hands out ".../smuk349jp.jpg?w=300&h=300&f=webp" (31 KB) while the
    bare path is the full 404 KB poster.
    """
    if not url:
        return ""
    return url.split("?", 1)[0]


def fetch(url, as_text=True):
    """GET with retries; the site's WAF drops connections now and then."""
    last = None
    for attempt in range(RETRIES):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": UA, "Accept-Language": "ja,en;q=0.8"})
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                raw = r.read()
            return raw.decode("utf-8", errors="replace") if as_text else raw
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (404, 410):
                return None
        except Exception as e:  # noqa: BLE001
            last = e
        time.sleep(0.6 * (attempt + 1))
    logline("FETCH FAIL %s %s" % (url, last))
    return None


def parse_dltable(doc):
    """Work spec table as {label: <dd> element}; first table wins."""
    for dl in doc.xpath("//dl[contains(@class,'dltable')]"):
        pairs = {}
        for dt, dd in zip(dl.xpath("./dt"), dl.xpath("./dd")):
            label = squeeze(dt.text_content())
            if label and label not in pairs:
                pairs[label] = dd
        if pairs:
            return pairs
    return {}


def pick(pairs, *labels):
    for label in labels:
        if label in pairs:
            return pairs[label]
    return None


def performers_of(dd):
    names = []
    if dd is None:
        return names
    for a in dd.xpath(".//a"):
        name = squeeze(a.text_content())
        if name and name not in UNKNOWN_NAMES and name not in names:
            names.append(name)
    if not names:
        for part in re.split(r"[/／、,]", text_of(dd)):
            part = part.strip()
            if part and part not in UNKNOWN_NAMES and part not in names:
                names.append(part)
    return [n for n in names if not is_placeholder(n)]


def is_placeholder(name):
    if name in UNKNOWN_NAMES:
        return True
    # "＊＊＊" is the site's marker for compilations / no credited actress.
    stripped = name.replace("＊", "").replace("*", "").strip()
    return stripped == ""


def best_srcset(img):
    """Largest candidate of a data-srcset, so candidate cards show the poster."""
    srcset = (img.get("data-srcset") or "").strip()
    best = ""
    best_w = -1
    for part in srcset.split(","):
        bits = part.strip().split()
        if not bits:
            continue
        width = 0
        if len(bits) > 1:
            m = re.match(r"^(\d+)w$", bits[1])
            if m:
                width = int(m.group(1))
        if width > best_w:
            best, best_w = bits[0], width
    return best


def clean_title(raw):
    title = squeeze(raw)
    title = TITLE_SUFFIX.sub("", title).strip()
    return title


def parse_scene(doc, url):
    pairs = parse_dltable(doc)
    code_dd = pick(pairs, "メーカー品番")
    if code_dd is None:
        return {}  # actress / series / label archive page, not a work page

    scene = {}
    code = text_of(code_dd)

    title = text_of(pick(pairs, "作品タイトル"))
    if not title:
        og = doc.xpath("//meta[@property='og:title']/@content")
        if og:
            title = clean_title(og[0])
    if not title:
        head = doc.xpath("//div[contains(@class,'blockquote-like')]//p")
        if head:
            title = squeeze(text_of(head[0]))
            title = re.sub(r"^【[^】]*】\s*", "", title)

    date = text_of(pick(pairs, "配信開始日", "発売日", "配信日"))
    if not date:
        tm = doc.xpath("//time/@datetime")
        if tm:
            date = tm[0][:10]

    studio = text_of(pick(pairs, "メーカー", "レーベル"))

    # Cover: first real image inside the post header.
    image = ""
    thumbs = doc.xpath("//div[contains(@class,'article-thumbnail')]//img")
    for img in thumbs:
        src = (img.get("src") or "").strip()
        if not src or src.startswith("data:"):
            src = (img.get("data-src") or "").strip()
        if src.startswith("http"):
            image = norm_image(src)
            break

    tags = []
    for label in ("シリーズ", "レーベル", "ジャンル"):
        val = text_of(pick(pairs, label))
        if val and val != studio and val not in tags:
            tags.append(val)

    performers = []
    dd = pick(pairs, "AV女優名", "女優名", "出演者")
    performers = performers_of(dd)

    details_lines = []
    qa = doc.xpath("//div[contains(@class,'qaContainer')]//dd")
    if qa:
        qa_text = squeeze(text_of(qa[0]))
        if qa_text:
            details_lines.append(qa_text)
    spec = []
    for label in ("メーカー", "レーベル", "シリーズ", "素人名義", "プロフ",
                  "作品タイトル", "配信開始日"):
        val = text_of(pick(pairs, label))
        if val:
            spec.append("%s: %s" % (label, val))
    if spec:
        details_lines.append("\n".join(spec))

    if code:
        scene["code"] = code
    if title:
        scene["title"] = title
    if date and re.match(r"^\d{4}-\d{2}-\d{2}$", date):
        scene["date"] = date
    if image:
        scene["image"] = image
    if studio:
        scene["studio"] = {"name": studio}
    if performers:
        scene["performers"] = [{"name": p} for p in performers]
    if tags:
        scene["tags"] = [{"name": t} for t in tags]
    if details_lines:
        scene["details"] = "\n\n".join(details_lines)
    scene["urls"] = [url]
    return scene


def fetch_scene(url):
    if not url.startswith("http"):
        url = BASE + url
    html_text = fetch(url)
    if not html_text:
        return {}
    try:
        doc = LH.fromstring(html_text)
    except Exception as e:  # noqa: BLE001
        logline("PARSE FAIL %s %s" % (url, e))
        return {}
    scene = parse_scene(doc, url)
    return scene or {}


def fetch_scene_by_slug(slug):
    slug = slug.strip().strip("/")
    if not slug:
        return {}
    return fetch_scene("%s/%s/" % (BASE, slug))


def slug_variants(code):
    """Slug guesses for a code: HAWA-392 -> hawa-392, 1hawa00392 -> hawa-392."""
    out = []

    def add(value):
        value = value.strip().strip("/").lower()
        if value and value not in out:
            out.append(value)

    raw = squeeze(code).lower()
    m = CODE_RE.match(squeeze(code))
    if m:
        letters, num = m.group(2).lower(), m.group(3)
        digits = num.lstrip("0") or "0"
        if digits != num:
            # zero-padded numbers are the store's format, not the slug's
            add("%s-%s" % (letters, digits))
    add(raw)
    if m:
        digits = num.lstrip("0") or "0"
        add("%s-%s" % (letters, digits))
        add("%s%s" % (letters, digits))
    return out


def parse_cards(html_text):
    """Search results -> light candidate list (url + title/code/actress/image)."""
    try:
        doc = LH.fromstring(html_text)
    except Exception:  # noqa: BLE001
        return []
    out = []
    seen = set()
    for art in doc.xpath("//article[contains(@class,'archive-list')]"):
        links = art.xpath(".//div[contains(@class,'read-more')]//a/@href")
        if not links:
            continue
        url = links[0]
        if url in seen:
            continue
        seen.add(url)
        item = {"urls": [url]}
        h2 = art.xpath(".//h2[contains(@class,'archive-header-title')]")
        title = ""
        if h2:
            title = squeeze(h2[0].get("title") or h2[0].text_content())
        if title:
            item["title"] = clean_title(title)
        meta = art.xpath(".//ul[contains(@class,'post-meta')]/li")
        for li in meta:
            if li.xpath("./a"):
                continue
            val = squeeze(li.text_content())
            if re.search(r"[A-Za-z]", val) and re.search(r"\d", val):
                item["code"] = val
                break
        acts = []
        for a in art.xpath(".//li[contains(@class,'actress-name')]//a"):
            name = squeeze(a.text_content())
            if name and not is_placeholder(name) and name not in acts:
                acts.append(name)
        if acts:
            item["performers"] = [{"name": a} for a in acts]
        img = art.xpath(".//div[contains(@class,'eye-catch')]//img")
        if img:
            src = best_srcset(img[0]) or (img[0].get("data-src") or "").strip() \
                or (img[0].get("src") or "").strip()
            if src.startswith("http"):
                item["image"] = norm_image(src)
        out.append(item)
        if len(out) >= MAX_CANDIDATES:
            break
    return out


def search_keyword(text):
    """Keyword the WordPress search can actually match.

    The site indexes words, not symbols: ``?s=<title> 🌺`` returns zero cards
    even though the bare title is a one-hit (verified 2026-12-16 on
    /aczd-244/, /aiav-048/ and /200gana-3489/). Emoji, punctuation and control
    characters are replaced by spaces so the remaining words stay searchable.
    """
    out = []
    for ch in text or "":
        if unicodedata.category(ch)[0] in ("P", "S", "Z", "C", "M"):
            out.append(" ")
        else:
            out.append(ch)
    return " ".join("".join(out).split())


def search_cards(query):
    if not query:
        return []
    tried = set()
    for q in (query, search_keyword(query)):
        if not q or q in tried:
            continue
        tried.add(q)
        html_text = fetch("%s/?s=%s" % (BASE, urllib.parse.quote(q)))
        if not html_text:
            continue
        cards = parse_cards(html_text)
        if cards:
            return cards
    return []


def search_first_url(query):
    for cand in search_cards(query):
        urls = cand.get("urls") or []
        if urls:
            return urls[0]
    return None


def is_actress_url(url):
    return bool(ACTRESS_RE.search((url or "").strip()))


def profile_pairs(doc):
    """The actress profile <dl> (no class): AV女優名 / 別名義 / 生年月日 / サイズ / SNS."""
    for dl in doc.xpath("//dl"):
        pairs = {}
        for dt, dd in zip(dl.xpath("./dt"), dl.xpath("./dd")):
            key = re.sub(r"[\s：:]+$", "", squeeze(dt.text_content()))
            if key and key not in pairs:
                pairs[key] = dd
        if set(pairs) & {"AV女優名", "別名義", "生年月日", "サイズ"}:
            return pairs
    return {}


def parse_birthdate(text):
    m = re.search(r"(\d{4})\s*[年./-]\s*(\d{1,2})\s*[月./-]\s*(\d{1,2})", text)
    if not m:
        return ""
    y, mo, d = (int(x) for x in m.groups())
    if not (1 <= mo <= 12 and 1 <= d <= 31):
        return ""
    return "%04d-%02d-%02d" % (y, mo, d)


def parse_size(text):
    """'T152  B85(D)  W56  H84' / 'T163-B88-W59-H88' -> height + measurements."""
    t = squeeze(text)
    height = ""
    m = re.search(r"T\s*(\d{2,3})", t)
    if m:
        height = m.group(1)
    parts = []
    bust = re.search(r"B\s*(\d{2,3})", t)
    if bust:
        cup = re.search(r"B\s*\d{2,3}\s*[（(]\s*([A-Za-z]{1,3})\s*[)）]", t)
        parts.append("B%s%s" % (bust.group(1), "(%s)" % cup.group(1).upper() if cup else ""))
    waist = re.search(r"W\s*(\d{2,3})", t)
    if waist:
        parts.append("W%s" % waist.group(1))
    hip = re.search(r"H\s*(\d{2,3})", t)
    if hip:
        parts.append("H%s" % hip.group(1))
    return height, " ".join(parts)


def inline_image(url):
    """Return a data URI for hosts Stash's own downloader cannot reach.

    Stash fetches ScrapedPerformer.image itself and that client has no proxy:
    pbs.twimg.com answers EOF, the portrait is dropped, and the log shows
    "Could not set image using URL". The script does have the proxy, so fetch
    the bytes here and hand Stash a data URI instead.
    """
    if not url or url.startswith("data:"):
        return url
    raw = fetch(url, as_text=False)
    if not raw or len(raw) < 256:
        return url
    ext = "jpeg"
    head = raw[:12]
    if head.startswith(b"\x89PNG"):
        ext = "png"
    elif head[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        ext = "webp"
    elif head.startswith(b"GIF8"):
        ext = "gif"
    return "data:image/%s;base64,%s" % (ext, base64.b64encode(raw).decode("ascii"))


def parse_performer(doc, url):
    """Actress page -> ScrapedPerformer.

    Some archives carry a profile block (reading, aliases, birthdate, sizes,
    SNS); older ones only list her works. Fill what the page really has and
    leave the rest empty: the site publishes no portrait, so no image.
    """
    heads = doc.xpath("//div[contains(@class,'archive-title')]//h1")
    if not heads:
        return {}  # not an actress tag archive
    name = ACTRESS_TITLE_SUFFIX.sub("", squeeze(heads[0].text_content())).strip()
    if not name or is_placeholder(name):
        return {}

    performer = {"name": name, "urls": [url]}
    pairs = profile_pairs(doc)

    official = text_of(pairs.get("AV女優名"))
    if official:
        reading = re.search(r"[（(]\s*([^）)]+?)\s*[）)]", official)
        if reading:
            performer["disambiguation"] = squeeze(reading.group(1))

    aliases = []
    raw_alias = text_of(pairs.get("別名義"))
    for part in re.split(r"[/／、,，]", raw_alias):
        part = part.strip(" -–—\u3000")
        if part and part not in aliases and part != name and not re.match(r"^[-–—\s]+$", part):
            aliases.append(part)
    if aliases:
        # ScrapedPerformer.aliases is a single string, not a list.
        performer["aliases"] = ", ".join(aliases)

    birth = parse_birthdate(text_of(pairs.get("生年月日")))
    if birth:
        performer["birthdate"] = birth

    height, measurements = parse_size(text_of(pairs.get("サイズ")))
    if height:
        performer["height"] = height
    if measurements:
        performer["measurements"] = measurements

    sns = pairs.get("SNS")
    if sns is not None:
        for a in sns.xpath(".//a"):
            href = (a.get("href") or "").strip()
            if href.startswith("http") and href not in performer["urls"]:
                performer["urls"].append(href)

    # Portrait: the archive carries one (X avatar or a DMM still) inside
    # div.actress-image; newer entries without SNS have no picture at all.
    for img in doc.xpath("//div[contains(@class,'actress-image')]//img"):
        src = (img.get("src") or "").strip()
        if not src or src.startswith("data:"):
            src = (img.get("data-src") or "").strip()
        if src.startswith("http") and "no-img" not in src:
            performer["image"] = inline_image(src)
            break

    count = ""
    cnt = doc.xpath("//div[contains(@class,'archive-description')]//p[contains(@class,'count')]")
    if cnt:
        m = re.search(r"(\d+)", squeeze(cnt[0].text_content()))
        if m:
            count = m.group(1)

    intro = []
    for p in doc.xpath("//div[contains(@class,'archive-description')]//p"):
        if "count" in (p.get("class") or ""):
            continue
        text = squeeze(p.text_content())
        if text and len(text) > 10 and text not in intro:
            intro.append(text)

    details = []
    if intro:
        details.append("\n".join(intro))
    if count:
        details.append("出演作タイトル数: %s（av-wiki.net 収録分）" % count)
    if details:
        performer["details"] = "\n\n".join(details)
    return performer


def fetch_performer(url):
    if not url:
        return {}
    if not url.startswith("http"):
        url = BASE + url
    if not is_actress_url(url):
        return {}
    html_text = fetch(url)
    if not html_text:
        return {}
    try:
        doc = LH.fromstring(html_text)
    except Exception as e:  # noqa: BLE001
        logline("PERFORMER PARSE FAIL %s %s" % (url, e))
        return {}
    return parse_performer(doc, url)


def search_performers(query):
    """Site search -> actress archive links found on the result page."""
    if not query:
        return []
    html_text = fetch("%s/?s=%s" % (BASE, urllib.parse.quote(query)))
    if not html_text:
        return []
    try:
        doc = LH.fromstring(html_text)
    except Exception:  # noqa: BLE001
        return []
    order, counts, labels = [], {}, {}
    for a in doc.xpath("//a[contains(@href,'/av-actress/')]"):
        href = (a.get("href") or "").strip()
        m = ACTRESS_RE.search(href)
        if not m:
            continue
        slug = m.group(1)
        if slug.lower() == "unknown":
            continue
        name = squeeze(a.text_content())
        if not name:
            continue
        key = re.sub(r"#.*$", "", href).rstrip("/") + "/"
        if key not in counts:
            order.append(key)
            counts[key] = 0
            labels[key] = name
        counts[key] += 1
    wanted = squeeze(query)
    order.sort(key=lambda k: (0 if labels[k] == wanted else 1, -counts[k]))
    out = [{"name": labels[k], "urls": [k]} for k in order[:MAX_CANDIDATES]]
    # Stash fills the form straight from these candidates, so a bare name would
    # be all the user gets. Enrich the best hit in place (one extra request).
    if out:
        detail = fetch_performer(order[0])
        if detail:
            out[0] = detail
    return out


def resolve_performer(payload):
    """Fragment payload -> actress archive URL. URL first, then name search."""
    if not isinstance(payload, dict):
        return None
    url = find_site_url(payload)
    if url and is_actress_url(url):
        return url
    name = squeeze(payload.get("name") or "")
    if name and not is_placeholder(name):
        cands = search_performers(name)
        if cands:
            return (cands[0].get("urls") or [None])[0]
    return None


def find_site_url(payload):
    """First av-wiki URL carried by the payload, else None."""
    if isinstance(payload, dict):
        v = payload.get("url")
        if isinstance(v, str) and "av-wiki.net/" in v:
            return v.strip()
        urls = payload.get("urls")
        if isinstance(urls, list):
            for u in urls:
                if isinstance(u, str) and "av-wiki.net/" in u:
                    return u.strip()
        for val in payload.values():
            if isinstance(val, str):
                m = re.search(r"https?://(?:www\.)?av-wiki\.net/[^\s\"'<>]+", val)
                if m:
                    return m.group(0)
    return None


CODE_SCAN = re.compile(r"(?<![A-Za-z0-9])((?:\d{2,4})?[A-Za-z]{2,8})[-_ ]?(\d{2,6})(?![0-9])")
BRACKETED = re.compile(r"\[[^\]]*\]|\([^)]*\)|【[^】]*】|（[^）]*）")


def _scan_codes(text):
    out = []
    for m in CODE_SCAN.finditer(text or ""):
        head, num = m.group(1), m.group(2)
        if not head or len(num) < 2:
            continue
        code = "%s-%s" % (head, num)
        if code.upper() not in [x.upper() for x in out]:
            out.append(code)
    return out


def codes_in(text):
    """Candidate codes inside free text (mostly a filename like 'ipx-123.mkv').

    Bracketed parts are scanned second: they are usually release-group
    watermarks ('[hhd800.com]'), while a real code sits outside the brackets.
    """
    if not text:
        return []
    outside = _scan_codes(BRACKETED.sub(" ", text))
    for code in _scan_codes(text):
        if code.upper() not in [x.upper() for x in outside]:
            outside.append(code)
    return outside


def payload_texts(payload):
    """Filename-ish strings carried by a scene fragment."""
    texts = []
    for key in ("path", "filename"):
        val = payload.get(key)
        if isinstance(val, str):
            texts.append(val)
    files = payload.get("files")
    if isinstance(files, list):
        for item in files[:5]:
            if not isinstance(item, dict):
                continue
            for key in ("path", "basename"):
                val = item.get(key)
                if isinstance(val, str):
                    texts.append(val)
    return texts


def resolve_one(payload):
    """Fragment payload -> work URL. Priority: URL -> code -> filename code -> title."""
    if not isinstance(payload, dict):
        return None
    url = find_site_url(payload)
    if url:
        return url
    code = squeeze(payload.get("code") or "")
    title = squeeze(payload.get("title") or "")
    queries = [code] if code else []
    # Scenes usually arrive without a code; the number lives in the filename.
    for text in payload_texts(payload):
        for found in codes_in(text):
            if found not in queries:
                queries.append(found)
    if title:
        for found in codes_in(title):
            if found not in queries:
                queries.append(found)
    if title:
        queries.append(title)
    for query in queries:
        if not query:
            continue
        if CODE_RE.match(query):
            for slug in slug_variants(query)[:2]:
                if fetch_scene_by_slug(slug):
                    return "%s/%s/" % (BASE, slug)
        found = search_first_url(query)
        if found:
            return found
    return None


def emit(obj):
    payload = json.dumps(obj, ensure_ascii=False)
    logline("RESULT %s" % payload[:1200])
    sys.stdout.write(payload)
    sys.stdout.write("\n")
    sys.stdout.flush()


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "sceneByURL"
    raw = ""
    try:
        if not sys.stdin.isatty():
            raw = sys.stdin.read() or ""
    except Exception:  # noqa: BLE001
        raw = ""
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:  # noqa: BLE001
        payload = {}
    logline("MODE %s RAW %s" % (mode, raw[:800]))

    try:
        if mode == "sceneByURL":
            url = find_site_url(payload)
            emit(fetch_scene(url) if url else {})
        elif mode == "sceneByName":
            # Stash sends the query under "q"; "name" / "title" stay accepted
            # for manual runs and older Stash builds.
            name = squeeze(payload.get("q") or payload.get("name")
                           or payload.get("title") or "") \
                if isinstance(payload, dict) else ""
            emit(search_cards(name))
        elif mode in ("sceneByFragment", "sceneByQueryFragment"):
            url = resolve_one(payload)
            emit(fetch_scene(url) if url else {})
        elif mode == "performerByURL":
            url = find_site_url(payload)
            emit(fetch_performer(url) if url else {})
        elif mode == "performerByName":
            name = squeeze(payload.get("name") or "") if isinstance(payload, dict) else ""
            emit(search_performers(name) if name else [])
        elif mode == "performerByFragment":
            url = resolve_performer(payload)
            emit(fetch_performer(url) if url else {})
        else:
            emit({})
    except Exception as e:  # noqa: BLE001
        logline("ERROR %s: %s" % (type(e).__name__, e))
        emit({})


if __name__ == "__main__":
    main()
