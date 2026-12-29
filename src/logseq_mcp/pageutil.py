import re
from datetime import date

from logseq_mcp.types import PageEntity, display_name

MONTH_ABBR = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
NATURAL_JOURNAL_RE = re.compile(r"^[A-Z][a-z]{2} \d{1,2}(?:st|nd|rd|th), \d{4}$")

SYSTEM_PAGE_NAMES = frozenset({
    "agents", "card", "contents", "favorites", "file", "file-path", "links", "todos",
})


def is_system_page(name: str) -> bool:
    lower = name.lower()
    top = lower.split("/", 1)[0]
    return top in SYSTEM_PAGE_NAMES or top.startswith("hls__")


def leaf_segment(name: str) -> str:
    return name.rsplit("/", 1)[-1]


def search_rank(page: PageEntity, query_cf: str) -> tuple[int, int, int, str]:
    """Rank matches so the page the user most likely means sorts first."""
    name_cf = page.name.lower()
    leaf = leaf_segment(name_cf)
    if leaf == query_cf:
        bucket = 0
    elif query_cf in leaf:
        bucket = 1
    else:
        bucket = 2
    depth = page.name.count("/") + 1
    return (bucket, depth, len(page.name), name_cf)


def page_summary(page: PageEntity, slim: bool = False) -> dict:
    summary: dict = {
        "name": display_name(page),
        "journal": page.journal,
    }
    if not slim:
        summary["properties"] = page.properties or {}
    return summary


def parse_iso_date(value: str) -> date | None:
    if not isinstance(value, str) or not ISO_DATE_RE.match(value.strip()):
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None


def journal_day_number(value: str) -> int | None:
    parsed = parse_iso_date(value)
    if parsed is None:
        return None
    return parsed.year * 10000 + parsed.month * 100 + parsed.day


def format_journal_title(day: date) -> str:
    if 10 <= day.day % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(day.day % 10, "th")
    return f"{MONTH_ABBR[day.month - 1]} {day.day}{suffix}, {day.year}"


def journal_name_format(page: PageEntity) -> str | None:
    for candidate in (page.original_name, page.name):
        if not candidate:
            continue
        if ISO_DATE_RE.match(candidate):
            return "iso"
        if NATURAL_JOURNAL_RE.match(candidate):
            return "natural"
    return None


async def detect_journal_name_format(client) -> str | None:
    raw = await client._call("logseq.Editor.getAllPages")
    pages = raw if isinstance(raw, list) else []
    for page_raw in pages:
        if not isinstance(page_raw, dict):
            continue
        try:
            page = PageEntity.model_validate(page_raw)
        except Exception:
            continue
        if not page.journal:
            continue
        detected = journal_name_format(page)
        if detected is not None:
            return detected
    return None


async def resolve_page_name_or_journal_date(client, name: str) -> PageEntity | None:
    """Resolve a page by name; if it is an ISO date, also match journalDay.

    Logseq versions differ in journal page titles: older/file graphs use
    `yyyy-MM-dd`; newer versions render and store natural titles such as
    `Jan 28th, 2027`. Looking up the journalDay across pages handles both.
    """
    raw = await client._call("logseq.Editor.getPage", name)
    if raw is not None:
        return PageEntity.model_validate(raw)

    day_number = journal_day_number(name)
    if day_number is None:
        return None

    raw_pages = await client._call("logseq.Editor.getAllPages")
    pages = raw_pages if isinstance(raw_pages, list) else []
    for page_raw in pages:
        if not isinstance(page_raw, dict):
            continue
        try:
            page = PageEntity.model_validate(page_raw)
        except Exception:
            continue
        if page.journal and page.journal_day == day_number:
            return page
    return None
