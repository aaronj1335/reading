#!/usr/bin/env python3
"""Build the static "personal Goodreads" site from books/*.md into _site/.

Source of truth is one Markdown file per book under books/, each with YAML
frontmatter (title, author, finished, started, tags). This script parses them
and renders:

  _site/index.html        searchable / filterable / sortable list
  _site/stats.html        reading statistics page
  _site/want-to-read.html the "want to read" queue (source: want-to-read.yaml)
  _site/books/<slug>.html one page per book
  _site/reading.epub      EPUB 3 export for publish-on-demand services
  _site/index.js          copied from static/
  _site/stats.js          copied from static/
  _site/want-to-read.js   copied from static/
  _site/style.css         copied from static/
  _site/.nojekyll         so GitHub Pages serves files verbatim

The page markup lives in templates/*.template.html. Each template is a plain
string with `{name}` placeholders filled in via str.format — no template engine
is required.
"""
import colorsys
import csv
import hashlib
import html
import io
import json
import re
import shutil
import textwrap
import urllib.parse
import uuid
import zipfile
from collections import defaultdict
from datetime import date as _date
from functools import lru_cache
from statistics import median
from pathlib import Path

import markdown
import yaml

ROOT = Path(__file__).parent
BOOKS_DIR = ROOT / "books"
WANT_TO_READ_FILE = ROOT / "want-to-read.yaml"
STATIC_DIR = ROOT / "static"
TEMPLATES_DIR = ROOT / "templates"
SITE_DIR = ROOT / "_site"


@lru_cache(maxsize=None)
def template(name):
    """Load templates/<name>, cached for the life of the build."""
    return (TEMPLATES_DIR / name).read_text(encoding="utf-8")

NORMALIZE_CDN = "https://cdn.jsdelivr.net/npm/modern-normalize@3.0.1/modern-normalize.min.css"

# Base URL for the GitHub web editor, which backs both the "Edit this page"
# link on book detail pages and the "Add a book" link on the want-to-read page.
REPO_EDIT_BASE = "https://github.com/aaronj1335/reading/edit/main/"
EDIT_URL_BASE = f"{REPO_EDIT_BASE}books/"
WANT_TO_READ_EDIT_URL = f"{REPO_EDIT_BASE}want-to-read.yaml"

# Where a queued book links out to for a summary: (label, by-ISBN, by-search).
# Both sites are reachable from what an entry already carries, so linking costs
# no extra metadata per book. Open Library leads — it is where the covers come
# from, and its ISBN route is the more dependable of the two.
SUMMARY_SITES = (
    (
        "Open Library",
        "https://openlibrary.org/isbn/{isbn}",
        "https://openlibrary.org/search?q={query}",
    ),
    (
        "Goodreads",
        "https://www.goodreads.com/book/isbn/{isbn}",
        "https://www.goodreads.com/search?q={query}",
    ),
)

FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---\n?(.*)$", re.DOTALL)

# Every book must carry exactly one of these in its tags (fiction xor
# nonfiction); load_books() enforces this at build time.
CATEGORY_TAGS = ("fiction", "nonfiction")


def book_from_meta(meta, slug, body_md=""):
    """Normalise one book's metadata into the dict the rest of the build uses.

    `meta` is the field set documented in the README — the YAML frontmatter of
    a books/*.md file, or one entry of want-to-read.yaml, which uses the same
    fields so a queued book can move into books/ unchanged.
    """

    def as_date(value):
        # PyYAML may parse a date into a date object; normalise to ISO string.
        return value.isoformat() if hasattr(value, "isoformat") else (value or "")

    def as_stars(value):
        # 1–5 Goodreads rating; 0 / blank / unparseable means "unrated".
        try:
            n = int(value)
        except (TypeError, ValueError):
            return 0
        return n if 0 <= n <= 5 else 0

    title = str(meta.get("title", "")).strip()
    finished = as_date(meta.get("finished"))
    started = as_date(meta.get("started"))
    # Real cover art: an explicit `cover:` URL wins; otherwise derive one from
    # `isbn:` via Open Library's by-ISBN cover endpoint. `default=false` makes it
    # 404 (rather than serve a blank placeholder) when no cover exists, so the
    # client can fall back to the generated SVG cover.
    isbn = re.sub(r"[^0-9Xx]", "", str(meta.get("isbn", "")))
    cover = str(meta.get("cover", "")).strip()
    if not cover and isbn:
        cover = f"https://covers.openlibrary.org/b/isbn/{isbn}-L.jpg?default=false"
    try:
        pages = int(meta.get("pages") or 0) or None
    except (TypeError, ValueError):
        pages = None

    tags = [str(t).strip() for t in (meta.get("tags") or [])]

    return {
        "slug": slug,
        "title": title,
        "isbn": isbn,
        "author": str(meta.get("author", "")).strip(),
        "finished": finished,
        "started": started,
        "cover": cover,
        "stars": as_stars(meta.get("stars")),
        # sort key: finished if present, else started (the requested fallback)
        "sort_date": finished or started,
        # Derived from tags; kept as its own field for stats/CSV/EPUB output.
        "category": next((t for t in tags if t in CATEGORY_TAGS), ""),
        "tags": tags,
        "pages": pages,
        "body_html": markdown.markdown(body_md) if body_md else "",
    }


