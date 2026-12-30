#!/usr/bin/env python3
"""Build Osprey's static GitHub Pages documentation, wiki, changelog, and search index.

Pure Python standard library (zero third-party dependencies).
Compiles:
  docs/*.md      -> site/docs/*.html + site/docs/index.html
  wiki/*.md      -> site/wiki/*.html + site/wiki/index.html
  CHANGELOG.md   -> site/changelog.html
  (index)        -> site/search-index.json

Also syncs version badges/URLs inside site/index.html and site/demo.html with VERSION,
and verifies zero broken internal links across site/.
"""
from __future__ import annotations

import html
import json
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

ROOT = Path(__file__).resolve().parent.parent
SITE = ROOT / "site"
DOCS_SRC = ROOT / "docs"
WIKI_SRC = ROOT / "wiki"
CHANGELOG_SRC = ROOT / "CHANGELOG.md"
VERSION_FILE = ROOT / "VERSION"

VERSION = VERSION_FILE.read_text(encoding="utf-8").strip()

ALERT_LABELS = {
    "NOTE": ("info", "Note"),
    "TIP": ("info", "Tip"),
    "IMPORTANT": ("warn", "Important"),
    "WARNING": ("warn", "Warning"),
    "CAUTION": ("danger", "Caution"),
}

DOC_GROUPS: list[tuple[str, list[str]]] = [
    ("Set up", [
        "installation", "upgrading", "uninstall", "nixos",
        "configuration", "onboarding-runbook", "camera-models", "multi-camera",
    ]),
    ("Frigate & Protect", [
        "frigate-integration", "frigate-connection", "sentry",
        "protect-dual-adoption", "protect-guard", "mqtt", "assist", "survey",
    ]),
    ("Operate", [
        "troubleshooting", "faq", "api", "operator-ui",
        "ptz-health", "authentication", "security",
    ]),
    ("Develop", ["architecture", "development", "quality"]),
]


def slugify(text: str) -> str:
    plain = re.sub(r"`([^`]*)`", r"\1", text)
    plain = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", plain)
    plain = re.sub(r"[^a-zA-Z0-9\s-]", "", plain).strip().lower()
    return re.sub(r"[\s_-]+", "-", plain) or "section"


def rewrite_link(url: str, section: str) -> str:
    if "://" in url or url.startswith("mailto:") or url.startswith("#"):
        return url
    path_part, _, frag = url.partition("#")
    suffix = f"#{frag}" if frag else ""

    # Cross-links from wiki/*.md -> ../docs/*.md
    if section == "wiki" and path_part.startswith("../docs/"):
        target = path_part[len("../docs/"):]
        if target.endswith(".md"):
            target = target[:-3] + ".html"
        return f"../docs/{target}{suffix}"
    if section == "docs" and path_part.startswith("../"):
        # Point repo-root files (README, SECURITY, DESIGN, scripts) to GitHub blob
        rel = path_part[3:]
        return f"https://github.com/grayslawson/osprey/blob/main/{rel}{suffix}"
    if section == "docs" and path_part.rstrip("/") == "harness":
        return f"https://github.com/grayslawson/osprey/tree/main/harness{suffix}"
    if section == "docs" and path_part and not path_part.endswith(".md"):
        candidate = (DOCS_SRC / path_part)
        if not candidate.exists():
            return f"https://github.com/grayslawson/osprey/tree/main/{path_part}{suffix}"
    if path_part.endswith(".md"):
        stem = path_part[:-3]
        if section == "docs" and stem == "README":
            return f"index.html{suffix}"
        if section == "wiki" and stem == "Home":
            return f"Home.html{suffix}"
        return f"{stem}.html{suffix}"
    return url


