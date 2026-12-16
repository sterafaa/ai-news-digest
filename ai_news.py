#!/usr/bin/env python3
"""
AI News Digest — збирає новини про штучний інтелект з кількох джерел
і створює одну HTML-сторінку (ai_digest.html), яку можна відкрити в браузері.

Не потребує встановлення додаткових бібліотек (тільки Python 3.8+).

Запуск:
    python ai_news.py            # створити ai_digest.html
    python ai_news.py --open     # створити і відкрити в браузері
    python ai_news.py --days 3   # лише за останні 3 дні

Щоб додати або прибрати джерело — відредагуйте списки FEEDS і HN_QUERIES нижче.
"""

import argparse
import concurrent.futures as cf
import html
import json
import re
import sys
import urllib.parse
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

# ----------------------------------------------------------------------------
# НАЛАШТУВАННЯ — змінюйте тут
# ----------------------------------------------------------------------------

DAYS_BACK = 7          # за скільки днів показувати новини
MAX_PER_SOURCE = 15    # максимум матеріалів з одного джерела
TIMEOUT = 20           # секунд на один запит
HN_MIN_POINTS = 100    # мінімум балів на Hacker News (щоб відсіяти шум)
PAPERS_LIMIT = 15      # скільки статей показувати з Hugging Face Papers

# (категорія, назва, адреса RSS/Atom-стрічки)
FEEDS = [
    ("Лабораторії", "OpenAI", "https://openai.com/news/rss.xml"),
    ("Лабораторії", "Anthropic",
     "https://raw.githubusercontent.com/Olshansk/rss-feeds/main/feeds/feed_anthropic_news.xml"),
    # Якщо адрес кілька — скрипт пробує їх по черзі, поки одна не спрацює
    ("Лабораторії", "Google DeepMind",
     ["https://deepmind.google/blog/rss.xml", "https://deepmind.google/blog/feed"]),
    ("Лабораторії", "Google AI",
     ["https://blog.google/innovation-and-ai/technology/ai/rss/",
      "https://blog.google/technology/ai/rss/"]),
    ("Лабораторії", "Hugging Face", "https://huggingface.co/blog/feed.xml"),
    ("Медіа", "TechCrunch AI",
     "https://techcrunch.com/category/artificial-intelligence/feed/"),
    ("Медіа", "The Verge AI",
     "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml"),
    ("Медіа", "MIT Technology Review",
     "https://www.technologyreview.com/topic/artificial-intelligence/feed"),
    # Reddit блокує скрипти (помилка 429), тому вимкнено. Розкоментуйте, якщо хочете спробувати:
    # ("Спільноти", "r/LocalLLaMA",
    # ["https://www.reddit.com/r/LocalLLaMA/top.rss?t=week",
    # "https://www.reddit.com/r/LocalLLaMA/top/.rss?t=week",
    # "https://old.reddit.com/r/LocalLLaMA/top/.rss?t=week",
    # "https://www.reddit.com/r/LocalLLaMA/.rss"]),
]

# Пошукові запити для Hacker News (через публічне API Algolia)
HN_QUERIES = ["LLM", "OpenAI", "Anthropic", "Gemini", "AI model"]

UA = "Mozilla/5.0 (compatible; AI-News-Digest/1.0)"


# ----------------------------------------------------------------------------
# Допоміжні функції
# ----------------------------------------------------------------------------

def http_get(url):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "application/rss+xml, application/atom+xml, application/xml, "
                  "application/json, text/xml;q=0.9, */*;q=0.5",
        "Accept-Encoding": "identity",   # без стиснення, щоб XML читався напряму
    })
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.read()


def strip_ns(tag):
    return tag.rsplit("}", 1)[-1]


def parse_date(value):
    if not value:
        return None
    value = value.strip()
    try:
        dt = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def clean(text, limit=240):
    text = re.sub(r"<[a-zA-Z/!][^>]*>", " ", text or "")  # лише справжні теги, не "a < b"
    text = html.unescape(re.sub(r"\s+", " ", text)).strip()
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0] + "…"