def parse_book(path):
    """Parse a book Markdown file into a dict; body rendered to HTML."""
    text = path.read_text(encoding="utf-8")
    m = FRONTMATTER_RE.match(text)
    if not m:
        raise ValueError(f"{path.name}: missing YAML frontmatter")
    return book_from_meta(yaml.safe_load(m.group(1)) or {}, path.stem, m.group(2).strip())


def slugify(title):
    """Slug for a title, matching the books/<slug>.md filename convention."""
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")


def validate_books(books, describe, require_category=True):
    """Fail the build unless every book's tags are well-formed.

    Rules: no duplicate tags, and at most one of CATEGORY_TAGS (fiction xor
    nonfiction) — exactly one when `require_category`. `describe(book)` names
    a book's source in error messages. All offenders are reported in one pass
    so a bulk edit can be fixed in one round trip.
    """
    errors = []
    for b in books:
        cats = [t for t in b["tags"] if t in CATEGORY_TAGS]
        if len(cats) > 1 or (require_category and not cats):
            errors.append(
                f"{describe(b)}: tags must include "
                f"{'exactly' if require_category else 'at most'} one of "
                f"{' / '.join(CATEGORY_TAGS)}, found {cats or 'none'}"
            )
        dupes = sorted({t for t in b["tags"] if b["tags"].count(t) > 1})
        if dupes:
            errors.append(f"{describe(b)}: duplicate tags: {', '.join(dupes)}")
    if errors:
        raise SystemExit("Book validation failed:\n  " + "\n  ".join(errors))


def load_books():
    books = [parse_book(p) for p in sorted(BOOKS_DIR.glob("*.md"))]
    validate_books(books, lambda b: f"books/{b['slug']}.md")
    # Default order: most recent first by sort_date (finished, else started).
    books.sort(key=lambda b: b["sort_date"], reverse=True)
    return books


def load_want_to_read():
    """Parse want-to-read.yaml into the same book dicts load_books() returns.

    The file is a YAML list whose entries use the field set of book
    frontmatter, so an entry can be lifted into books/<slug>.md once the book
    is started. In practice a queued book carries no finished/started/stars —
    those are what it picks up on the way to books/ — and `notes:` plays the
    part the Markdown body plays in a book file. Entries keep their file order
    (newest first by convention).
    """
    if not WANT_TO_READ_FILE.exists():
        return []

    entries = yaml.safe_load(WANT_TO_READ_FILE.read_text(encoding="utf-8")) or []
    if not isinstance(entries, list):
        raise ValueError(f"{WANT_TO_READ_FILE.name}: expected a list of books")

    books = []
    for entry in entries:
        if not isinstance(entry, dict):
            # Most likely a bare `- Some Title` line rather than a mapping.
            raise ValueError(
                f"{WANT_TO_READ_FILE.name}: expected `- title: ...` entries, got {entry!r}"
            )
        title = str(entry.get("title", "")).strip()
        if not title:
            raise ValueError(f"{WANT_TO_READ_FILE.name}: an entry is missing `title`")
        books.append(book_from_meta(entry, slugify(title), str(entry.get("notes") or "")))
    # A queued book needn't be categorised yet, but whatever tags it has must
    # already pass the books/ rules so it can be lifted there unchanged.
    validate_books(
        books,
        lambda b: f"{WANT_TO_READ_FILE.name}: {b['title']!r}",
        require_category=False,
    )
    return books


def e(s):
    return html.escape(s, quote=True)


# Files copied verbatim from static/ into _site/.
STATIC_ASSETS = ("index.js", "stats.js", "want-to-read.js", "style.css")