def render_inline(text: str, section: str) -> str:
    # Extract inline code spans first so markdown syntax inside them is untouched
    codes: list[str] = []

    def _stash_code(m: re.Match[str]) -> str:
        codes.append(f"<code>{html.escape(m.group(1))}</code>")
        return f"\x00CODE{len(codes) - 1}\x00"

    text = re.sub(r"`([^`]+)`", _stash_code, text)
    text = html.escape(text, quote=False)

    # Images (keep external/relative cleanly)
    text = re.sub(
        r"!\[([^\]]*)\]\(([^)]+)\)",
        lambda m: f'<img src="{html.escape(m.group(2), quote=True)}" alt="{html.escape(m.group(1), quote=True)}">',
        text,
    )
    # Links
    text = re.sub(
        r"\[([^\]]+)\]\(([^)\s]+)\)",
        lambda m: f'<a href="{html.escape(rewrite_link(m.group(2), section), quote=True)}">{m.group(1)}</a>',
        text,
    )
    # Bold & italic
    text = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<em>\1</em>", text)
    # Strikethrough
    text = re.sub(r"~~([^~]+)~~", r"<del>\1</del>", text)

    for idx, snippet in enumerate(codes):
        text = text.replace(f"\x00CODE{idx}\x00", snippet)
    return text