def safe_url(url):
    url = (url or "").strip()
    return url if url.startswith(("http://", "https://")) else ""


def parse_feed(data):
    """Розбирає RSS 2.0 та Atom. Повертає список словників."""
    data = data.lstrip(b"\xef\xbb\xbf \t\r\n")  # прибираємо BOM і пробіли на початку
    if not data.startswith(b"<") or data[:15].lower().startswith((b"<!doctype html", b"<html")):
        raise ValueError("відповідь не є RSS/Atom (схоже на HTML-сторінку)")
    root = ET.fromstring(data)
    out = []
    for el in root.iter():
        if strip_ns(el.tag) not in ("item", "entry"):
            continue
        f = {}
        for child in el:
            name = strip_ns(child.tag)
            if name == "link":
                href = child.get("href")
                if href and child.get("rel") in (None, "alternate"):
                    f.setdefault("link", href)
                elif child.text and child.text.strip():
                    f.setdefault("link", child.text.strip())
            elif name in ("title", "description", "summary", "content",
                          "pubDate", "published", "updated", "date"):
                f.setdefault(name, child.text or "")
        date = parse_date(f.get("pubDate") or f.get("published")
                          or f.get("updated") or f.get("date"))
        out.append({
            "title": clean(f.get("title"), 200),
            "link": safe_url(f.get("link")),
            "date": date,
            "summary": clean(f.get("description") or f.get("summary")
                             or f.get("content")),
        })
    return out


# ----------------------------------------------------------------------------
# Збирачі даних
# ----------------------------------------------------------------------------

def collect_feed(category, name, urls):
    if isinstance(urls, str):
        urls = [urls]
    last_error = None
    for url in urls:
        try:
            items = parse_feed(http_get(url))
            return [dict(i, source=name, category=category) for i in items]
        except Exception as exc:
            last_error = f"{url} → {type(exc).__name__}: {exc}"
    raise RuntimeError(last_error)


def collect_hn():
    since = int((datetime.now(timezone.utc) - timedelta(days=DAYS_BACK)).timestamp())
    seen, items = set(), []
    for q in HN_QUERIES:
        params = urllib.parse.urlencode({
            "query": q,
            "tags": "story",
            "numericFilters": f"created_at_i>{since},points>{HN_MIN_POINTS}",
            "hitsPerPage": 30,
        })
        data = json.loads(http_get("https://hn.algolia.com/api/v1/search?" + params))
        for hit in data.get("hits", []):
            oid = hit.get("objectID")
            if oid in seen:
                continue
            seen.add(oid)
            discussion = f"https://news.ycombinator.com/item?id={oid}"
            items.append({
                "title": clean(hit.get("title"), 200),
                "link": safe_url(hit.get("url")) or discussion,
                "date": parse_date(hit.get("created_at")),
                "summary": f"{hit.get('points', 0)} балів · "
                           f"{hit.get('num_comments', 0)} коментарів · обговорення: {discussion}",
                "source": "Hacker News",
                "category": "Спільноти",
            })
    items.sort(key=lambda i: i["date"] or datetime.min.replace(tzinfo=timezone.utc),
               reverse=True)
    return items


def collect_papers():
    """Hugging Face Daily Papers — добірка найпопулярніших нових наукових статей."""
    data = json.loads(http_get("https://huggingface.co/api/daily_papers"))
    items = []
    for row in data:
        paper = row.get("paper") or {}
        pid = paper.get("id")
        if not pid:
            continue
        items.append({
            "title": clean(paper.get("title") or row.get("title"), 200),
            "link": f"https://huggingface.co/papers/{pid}",
            "date": parse_date(row.get("publishedAt") or paper.get("publishedAt")),
            "summary": clean(paper.get("summary") or row.get("summary")),
            "source": "HF Papers",
            "category": "Наукові статті",
            "_votes": paper.get("upvotes") or 0,
        })
    items.sort(key=lambda i: i["_votes"], reverse=True)
    for i in items:
        i.pop("_votes", None)
    return items[:PAPERS_LIMIT]