@lru_cache(maxsize=None)
def asset_version(name):
    """Short content hash of a static asset, appended to its URL so a deploy
    that changes it can't be paired with a stale cached copy (e.g. new HTML and
    JS with yesterday's style.css)."""
    return hashlib.sha256((STATIC_DIR / name).read_bytes()).hexdigest()[:10]


_ASSET_REF_RE = re.compile(
    r'((?:src|href)="(?:\.\./)*)(' + "|".join(map(re.escape, STATIC_ASSETS)) + r')"'
)


def page(title, head_extra, body, depth):
    """Wrap body in the shared HTML shell. `depth` = path depth below site root."""
    prefix = "../" * depth
    html_out = template("page.template.html").format(
        title=e(title),
        normalize_cdn=NORMALIZE_CDN,
        prefix=prefix,
        head_extra=head_extra,
        body=body,
    )
    return _ASSET_REF_RE.sub(
        lambda m: f'{m.group(1)}{m.group(2)}?v={asset_version(m.group(2))}"', html_out
    )


def title_html(title):
    """Render a title, splitting an `Everything: after a colon` subtitle onto its
    own line. Everything before the first colon is the main title; everything
    after it becomes a `.subtitle` span (smaller, italic, not bold). Titles with
    no colon — or an empty subtitle — render unchanged."""
    main, sep, subtitle = title.partition(":")
    subtitle = subtitle.strip()
    if not sep or not subtitle:
        return e(title)
    return f'{e(main.strip())}<span class="subtitle">{e(subtitle)}</span>'


def summary_links(book):
    """(label, url) pairs for reading about a book elsewhere.

    Each link is derived from the entry itself: an ISBN resolves straight to
    the book's page, and without one (or when a site has no record of that
    ISBN) a title-and-author search lands on it in one more tap. Either way
    there is nothing extra to record per book.
    """
    query = urllib.parse.quote_plus(f"{book['title']} {book['author']}".strip())
    return [
        (
            label,
            isbn_url.format(isbn=book["isbn"]) if book["isbn"]
            else search_url.format(query=query),
        )
        for label, isbn_url, search_url in SUMMARY_SITES
    ]


def cover_attrs(book, prefix=""):
    """`src` plus an onerror fallback for a book's cover <img>.

    A real cover (from `cover:` or an ISBN lookup) may 404, so anything but the
    generated SVG gets an onerror that swaps in covers/<slug>.svg.
    """
    fallback = f"{prefix}covers/{e(book['slug'])}.svg"
    if not book["cover"]:
        return fallback, ""
    return e(book["cover"]), f" onerror=\"this.onerror=null;this.src='{fallback}'\""


def stars_display(n):
    """Render a 1–5 rating as filled/empty stars; empty string when unrated."""
    return "★" * n + "☆" * (5 - n) if n else ""


# Sort choices for the controls bar, as (value, label); the first is the
# default. The want-to-read queue has no dates or ratings, so it gets its own
# set — file order stands in for "recently added".
INDEX_SORTS = (
    ("finished", "Recently finished"),
    ("started", "Recently started"),
    ("title", "Title"),
    ("author", "Author"),
    ("stars", "Rating"),
)
WANT_TO_READ_SORTS = (
    ("added", "Recently added"),
    ("title", "Title"),
    ("author", "Author"),
    ("shortest", "Shortest first"),
    ("longest", "Longest first"),
)


def render_controls(books, sorts, search_placeholder):
    """The search / tag / sort bar shared by the index and the want-to-read
    page. Tag checkboxes are the distinct tags across `books`: category tags
    first, the rest alphabetical."""
    all_tags = {t for b in books for t in b["tags"]}
    tags = [t for t in CATEGORY_TAGS if t in all_tags]
    tags += sorted(all_tags.difference(CATEGORY_TAGS))
    tag_checkboxes = "".join(
        f'<label class="multiselect-option">'
        f'<input type="checkbox" value="{e(t)}"> {e(t)}</label>'
        for t in tags
    )
    sort_options = "".join(
        f'<option value="{e(value)}">{e(label)}</option>' for value, label in sorts
    )
    return template("controls.template.html").format(
        tag_checkboxes=tag_checkboxes,
        sort_options=sort_options,
        search_placeholder=e(search_placeholder),
    )


def is_currently_reading(book):
    """A book in progress: started, but with no finished date and no rating.

    Books set aside unfinished still carry a rating, which is what tells them
    apart from the ones actually on the nightstand.
    """
    return bool(book["started"]) and not book["finished"] and not book["stars"]