def md_to_html(md: str, section: str) -> tuple[str, str, list[str], str]:
    """Convert Markdown to HTML. Returns (html_body, title, headings, plain_excerpt)."""
    lines = md.replace("\r\n", "\n").splitlines()
    out: list[str] = []
    title = ""
    headings: list[str] = []
    plain_chunks: list[str] = []
    has_mermaid = False

    i = 0
    n = len(lines)
    used_slugs: dict[str, int] = {}

    def unique_slug(raw: str) -> str:
        s = slugify(raw)
        if s in used_slugs:
            used_slugs[s] += 1
            return f"{s}-{used_slugs[s]}"
        used_slugs[s] = 0
        return s

    while i < n:
        line = lines[i]

        # Skip HTML comments
        if line.strip().startswith("<!--"):
            while i < n and "-->" not in lines[i]:
                i += 1
            i += 1
            continue

        # Blank line
        if not line.strip():
            i += 1
            continue

        # Fenced code block
        fence = re.match(r"^(\s*)(`{3,}|~{3,})(.*)$", line)
        if fence:
            marker = fence.group(2)
            lang = fence.group(3).strip().split()[0] if fence.group(3).strip() else ""
            code_lines: list[str] = []
            i += 1
            while i < n and not lines[i].lstrip().startswith(marker):
                code_lines.append(lines[i])
                i += 1
            i += 1
            code_body = "\n".join(code_lines)
            if lang.lower() == "mermaid":
                has_mermaid = True
                out.append(f'<div class="mermaid">{html.escape(code_body)}</div>')
            else:
                cls = f' class="language-{html.escape(lang, quote=True)}"' if lang else ""
                out.append(f"<pre><code{cls}>{html.escape(code_body)}</code></pre>")
            continue

        # Headings
        hm = re.match(r"^(#{1,6})\s+(.*)$", line)
        if hm:
            lvl = len(hm.group(1))
            raw_h = hm.group(2).strip()
            plain_h = re.sub(r"[`*_]", "", re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", raw_h))
            if lvl == 1 and not title:
                title = plain_h
            elif lvl in (2, 3):
                headings.append(plain_h)
            sid = unique_slug(raw_h)
            rendered = render_inline(raw_h, section)
            anchor = f'<a class="anchor-link" href="#{sid}" aria-label="Link to section">#</a>' if lvl >= 2 else ""
            out.append(f'<h{lvl} id="{sid}">{rendered}{anchor}</h{lvl}>')
            i += 1
            continue

        # Horizontal rule
        if re.match(r"^\s*([-*_])\s*\1\s*\1[\s\-*_]*$", line):
            out.append("<hr>")
            i += 1
            continue

        # Blockquote / GitHub Alert
        if line.lstrip().startswith(">"):
            bq: list[str] = []
            while i < n and lines[i].lstrip().startswith(">"):
                bq.append(re.sub(r"^\s*>\s?", "", lines[i]))
                i += 1
            first = bq[0].strip() if bq else ""
            am = re.match(r"^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*(.*)$", first)
            if am:
                kind = am.group(1)
                css_cls, label = ALERT_LABELS[kind]
                rest = [am.group(2)] if am.group(2) else []
                rest.extend(bq[1:])
                inner_html = " ".join(render_inline(x.strip(), section) for x in rest if x.strip())
                out.append(
                    f'<div class="callout {css_cls}"><strong>{label}:</strong> <span>{inner_html}</span></div>'
                )
            else:
                inner = "<br>".join(render_inline(x, section) for x in bq)
                out.append(f"<blockquote><p>{inner}</p></blockquote>")
            continue

        # Table
        if "|" in line and i + 1 < n and re.match(r"^\s*\|?[\s:\-|]+\|[\s:\-|]*$", lines[i + 1]):
            def split_row(r: str) -> list[str]:
                r = r.strip()
                if r.startswith("|"):
                    r = r[1:]
                if r.endswith("|"):
                    r = r[:-1]
                return [c.strip() for c in r.split("|")]

            headers = split_row(line)
            i += 2
            rows: list[list[str]] = []
            while i < n and lines[i].strip() and "|" in lines[i]:
                rows.append(split_row(lines[i]))
                i += 1
            thead = "".join(f"<th>{render_inline(h, section)}</th>" for h in headers)
            tbody_rows = []
            for r in rows:
                cells = "".join(f"<td>{render_inline(c, section)}</td>" for c in r)
                tbody_rows.append(f"<tr>{cells}</tr>")
            out.append(f"<table><thead><tr>{thead}</tr></thead><tbody>{''.join(tbody_rows)}</tbody></table>")
            continue

        # Unordered or ordered list
        if re.match(r"^\s*([-*+]|\d+\.)\s+", line):
            ordered = bool(re.match(r"^\s*\d+\.\s+", line))
            tag = "ol" if ordered else "ul"
            items: list[str] = []
            while i < n and lines[i].strip():
                lm = re.match(r"^\s*(?:[-*+]|\d+\.)\s+(.*)$", lines[i])
                if lm:
                    items.append(lm.group(1))
                    i += 1
                elif lines[i].startswith("  ") and items:
                    items[-1] += " " + lines[i].strip()
                    i += 1
                else:
                    break
            li_html = "".join(f"<li>{render_inline(it, section)}</li>" for it in items)
            out.append(f"<{tag}>{li_html}</{tag}>")
            continue

        # Paragraph
        para: list[str] = []
        while i < n and lines[i].strip():
            nxt = lines[i]
            if (
                nxt.startswith("#")
                or nxt.lstrip().startswith(">")
                or re.match(r"^\s*(`{3,}|~{3,})", nxt)
                or re.match(r"^\s*([-*+]|\d+\.)\s+", nxt)
                or (nxt.strip().startswith("<!--"))
            ):
                break
            para.append(nxt.strip())
            i += 1
        raw_p = " ".join(para)
        plain_p = re.sub(r"[`*_]", "", re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", raw_p))
        if plain_p:
            plain_chunks.append(plain_p)
        out.append(f"<p>{render_inline(raw_p, section)}</p>")

    body = "\n".join(out)
    if has_mermaid:
        body += (
            '\n<script type="module">'
            'import mermaid from "https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.esm.min.mjs";'
            'const theme = document.documentElement.getAttribute("data-theme") === "light" ? "default" : "dark";'
            'mermaid.initialize({ startOnLoad: true, theme });'
            "</script>"
        )
    excerpt = " ".join(plain_chunks)[:220].strip()
    if len(" ".join(plain_chunks)) > 220:
        excerpt += "…"
    return body, title or "Untitled", headings, excerpt


def page_shell(
    *,
    title: str,
    base: str,
    active_nav: str,
    content_html: str,
    description: str = "",
) -> str:
    desc = html.escape(description or f"{title} — Osprey documentation", quote=True)
    def nav_cls(key: str) -> str:
        return ' class="active"' if key == active_nav else ""

    return f"""<!doctype html>
<html lang="en" data-base="{base}">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{html.escape(title)} · Osprey</title>
  <link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='8' fill='%23090d16'/%3E%3Ccircle cx='16' cy='16' r='10' fill='none' stroke='%2338bdf8' stroke-width='2'/%3E%3Ccircle cx='16' cy='16' r='4' fill='%2334d399'/%3E%3C/svg%3E">
  <meta name="description" content="{desc}">
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;500;600&family=Plus+Jakarta+Sans:wght@400;500;600;700&family=Space+Grotesk:wght@500;600;700&display=swap" rel="stylesheet">
  <link rel="stylesheet" href="{base}styles.css">
</head>
<body>
  <header class="nav-wrap">
    <nav class="nav-pill" aria-label="Primary">
      <a class="brand" href="{base}index.html">
        <span class="brand-mark" aria-hidden="true"></span>
        <span>Osprey</span>
        <span class="version-chip" data-osprey-version>v{VERSION}</span>
      </a>
      <div class="nav-links">
        <a href="{base}index.html#demos">Demos</a>
        <a href="{base}index.html#architecture">Architecture</a>
        <a href="{base}index.html#install">Install</a>
        <a href="{base}demo.html">Sandbox</a>
        <a href="{base}docs/index.html"{nav_cls("docs")}>Docs</a>
        <a href="{base}wiki/index.html"{nav_cls("wiki")}>Wiki</a>
        <a href="{base}changelog.html"{nav_cls("changelog")}>Changelog</a>
      </div>
      <div class="nav-actions">
        <button class="icon-btn search-btn" type="button" data-open-search aria-label="Search docs and wiki">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>
          <span class="search-label">Search</span>
          <span class="kbd">Ctrl+K</span>
        </button>
        <button class="icon-btn" type="button" data-theme-toggle aria-label="Switch theme"></button>
        <button class="menu-btn" type="button" aria-label="Open menu" aria-expanded="false" aria-controls="mobileDrawer">
          <span></span><span></span>
        </button>
      </div>
    </nav>
  </header>

  <div class="mobile-drawer" id="mobileDrawer" aria-label="Mobile navigation">
    <a href="{base}index.html">Home</a>
    <a href="{base}demo.html">Interactive Sandbox</a>
    <a href="{base}docs/index.html">Documentation</a>
    <a href="{base}wiki/index.html">Wiki</a>
    <a href="{base}changelog.html">Changelog</a>
  </div>

  <main class="container">
    {content_html}
  </main>

  <footer class="footer">
    <div class="container footer-bottom" style="margin-top:0;border-top:0;">
      <span>Osprey v{VERSION} · MIT License · Not affiliated with Ubiquiti Inc.</span>
      <span><a href="https://github.com/grayslawson/osprey">GitHub</a> · <a href="{base}docs/index.html">Docs</a> · <a href="{base}wiki/index.html">Wiki</a></span>
    </div>
  </footer>

  <script src="{base}site.js"></script>
</body>
</html>
"""


def build_sidebar(items: list[dict[str, str]], current_file: str, section: str) -> str:
    parts: list[str] = []
    if section == "docs":
        by_stem = {it["stem"]: it for it in items}
        parts.append('<h4>Documentation</h4>')
        cls = ' class="active"' if current_file == "index.html" else ""
        parts.append(f'<a href="index.html"{cls}>Overview</a>')
        placed: set[str] = set()
        for group_name, stems in DOC_GROUPS:
            links = []
            for st in stems:
                it = by_stem.get(st)
                if not it:
                    continue
                placed.add(st)
                c = ' class="active"' if current_file == it["file"] else ""
                links.append(f'<a href="{it["file"]}"{c}>{html.escape(it["title"])}</a>')
            if links:
                parts.append(f"<h4>{html.escape(group_name)}</h4>")
                parts.extend(links)
        extras = [it for it in items if it["stem"] not in placed]
        if extras:
            parts.append("<h4>More</h4>")
            for it in extras:
                c = ' class="active"' if current_file == it["file"] else ""
                parts.append(f'<a href="{it["file"]}"{c}>{html.escape(it["title"])}</a>')
    else:
        parts.append("<h4>Wiki Pages</h4>")
        cls = ' class="active"' if current_file == "index.html" else ""
        parts.append(f'<a href="index.html"{cls}>All Wiki Pages</a>')
        for it in items:
            c = ' class="active"' if current_file == it["file"] else ""
            parts.append(f'<a href="{it["file"]}"{c}>{html.escape(it["title"])}</a>')
    return f'<aside class="docs-sidebar" aria-label="{section} navigation">{"".join(parts)}</aside>'


def sync_static_versions() -> None:
    """Keep version chips and release download/flake URLs in static HTML aligned with VERSION."""
    for name in ("index.html", "demo.html"):
        path = SITE / name
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        updated = re.sub(
            r'(<span class="version-chip" data-osprey-version>)v[^<]+(</span>)',
            rf"\1v{VERSION}\2",
            text,
        )
        updated = re.sub(
            r"(releases/download/v)\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?",
            rf"\g<1>{VERSION}",
            updated,
        )
        updated = re.sub(
            r"(github:grayslawson/osprey/v)\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?",
            rf"\g<1>{VERSION}",
            updated,
        )
        updated = re.sub(
            r"(osprey_ptz-)\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?",
            rf"\g<1>{VERSION}",
            updated,
        )
        if updated != text:
            path.write_text(updated, encoding="utf-8")


def build_collection(
    src_dir: Path,
    out_dir: Path,
    section: str,
    label: str,
    index_stem: str,
) -> list[dict[str, Any]]:
    out_dir.mkdir(parents=True, exist_ok=True)
    # Remove stale compiled html files
    for old in out_dir.glob("*.html"):
        old.unlink()

    md_files = sorted(src_dir.glob("*.md"), key=lambda p: (p.stem != index_stem, p.stem.lower()))
    records: list[dict[str, Any]] = []
    sidebar_items: list[dict[str, str]] = []

    rendered_pages: list[tuple[Path, str, str, str, list[str], str]] = []
    for p in md_files:
        raw = p.read_text(encoding="utf-8")
        body_html, title, headings, excerpt = md_to_html(raw, section)
        out_name = f"{p.stem}.html"
        rendered_pages.append((p, out_name, body_html, title, headings, excerpt))
        sidebar_items.append({"stem": p.stem, "file": out_name, "title": title})

    # Write individual pages
    for p, out_name, body_html, title, headings, excerpt in rendered_pages:
        sidebar = build_sidebar(sidebar_items, out_name, section)
        gh_path = f"{section}/{p.name}"
        article = (
            f'<div class="docs-shell">'
            f"{sidebar}"
            f'<article class="doc-article">'
            f'<div class="doc-meta">'
            f'<span class="badge badge-info">{html.escape(label)}</span>'
            f'<span>Source: <code>{html.escape(gh_path)}</code></span>'
            f'<a href="https://github.com/grayslawson/osprey/blob/main/{gh_path}">Edit on GitHub</a>'
            f"</div>"
            f"{body_html}"
            f"</article></div>"
        )
        page_html = page_shell(
            title=title,
            base="../",
            active_nav=section,
            content_html=article,
            description=excerpt,
        )
        (out_dir / out_name).write_text(page_html, encoding="utf-8")

        records.append({
            "title": title,
            "section": label,
            "url": f"{section}/{out_name}",
            "headings": " · ".join(headings[:10]),
            "excerpt": excerpt,
        })

    # Write hub index.html
    cards = "".join(
        f'<a class="doc-card-link" href="{it["file"]}">'
        f'<strong>{html.escape(it["title"])}</strong>'
        f'<span>{html.escape(rec["excerpt"][:120])}</span>'
        f"</a>"
        for it, rec in zip(sidebar_items, records, strict=True)
    )
    sidebar = build_sidebar(sidebar_items, "index.html", section)
    hub_title = "Osprey Documentation" if section == "docs" else "Osprey Wiki"
    hub_intro = (
        "All guides compiled directly from <code>docs/*.md</code> for Osprey "
        f"<code>v{VERSION}</code>. Press <span class=\"kbd\">Ctrl+K</span> to search every page."
        if section == "docs"
        else "Engineering deep dives, protocol notes, Frigate tuning, and hardware guides compiled from <code>wiki/*.md</code>."
    )
    hub_article = (
        f'<div class="docs-shell">{sidebar}'
        f'<article class="doc-article">'
        f'<div class="doc-meta"><span class="badge badge-ok">{len(records)} pages</span>'
        f"<span>Updated for v{VERSION}</span></div>"
        f"<h1>{hub_title}</h1>"
        f"<p>{hub_intro}</p>"
        f'<div class="doc-cards">{cards}</div>'
        f"</article></div>"
    )
    (out_dir / "index.html").write_text(
        page_shell(title=hub_title, base="../", active_nav=section, content_html=hub_article),
        encoding="utf-8",
    )
    return records


def build_changelog() -> dict[str, Any]:
    raw = CHANGELOG_SRC.read_text(encoding="utf-8")
    body_html, title, headings, excerpt = md_to_html(raw, "changelog")
    article = (
        '<div style="padding:108px 0 64px;max-width:920px;margin:0 auto;">'
        '<article class="doc-article">'
        f'<div class="doc-meta"><span class="badge badge-warn">Releases</span>'
        f"<span>Current: <code>v{VERSION}</code></span>"
        f'<a href="https://github.com/grayslawson/osprey/releases">GitHub Releases</a></div>'
        f"{body_html}"
        "</article></div>"
    )
    (SITE / "changelog.html").write_text(
        page_shell(
            title="Changelog",
            base="",
            active_nav="changelog",
            content_html=article,
            description=f"Release history for Osprey through v{VERSION}",
        ),
        encoding="utf-8",
    )
    return {
        "title": "Changelog",
        "section": "Changelog",
        "url": "changelog.html",
        "headings": " · ".join(headings[:12]),
        "excerpt": excerpt,
    }


def check_internal_links() -> list[str]:
    from html.parser import HTMLParser

    class _LinkCollector(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.links: list[str] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            for name, value in attrs:
                if name in ("href", "src") and value:
                    self.links.append(value)

    broken: list[str] = []
    for html_file in sorted(SITE.rglob("*.html")):
        text = html_file.read_text(encoding="utf-8")
        collector = _LinkCollector()
        collector.feed(text)
        for match in collector.links:
            raw = html.unescape(match).strip()
            if not raw or raw.startswith(("#", "http://", "https://", "mailto:", "data:")):
                continue
            parsed = urlparse(raw)
            rel_path = unquote(parsed.path)
            if not rel_path:
                continue
            target = (html_file.parent / rel_path).resolve()
            if not target.exists():
                broken.append(f"{html_file.relative_to(SITE)} -> {raw}")
    return broken


def main() -> int:
    sync_static_versions()
    records: list[dict[str, Any]] = []
    records.extend(build_collection(DOCS_SRC, SITE / "docs", "docs", "Docs", "README"))
    records.extend(build_collection(WIKI_SRC, SITE / "wiki", "wiki", "Wiki", "Home"))
    records.append(build_changelog())

    (SITE / "search-index.json").write_text(
        json.dumps(records, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    broken = check_internal_links()
    if broken:
        print("Broken internal links detected:", file=sys.stderr)
        for b in broken:
            print(f"  - {b}", file=sys.stderr)
        return 1

    print(f"Built Osprey Pages v{VERSION}: {len(records)} indexed pages, 0 broken internal links.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