# ----------------------------------------------------------------------------
# Збірка дайджесту
# ----------------------------------------------------------------------------

def gather():
    jobs = [(name, collect_feed, (cat, name, url)) for cat, name, url in FEEDS]
    jobs.append(("Hacker News", collect_hn, ()))
    jobs.append(("HF Papers", collect_papers, ()))

    items, errors = [], []
    with cf.ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(fn, *args): name for name, fn, args in jobs}
        for fut in cf.as_completed(futures):
            name = futures[fut]
            try:
                items.extend(fut.result())
            except Exception as exc:  # одне зламане джерело не повинне ламати все
                errors.append(f"{name}: {type(exc).__name__}: {exc}")
    return items, errors


def build_digest(items, errors, days):
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    per_source, kept = {}, []
    for it in sorted(items, key=lambda i: i["date"] or cutoff, reverse=True):
        if not it["date"] or it["date"] < cutoff or not it["title"] or not it["link"]:
            continue
        n = per_source.get(it["source"], 0)
        if n >= MAX_PER_SOURCE:
            continue
        per_source[it["source"]] = n + 1
        kept.append(dict(it, date=it["date"].isoformat()))
    return {
        "generated": datetime.now(timezone.utc).isoformat(),
        "days": days,
        "items": kept,
        "errors": errors,
    }