def format_date(iso):
    """`2026-09-01` → `Sep 1, 2026`; anything unparseable passes through."""
    try:
        d = _date.fromisoformat(iso)
    except ValueError:
        return iso
    return f"{d:%b} {d.day}, {d.year}"


def render_currently_reading(books):
    """The "Currently reading" strip above the index's search bar; empty when
    nothing is in progress."""
    reading = sorted(
        (b for b in books if is_currently_reading(b)),
        key=lambda b: b["started"],
        reverse=True,
    )
    if not reading:
        return ""
    cards = []
    for book in reading:
        cover_src, onerror = cover_attrs(book)
        badge = (
            f'<span class="badge badge-{e(book["category"])}">{e(book["category"])}</span>'
            if book["category"] else ""
        )
        cards.append(
            f'<li class="card">'
            f'<a class="card-link" href="books/{e(book["slug"])}.html">'
            f'<img class="card-cover" src="{cover_src}"{onerror} alt="" '
            f'width="300" height="450" loading="lazy">'
            f'<span class="card-text">'
            f'<span class="card-title">{title_html(book["title"])}</span>'
            f'<span class="card-author">{e(book["author"])}</span>'
            f'<span class="card-meta">{badge}'
            f'<span class="card-date">Started {e(format_date(book["started"]))}</span>'
            f"</span></span></a></li>"
        )
    return (
        '<section class="currently-reading" aria-labelledby="currently-reading-heading">'
        '<h2 class="section-heading" id="currently-reading-heading">Currently reading</h2>'
        f'<ul class="book-list">{"".join(cards)}</ul>'
        "</section>"
    )


def render_index(books):
    fields = ("slug", "title", "author", "finished", "started", "sort_date",
              "tags", "stars", "cover")
    data = json.dumps([{k: b[k] for k in fields} for b in books], ensure_ascii=False)
    controls = render_controls(books, INDEX_SORTS, "Search title, author, tag…")
    body = template("index.template.html").format(
        currently_reading=render_currently_reading(books), controls=controls, data=data
    )
    return page("Reading", "", body, depth=0)


def pages_by_year(book):
    """Spread a finished book's pages across the days it was being read.

    Returns {year: pages}. Each day from `started` through `finished`
    (inclusive) gets an equal share, so a book read over the turn of a year
    counts toward both — rather than landing all at once in the year it was
    finished. Without a usable start date, everything goes to the finished
    year.
    """
    if not book["pages"] or not book["finished"]:
        return {}
    end = _date.fromisoformat(book["finished"])
    try:
        start = _date.fromisoformat(book["started"])
    except ValueError:
        start = end
    if start > end:
        start = end
    total_days = (end - start).days + 1
    shares = {}
    for year in range(start.year, end.year + 1):
        first = max(start, _date(year, 1, 1))
        last = min(end, _date(year, 12, 31))
        shares[year] = book["pages"] * ((last - first).days + 1) / total_days
    return shares


