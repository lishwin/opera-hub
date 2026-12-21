"""从新闻源的 RSS/Atom 订阅或网页抓取最新报道。"""
import calendar
import re
from datetime import datetime, timezone
from urllib.parse import urljoin

import feedparser
from bs4 import BeautifulSoup

from . import fetch, store

_GERMAN_MONTHS = {
    "januar": 1,
    "februar": 2,
    "märz": 3,
    "maerz": 3,
    "april": 4,
    "mai": 5,
    "juni": 6,
    "juli": 7,
    "august": 8,
    "september": 9,
    "oktober": 10,
    "november": 11,
    "dezember": 12,
}


def _to_iso(struct_time) -> str | None:
    if not struct_time:
        return None
    try:
        epoch = calendar.timegm(struct_time)
        return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat(timespec="seconds")
    except Exception:
        return None


def _make_item(source: dict, title: str, link: str, summary: str = "", published: str | None = None) -> dict:
    return {
        "id": f'{source["id"]}:{link}',
        "source": source["id"],
        "source_name": source.get("name", source["id"]),
        "title": " ".join(title.split()),
        "url": link,
        "summary": " ".join(summary.split())[:400],
        "published": published,
        "fetched_at": store.utc_now_iso(),
    }


def _fetch_rss(source: dict, url: str) -> list[dict]:
    text = fetch.fetch_text(url, timeout=45)
    parsed = feedparser.parse(text)
    items = []
    for entry in parsed.entries[:30]:
        link = entry.get("link") or entry.get("id") or ""
        title = (entry.get("title") or "").strip()
        if not title or not link:
            continue
        summary = entry.get("summary") or entry.get("description") or ""
        items.append(
            _make_item(
                source,
                title=title,
                link=link,
                summary=summary,
                published=_to_iso(entry.get("published_parsed") or entry.get("updated_parsed")),
            )
        )
    return items


def _parse_opernwelt_issue_date(soup: BeautifulSoup) -> str | None:
    """从 Opernwelt 当期页面标题（如 'Opernwelt Dezember 2026'）解析月份日期。"""
    for h3 in soup.find_all("h3"):
        txt = " ".join(h3.get_text(" ", strip=True).split()).lower()
        m = re.search(r"opernwelt\s+([a-zäöü]+)\s+(\d{4})", txt)
        if m:
            month = _GERMAN_MONTHS.get(m.group(1))
            if month:
                return f"{int(m.group(2)):04d}-{month:02d}-01T00:00:00+00:00"
    return None


def _fetch_opernwelt(source: dict, url: str) -> list[dict]:
    """解析 Opernwelt 当期杂志目录页（der-theaterverlag.de/opernwelt/aktuelles-heft/）。"""
    html = fetch.fetch_text(url, timeout=45)
    soup = BeautifulSoup(html, "html.parser")
    issue_date = _parse_opernwelt_issue_date(soup)
    items = []
    seen = set()
    for block in soup.select("div.summary-item"):
        a = block.find("a", href=True)
        if not a:
            continue
        href = a["href"]
        if "/artikel/" not in href:
            continue
        link = urljoin(url, href)
        if link in seen:
            continue
        seen.add(link)
        title = a.get_text(" ", strip=True)
        if not title:
            continue
        ps = [p.get_text(" ", strip=True) for p in block.find_all("p")]
        summary = next((p for p in ps if p), "")
        items.append(_make_item(source, title=title, link=link, summary=summary, published=issue_date))
        if len(items) >= 30:
            break
    return items


def _fetch_operaclick(source: dict, url: str) -> list[dict]:
    """解析 OperaClick 新闻列表页（operaclick.com/news）。"""
    html = fetch.fetch_text(url, timeout=45)
    soup = BeautifulSoup(html, "html.parser")
    items = []
    seen = set()
    for art in soup.find_all("article"):
        a = art.find("a", href=lambda x: x and re.match(r"^/(?:news|interviste)/\d{4}/\d{2}/\d{2}/", x))
        if not a:
            continue
        href = a["href"]
        link = urljoin(url, href)
        if link in seen:
            continue
        seen.add(link)
        m = re.search(r"/(news|interviste)/(\d{4})/(\d{2})/(\d{2})/", href)
        published = f"{m.group(2)}-{m.group(3)}-{m.group(4)}T00:00:00+00:00" if m else None
        headings = [h.get_text(" ", strip=True) for h in art.find_all(["h1", "h2", "h3", "h4"])]
        headings = [h for h in headings if h]
        title = " — ".join(dict.fromkeys(headings)) if headings else ""
        if not title:
            continue
        parts = []
        for s in art.stripped_strings:
            t = s.strip()
            if not t or t in headings:
                continue
            if t.lower() in ("di", "leggi tutto", "comunicato", "stampa"):
                break
            parts.append(t)
        summary = " ".join(parts)
        items.append(_make_item(source, title=title, link=link, summary=summary, published=published))
        if len(items) >= 30:
            break
    return items


def fetch_source(source: dict) -> list[dict]:
    """抓取单个新闻源，返回标准化条目列表。"""
    if not source.get("enabled", True):
        return []
    url = source.get("url", "")
    if not url:
        return []
    stype = source.get("type", "rss")
    if stype == "html_opernwelt":
        return _fetch_opernwelt(source, url)
    if stype == "html_operaclick":
        return _fetch_operaclick(source, url)
    return _fetch_rss(source, url)


def fetch_all(news_cfg: dict) -> list[dict]:
    """抓取所有启用的新闻源，单个源失败不影响整体。"""
    items = []
    for source in news_cfg.get("sources", []):
        try:
            items.extend(fetch_source(source))
        except Exception as exc:
            print(f"[warn] 新闻源抓取失败 {source.get('id')}: {exc}")
    return items


def filter_by_keywords(
    items: list[dict],
    keywords: list[str],
    skip_sources: set[str] | None = None,
) -> list[dict]:
    """只保留与歌剧、关注剧院和艺术家相关的条目，减少噪音。

    skip_sources 中的专用歌剧媒体源可跳过关键词过滤，避免漏掉多语种乐评或不含
    "opera" 字样的剧目报道。
    """
    kw = [k.lower() for k in keywords if k]
    if not kw:
        return items
    skip = skip_sources or set()
    out = []
    for item in items:
        if item.get("source") in skip:
            out.append(item)
            continue
        text = f'{item["title"]} {item.get("summary", "")}'.lower()
        if any(k in text for k in kw):
            out.append(item)
    return out