PAGE = """<!DOCTYPE html>
<html lang="uk">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AI-дайджест</title>
<style>
  :root { --bg:#fafaf9; --card:#fff; --text:#1c1917; --muted:#78716c; --line:#e7e5e4;
          --accent:#4f46e5; --new:#16a34a; }
  @media (prefers-color-scheme: dark) {
    :root { --bg:#161513; --card:#1f1d1b; --text:#f5f5f4; --muted:#a8a29e;
            --line:#35322f; --accent:#818cf8; --new:#4ade80; }
  }
  * { box-sizing: border-box; }
  body { margin:0; background:var(--bg); color:var(--text);
         font:16px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; }
  main { max-width: 820px; margin: 0 auto; padding: 24px 16px 64px; }
  h1 { font-size: 26px; margin: 0 0 4px; }
  .sub { color: var(--muted); font-size: 14px; margin-bottom: 20px; }
  .controls { display:flex; flex-wrap:wrap; gap:8px; margin-bottom:16px; }
  .controls input { flex:1 1 200px; padding:8px 12px; border-radius:8px;
         border:1px solid var(--line); background:var(--card); color:var(--text); font:inherit; }
  button.chip { padding:6px 12px; border-radius:999px; border:1px solid var(--line);
         background:var(--card); color:var(--text); font:inherit; font-size:14px; cursor:pointer; }
  button.chip.on { background:var(--accent); border-color:var(--accent); color:#fff; }
  article { background:var(--card); border:1px solid var(--line); border-radius:12px;
         padding:14px 16px; margin-bottom:10px; }
  article a { color:var(--text); text-decoration:none; font-weight:600; }
  article a:hover { color:var(--accent); text-decoration:underline; }
  .meta { color:var(--muted); font-size:13px; margin-bottom:4px; display:flex; gap:8px; flex-wrap:wrap; }
  .tag { color:var(--accent); font-weight:600; }
  .badge { color:var(--new); font-weight:700; }
  p.sum { margin:6px 0 0; color:var(--muted); font-size:14px; word-break:break-word; }
  .empty, .err { color:var(--muted); font-size:14px; margin-top:24px; }
</style>
</head>
<body>
<main>
  <h1>AI-дайджест</h1>
  <div class="sub" id="sub"></div>
  <div class="controls">
    <input id="q" type="search" placeholder="Пошук за словом…">
    <span id="chips" style="display:contents"></span>
  </div>
  <div id="list"></div>
  <div class="err" id="err"></div>
</main>
<script>
const DATA = __DATA__;
const items = DATA.items.map(i => Object.assign({}, i, { ts: Date.parse(i.date) }))
                        .sort((a, b) => b.ts - a.ts);
let lastSeen = 0;
try { lastSeen = Number(localStorage.getItem("aiDigestLastSeen") || 0); } catch (e) {}
const fmt = new Intl.DateTimeFormat("uk-UA", { day: "numeric", month: "short",
                                               hour: "2-digit", minute: "2-digit" });
let cat = "Усі", query = "";

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}

function renderChips() {
  const box = document.getElementById("chips");
  box.textContent = "";
  ["Усі", ...new Set(items.map(i => i.category))].forEach(c => {
    const b = el("button", "chip" + (c === cat ? " on" : ""), c);
    b.onclick = () => { cat = c; renderChips(); renderList(); };
    box.appendChild(b);
  });
}

function renderList() {
  const list = document.getElementById("list");
  list.textContent = "";
  const q = query.toLowerCase();
  const shown = items.filter(i =>
    (cat === "Усі" || i.category === cat) &&
    (!q || (i.title + " " + i.summary + " " + i.source).toLowerCase().includes(q)));
  if (!shown.length) list.appendChild(el("div", "empty", "Нічого не знайдено."));
  shown.forEach(i => {
    const a = el("article");
    const meta = el("div", "meta");
    if (lastSeen && i.ts > lastSeen) meta.appendChild(el("span", "badge", "НОВЕ"));
    meta.appendChild(el("span", "tag", i.source));
    meta.appendChild(el("span", "", fmt.format(new Date(i.ts))));
    a.appendChild(meta);
    const link = el("a", "", i.title);
    link.href = i.link; link.target = "_blank"; link.rel = "noopener noreferrer";
    a.appendChild(link);
    if (i.summary) a.appendChild(el("p", "sum", i.summary));
    list.appendChild(a);
  });
}

document.getElementById("sub").textContent =
  "Оновлено " + fmt.format(new Date(DATA.generated)) + " · матеріалів: " + items.length +
  " · за останні " + DATA.days + " дн.";
document.getElementById("q").addEventListener("input", e => { query = e.target.value; renderList(); });
if (DATA.errors.length)
  document.getElementById("err").textContent =
    "Не вдалося завантажити: " + DATA.errors.join(" | ");
renderChips(); renderList();
try { localStorage.setItem("aiDigestLastSeen", String(Date.now())); } catch (e) {}
</script>
</body>
</html>
"""


def write_page(digest, out_path):
    # < замість "<": дані ніколи не можуть закрити <script> чи відкрити коментар
    payload = json.dumps(digest, ensure_ascii=False).replace("<", "\\u003c")
    out_path.write_text(PAGE.replace("__DATA__", payload), encoding="utf-8")


def main():
    global DAYS_BACK
    ap = argparse.ArgumentParser(description="Створює HTML-дайджест новин про ШІ")
    ap.add_argument("--days", type=int, default=DAYS_BACK, help="за скільки днів")
    ap.add_argument("--out", default=str(Path(__file__).with_name("ai_digest.html")),
                    help="куди зберегти сторінку")
    ap.add_argument("--open", action="store_true", help="відкрити у браузері")
    args = ap.parse_args()

    DAYS_BACK = args.days

    print("Збираю новини…")
    items, errors = gather()
    digest = build_digest(items, errors, args.days)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    write_page(digest, out)

    print(f"Готово: {len(digest['items'])} матеріалів → {out}")
    for e in errors:
        print("  ! не вдалося:", e, file=sys.stderr)
    if args.open:
        webbrowser.open(out.resolve().as_uri())


if __name__ == "__main__":
    main()