def render_stats(books):
    finished = [b for b in books if b["finished"]]

    by_year = defaultdict(list)
    for b in finished:
        year = int(b["finished"][:4])
        by_year[year].append(b)

    # Pages read per year, averaged over each book's reading days — see
    # pages_by_year(). A long read can put pages in years where nothing was
    # finished.
    pages_read = defaultdict(float)
    for b in finished:
        for yr, pages in pages_by_year(b).items():
            pages_read[yr] += pages

    years = sorted(by_year.keys())

    # Chart spans every year in the range, filling gaps with zero counts so the
    # line dips to the axis for years with no finished books.
    chart_start = min([*years, *pages_read]) if years else 0
    chart_years = range(chart_start, years[-1] + 1) if years else []
    by_year_data = [
        {
            "year": yr,
            "count": len(by_year[yr]),
            "pages": round(pages_read[yr]),
            "fiction": sum(1 for b in by_year[yr] if b["category"] == "fiction"),
            "nonfiction": sum(1 for b in by_year[yr] if b["category"] == "nonfiction"),
        }
        for yr in chart_years
    ]

    book_fields = ("slug", "title", "author", "finished", "stars", "category", "tags", "cover", "pages")
    books_by_year = {
        str(yr): [
            {k: b[k] for k in book_fields}
            for b in sorted(by_year[yr], key=lambda b: b["finished"], reverse=True)
        ]
        for yr in years
    }

    fiction_count = sum(1 for b in books if b["category"] == "fiction")
    nonfiction_count = sum(1 for b in books if b["category"] == "nonfiction")

    pages_total = sum(b["pages"] for b in books if b["pages"])
    pages_fiction = sum(b["pages"] for b in books if b["pages"] and b["category"] == "fiction")
    pages_nonfiction = sum(b["pages"] for b in books if b["pages"] and b["category"] == "nonfiction")

    # Median books finished per year, considering only years with at least one
    # finished book (years with zero reads are not tracked in `years`).
    per_year_counts = sorted(len(by_year[yr]) for yr in years)
    median_per_year = round(median(per_year_counts), 1) if per_year_counts else 0
    default_year = str(years[-1]) if years else ""

    # Rating distribution: how many books carry each 1–5 star rating
    # (unrated books, stars == 0, are excluded).
    by_rating = {n: sum(1 for b in books if b["stars"] == n) for n in range(1, 6)}

    stats_data = {
        "total": len(books),
        "finished": len(finished),
        "median_per_year": median_per_year,
        "by_year": by_year_data,
        "by_category": {"fiction": fiction_count, "nonfiction": nonfiction_count},
        "by_rating": by_rating,
        "pages": {"total": pages_total, "fiction": pages_fiction, "nonfiction": pages_nonfiction},
        "books_by_year": books_by_year,
    }
    data = json.dumps(stats_data, ensure_ascii=False)

    year_options = "".join(
        f'<option value="{yr}"{" selected" if str(yr) == default_year else ""}>{yr}</option>'
        for yr in reversed(years)
    )
    year_range = f"{years[0]}–{years[-1]}" if len(years) > 1 else (str(years[0]) if years else "")

    # Show a Books/Pages metric toggle on the year chart only when at least one
    # finished book carries a page count (otherwise "Pages" would be all zero).
    has_year_pages = any(d["pages"] for d in by_year_data)
    year_chart_toggle = (
        template("year-chart-toggle.template.html") if has_year_pages else ""
    )

    body = template("stats.template.html").format(
        year_range=e(year_range),
        finished_count=len(finished),
        total_count=len(books),
        years_count=len(years),
        median_per_year=median_per_year,
        year_chart_toggle=year_chart_toggle,
        default_year=e(default_year),
        year_options=year_options,
        data=data,
    )

    return page("Reading Stats", "", body, depth=0)


def render_want_to_read(books):
    """Render the standalone "want to read" queue page.

    Cards are server-rendered, so the page reads fine without JavaScript. Each
    card carries data-* attributes that want-to-read.js searches, filters and
    sorts on, giving the queue the same controls as the index. Cards match the
    index's, minus the parts a book only has once it has been read. Where an
    index card links to the book's own page, a queued one carries links out to
    a summary of it — see summary_links().
    """
    cards = []
    for order, book in enumerate(books):
        cover_src, onerror = cover_attrs(book)
        meta_parts = []
        if book["category"]:
            meta_parts.append(
                f'<span class="badge badge-{e(book["category"])}">'
                f'{e(book["category"])}</span>'
            )
        meta_parts += [
            f'<span class="tag">{e(t)}</span>' for t in book["tags"] if t != book["category"]
        ]
        if book["pages"]:
            meta_parts.append(f'<span class="card-pages">{book["pages"]} pages</span>')
        meta_html = (
            f'<span class="card-meta">{"".join(meta_parts)}</span>' if meta_parts else ""
        )
        links_html = "".join(
            f'<a class="want-link" href="{e(url)}" target="_blank" rel="noopener">'
            f"{e(label)}&nbsp;↗</a>"
            for label, url in summary_links(book)
        )
        author_html = (
            f'<span class="card-author">{e(book["author"])}</span>' if book["author"] else ""
        )
        notes_html = (
            f'<div class="want-note">{book["body_html"]}</div>' if book["body_html"] else ""
        )
        # Search covers what the index's does (title, author, tags) plus the
        # entry's notes, which is often where "who recommended this" lives.
        notes_text = html.unescape(re.sub(r"<[^>]+>", " ", book["body_html"]))
        search_text = " ".join(
            [book["title"], book["author"], *book["tags"], notes_text]
        ).lower()
        data_attrs = (
            f' data-order="{order}"'
            f' data-title="{e(book["title"])}"'
            f' data-author="{e(book["author"])}"'
            f' data-tags="{e(json.dumps(book["tags"], ensure_ascii=False))}"'
            f' data-pages="{book["pages"] or ""}"'
            f' data-search="{e(" ".join(search_text.split()))}"'
        )
        cards.append(
            f'<li class="card want-card"{data_attrs}>'
            f'<img class="card-cover" src="{cover_src}"{onerror} alt="" '
            f'width="300" height="450" loading="lazy">'
            f'<div class="card-text">'
            f'<span class="card-title">{title_html(book["title"])}</span>'
            f'{author_html}{meta_html}{notes_html}'
            f'<span class="want-links">{links_html}</span>'
            f"</div></li>"
        )

    empty_html = "" if books else '<p class="empty">Nothing on the list yet.</p>'
    count_text = f"{len(books)} book{'' if len(books) == 1 else 's'} queued up"

    controls = (
        render_controls(books, WANT_TO_READ_SORTS, "Search title, author, tag, notes…")
        if books else ""
    )

    body = template("want-to-read.template.html").format(
        controls=controls,
        count_text=e(count_text),
        add_url=e(WANT_TO_READ_EDIT_URL),
        items_html="".join(cards),
        empty_html=empty_html,
    )
    return page("Want to Read", "", body, depth=0)


def render_book(book):
    meta_rows = []
    if book["stars"]:
        meta_rows.append(("Rating", stars_display(book["stars"])))
    if book["finished"]:
        meta_rows.append(("Finished", book["finished"]))
    if book["started"]:
        meta_rows.append(("Started", book["started"]))
    if book["pages"]:
        meta_rows.append(("Pages", str(book["pages"])))
    if book["tags"]:
        meta_rows.append(("Tags", ", ".join(book["tags"])))
    meta_html = "".join(
        f'<div class="meta-row"><span class="meta-label">{e(k)}</span>'
        f'<span class="meta-value">{e(v)}</span></div>'
        for k, v in meta_rows
    )
    body_html = f'<div class="book-body">{book["body_html"]}</div>' if book["body_html"] else ""
    cover_src, onerror = cover_attrs(book, prefix="../")
    body = template("book.template.html").format(
        cover_src=cover_src,
        onerror=onerror,
        title_html=title_html(book["title"]),
        author=e(book["author"]),
        meta_html=meta_html,
        body_html=body_html,
        edit_url=e(f"{EDIT_URL_BASE}{book['slug']}.md"),
    )
    return page(book["title"], "", body, depth=1)


def cover_svg(book):
    """Generate a self-contained SVG cover for a book.

    No real cover art is fetched (the build stays offline and dependency-free);
    instead each book gets a deterministic, readable cover whose colours are
    derived from a hash of its title so the same book always looks the same.
    """
    W, H = 300, 450
    seed = int(hashlib.sha1(book["slug"].encode("utf-8")).hexdigest(), 16)
    hue = (seed % 360) / 360.0
    # Two tones of the same hue for a subtle vertical gradient.
    top = colorsys.hls_to_rgb(hue, 0.34, 0.45)
    bottom = colorsys.hls_to_rgb(hue, 0.22, 0.50)

    def hex_color(rgb):
        return "#" + "".join(f"{int(c * 255):02x}" for c in rgb)

    # Wrap the title to fit the cover width (rough char budget per line).
    title_lines = textwrap.wrap(book["title"], width=16) or [""]
    title_lines = title_lines[:5]
    line_h = 30
    start_y = H / 2 - (len(title_lines) - 1) * line_h / 2 - 20
    title_tspans = "".join(
        f'<tspan x="{W / 2}" y="{start_y + i * line_h:.0f}">{e(line)}</tspan>'
        for i, line in enumerate(title_lines)
    )

    author_lines = textwrap.wrap(book["author"], width=22)[:2]
    author_tspans = "".join(
        f'<tspan x="{W / 2}" y="{H - 46 + i * 20:.0f}">{e(line)}</tspan>'
        for i, line in enumerate(author_lines)
    )

    grad_id = f"g{seed % 100000}"
    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" \
role="img" aria-label="{e(book['title'])} by {e(book['author'])}">
  <defs>
    <linearGradient id="{grad_id}" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="{hex_color(top)}"/>
      <stop offset="1" stop-color="{hex_color(bottom)}"/>
    </linearGradient>
  </defs>
  <rect width="{W}" height="{H}" fill="url(#{grad_id})"/>
  <rect x="14" y="14" width="{W - 28}" height="{H - 28}" fill="none" \
stroke="rgba(255,255,255,0.35)" stroke-width="1.5"/>
  <rect x="0" y="0" width="10" height="{H}" fill="rgba(0,0,0,0.18)"/>
  <text text-anchor="middle" fill="#fff" font-family="Georgia, 'Times New Roman', serif" \
font-size="24" font-weight="600">{title_tspans}</text>
  <text text-anchor="middle" fill="rgba(255,255,255,0.85)" \
font-family="Georgia, 'Times New Roman', serif" font-size="14" \
font-style="italic">{author_tspans}</text>
</svg>
"""


def render_csv(books):
    """Generate a CSV export of all books."""
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["title", "author", "finished", "started", "category", "tags", "stars", "pages"])
    for book in books:
        writer.writerow([
            book["title"],
            book["author"],
            book["finished"],
            book["started"],
            book["category"],
            ", ".join(book["tags"]),
            book["stars"] or "",
            book["pages"] or "",
        ])
    return out.getvalue()


def render_rss(books):
    """Generate an RSS 2.0 feed of finished books, most recent first."""
    items = []
    for book in books:
        if not book["finished"]:
            continue
        try:
            d = _date.fromisoformat(book["finished"])
            pub_date = d.strftime("%a, %d %b %Y 00:00:00 +0000")
        except ValueError:
            pub_date = ""
        stars_text = f" {stars_display(book['stars'])}" if book["stars"] else ""
        desc = e(f'{book["author"]}{stars_text}')
        items.append(
            f"    <item>\n"
            f"      <title>{e(book['title'])}</title>\n"
            f"      <link>books/{e(book['slug'])}.html</link>\n"
            f"      <description>{desc}</description>\n"
            f"      <pubDate>{pub_date}</pubDate>\n"
            f"      <guid isPermaLink=\"false\">{e(book['slug'])}</guid>\n"
            f"    </item>"
        )
    items_str = "\n".join(items)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0">\n'
        "  <channel>\n"
        "    <title>Reading</title>\n"
        "    <link>index.html</link>\n"
        "    <description>Books I&#39;ve read</description>\n"
        f"{items_str}\n"
        "  </channel>\n"
        "</rss>\n"
    )


POEM_MARKER = "<br"  # Markdown hard line breaks render as <br />; only verse has them.


def poemify(body_html):
    """Mark up poems in a book body for the EPUB stylesheet to center.

    A poem is any verse block — a blockquote or paragraph whose Markdown
    source uses hard line breaks (trailing double spaces), which the Markdown
    renderer turns into <br />. Prose never produces those, so their presence
    identifies verse. Each poem's content is wrapped in a .poem-inner element
    so CSS can center the block on its longest line while keeping the lines
    themselves left-aligned relative to each other.
    """

    def quote_repl(m):
        inner = m.group(1)
        if POEM_MARKER not in inner:
            return m.group(0)
        return f'<blockquote class="poem"><div class="poem-inner">{inner}</div></blockquote>'

    def para_repl(m):
        if POEM_MARKER not in m.group(1):
            return m.group(0)
        return f'<div class="poem"><p class="poem-inner">{m.group(1)}</p></div>'

    out = re.sub(r"<blockquote>(.*?)</blockquote>", quote_repl, body_html, flags=re.DOTALL)
    # Bare verse paragraphs (outside any blockquote) get the same treatment.
    # Splitting keeps the paragraph pass away from blockquote contents.
    parts = re.split(r"(<blockquote.*?</blockquote>)", out, flags=re.DOTALL)
    return "".join(
        part if part.startswith("<blockquote")
        else re.sub(r"<p>(.*?)</p>", para_repl, part, flags=re.DOTALL)
        for part in parts
    )


def write_epub(books, path):
    """Package every book into a single EPUB 3 file at `path`.

    EPUB is the upload format publish-on-demand services (Lulu, KDP, Blurb, …)
    accept, so `_site/reading.epub` can be sent to one as-is. Built with only
    the standard library: an EPUB is a zip whose first entry is an uncompressed
    `mimetype` file, plus a container pointer, an OPF manifest/spine, a nav
    document, and one XHTML chapter per book. Identifier and modified date are
    derived from the content so identical inputs build identical books.
    """
    creator = "Aaron Stacy"
    pub_uuid = uuid.uuid5(uuid.NAMESPACE_URL, "https://aaronstacy.com/reading")
    dates = sorted(b["sort_date"] for b in books if b["sort_date"])
    modified = f"{dates[-1] if dates else '2000-01-01'}T00:00:00Z"
    year_range = f"{dates[0][:4]}–{dates[-1][:4]}" if dates else ""

    chapters = []  # (id, filename, title, xhtml)
    for i, book in enumerate(books):
        meta_parts = []
        if book["stars"]:
            meta_parts.append(stars_display(book["stars"]))
        if book["finished"]:
            meta_parts.append(f"Finished {book['finished']}")
        if book["started"]:
            meta_parts.append(f"Started {book['started']}")
        if book["category"]:
            meta_parts.append(book["category"])
        if book["pages"]:
            meta_parts.append(f"{book['pages']} pages")
        meta_html = (
            f'<p class="meta">{e(" · ".join(meta_parts))}</p>' if meta_parts else ""
        )
        xhtml = template("epub-chapter.template.xhtml").format(
            title=e(book["title"]),
            author=e(book["author"]),
            meta_html=meta_html,
            body_html=poemify(book["body_html"]),
        )
        chapters.append((f"b{i:03d}", f"{book['slug']}.xhtml", book["title"], xhtml))

    manifest_items = "\n".join(
        f'    <item id="{cid}" href="{e(fname)}" media-type="application/xhtml+xml"/>'
        for cid, fname, _, _ in chapters
    )
    spine_items = "\n".join(
        f'    <itemref idref="{cid}"/>' for cid, _, _, _ in chapters
    )
    toc_items = "\n".join(
        f'      <li><a href="{e(fname)}">{e(title)}</a></li>'
        for _, fname, title, _ in chapters
    )

    opf = template("epub-content.template.opf").format(
        uuid=pub_uuid,
        creator=e(creator),
        modified=modified,
        manifest_items=manifest_items,
        spine_items=spine_items,
    )
    nav = template("epub-nav.template.xhtml").format(toc_items=toc_items)
    title_page = template("epub-title.template.xhtml").format(
        book_count=len(books), year_range=e(year_range)
    )
    cover = cover_svg({"slug": "reading", "title": "Reading", "author": creator})

    with zipfile.ZipFile(path, "w") as zf:
        # The EPUB spec requires `mimetype` first and uncompressed.
        zf.writestr(
            zipfile.ZipInfo("mimetype"),
            "application/epub+zip",
            compress_type=zipfile.ZIP_STORED,
        )
        entries = [
            ("META-INF/container.xml", template("epub-container.template.xml")),
            ("OEBPS/content.opf", opf),
            ("OEBPS/nav.xhtml", nav),
            ("OEBPS/style.css", (STATIC_DIR / "epub.css").read_text(encoding="utf-8")),
            ("OEBPS/cover.svg", cover),
            ("OEBPS/title.xhtml", title_page),
        ]
        entries += [(f"OEBPS/{fname}", xhtml) for _, fname, _, xhtml in chapters]
        for name, content in entries:
            zf.writestr(name, content, compress_type=zipfile.ZIP_DEFLATED)


def main():
    if SITE_DIR.exists():
        shutil.rmtree(SITE_DIR)
    (SITE_DIR / "books").mkdir(parents=True)

    books = load_books()

    want_to_read = load_want_to_read()
    book_slugs = {b["slug"] for b in books}

    (SITE_DIR / "covers").mkdir()
    for book in books:
        (SITE_DIR / "covers" / f"{book['slug']}.svg").write_text(
            cover_svg(book), encoding="utf-8"
        )
    # Queued books get the same generated cover, so the want-to-read page has
    # something to show for an entry with no ISBN (or a cover that 404s).
    for book in want_to_read:
        if book["slug"] in book_slugs:
            print(f"  note: {book['title']!r} is queued but already in books/")
            continue
        (SITE_DIR / "covers" / f"{book['slug']}.svg").write_text(
            cover_svg(book), encoding="utf-8"
        )

    (SITE_DIR / "index.html").write_text(render_index(books), encoding="utf-8")
    (SITE_DIR / "stats.html").write_text(render_stats(books), encoding="utf-8")
    (SITE_DIR / "want-to-read.html").write_text(
        render_want_to_read(want_to_read), encoding="utf-8"
    )
    for book in books:
        (SITE_DIR / "books" / f"{book['slug']}.html").write_text(
            render_book(book), encoding="utf-8"
        )

    (SITE_DIR / "books.csv").write_text(render_csv(books), encoding="utf-8")
    (SITE_DIR / "feed.rss").write_text(render_rss(books), encoding="utf-8")
    write_epub(books, SITE_DIR / "reading.epub")

    for asset in STATIC_ASSETS:
        shutil.copy(STATIC_DIR / asset, SITE_DIR / asset)
    (SITE_DIR / ".nojekyll").write_text("", encoding="utf-8")

    print(
        f"Built {len(books)} books "
        f"({len(want_to_read)} on the want-to-read list) into {SITE_DIR}/"
    )


if __name__ == "__main__":
    main()
