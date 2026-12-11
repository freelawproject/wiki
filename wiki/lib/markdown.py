"""Markdown rendering with wiki link resolution.

Wiki links use the syntax #page-slug. During rendering, these are
resolved to actual page URLs or shown as red links for missing pages.
"""

import re
from html import escape as html_escape
from html import unescape as html_unescape
from urllib.parse import urlparse

import markdown2
import nh3
from django.conf import settings
from django.db.models import Q
from django.urls import Resolver404, resolve

from wiki.directories.models import Directory, DirectoryRedirect
from wiki.lib.inheritance import resolve_effective_value
from wiki.lib.markdown_source import TAB_WIDTH, fence_scan

# ── Alert types (GitHub-style) ───────────────────────────────────────
_ALERT_TITLES = {
    "NOTE": "Note",
    "TIP": "Tip",
    "IMPORTANT": "Important",
    "WARNING": "Warning",
    "CAUTION": "Caution",
}

# Matches blockquotes starting with [!TYPE] (runs on sanitized HTML)
_ALERT_BLOCKQUOTE_RE = re.compile(
    r"<blockquote>\s*<p>\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]"
    r"\s*(?:<br\s*/?>)?\s*"
    r"(.*?)</blockquote>",
    re.DOTALL | re.IGNORECASE,
)

# Matches links followed by {button} suffix (runs on sanitized HTML)
_BUTTON_LINK_RE = re.compile(
    r'(<a\s[^>]*href="[^"]*"[^>]*)>((?:(?!</a>).)*)</a>'
    r"\s*\{button(?:-(outline|danger))?\}",
)

# Matches a {% tabs %}…{% endtabs %} marker pair (runs on sanitized HTML,
# where the markers render as bare <p> tags). Deliberately just a single
# lazy group with no nested quantifiers — regex-based validation of the
# enclosed content risks exponential backtracking (CodeQL); structure is
# validated by splitting on _TAB_MARKER_HTML_RE instead.
_TABS_RE = re.compile(
    r"<p>\{%\s*tabs\s*%\}</p>(.*?)<p>\{%\s*endtabs\s*%\}</p>",
    re.DOTALL | re.IGNORECASE,
)

# One <details>/</details> tag (any attributes; nh3 strips all but `open`)
# and a single-line <summary>…</summary>. A tag line is either of them, or
# a <details> tag followed by a <summary> on the same line, as GitHub allows.
_DETAILS_TAG = r"</?details(?:\s[^>\n]*)?>"
_SUMMARY_ELEMENT = r"<summary(?:\s[^>\n]*)?>[^\n]*</summary>"
_DETAILS_TAGS = (
    rf"(?:{_DETAILS_TAG}(?:{_SUMMARY_ELEMENT})?|{_SUMMARY_ELEMENT})"
)

# A line of markdown source holding only those tags. It is padded with blank
# lines so markdown2 wraps it in its own <p> (see _isolate_details_lines).
_DETAILS_LINE_RE = re.compile(
    rf"[ ]{{0,3}}{_DETAILS_TAGS}[ \t]*", re.IGNORECASE
)

# The same line once markdown2 has wrapped it in a paragraph. <details> can't
# live inside <p>, so the wrapper must come off before sanitizing. Always used
# with fullmatch() on a single line of HTML: one start position per line, so
# a long line of repeated tags can't trigger quadratic scanning.
_DETAILS_PARAGRAPH_RE = re.compile(rf"<p>({_DETAILS_TAGS})</p>", re.IGNORECASE)

# Matches the {% tab Name %} paragraphs emitted by _convert_tab_headings
# once markdown rendering wraps them in <p> tags. Name may carry inline
# HTML (a heading like `# *macOS*`) — tags are stripped on extraction.
_TAB_MARKER_HTML_RE = re.compile(
    r"<p>\{%\s*tab\s+(.*?)\s*%\}</p>", re.DOTALL | re.IGNORECASE
)

# A {% tabs %} or {% endtabs %} line in markdown source (group 1 is the
# "end" prefix, absent on the opening marker)
_TABS_BOUNDARY_RE = re.compile(
    r"^\s*\{%\s*(end)?tabs\s*%\}\s*$", re.IGNORECASE
)

# Leading whitespace of a line (always matches, possibly empty)
_LEADING_WS_RE = re.compile(r"[ \t]*")

# An ATX H1 line: exactly one #, required space, optional closing hashes
_TAB_HEADING_RE = re.compile(
    r"^ {0,3}#[ \t]+(?P<name>.+?)(?:[ \t]+#+)?[ \t]*$"
)

_SLUG_CHARS = r"[a-z0-9]+(?:-[a-z0-9]+)*"

# Captures a wiki-link target: an optional directory path, the page slug,
# and an optional #fragment anchor. Used as a building block in the three
# anchored regexes below (standalone, md-link, ref-link).
#   #slug                      → dir=None,     slug=slug,     fragment=None
#   #hr/onboarding             → dir="hr",     slug="onboarding"
#   #hr/docs/ci#setup          → dir="hr/docs", slug="ci", fragment="setup"
_WIKI_LINK_TARGET_RE = (
    rf"(?:(?P<dir>{_SLUG_CHARS}(?:/{_SLUG_CHARS})*)/)?"
    rf"(?P<slug>{_SLUG_CHARS})"
    rf"(?:#(?P<fragment>{_SLUG_CHARS}))?"
)

WIKI_LINK_RE = re.compile(r"(?<!\w)(?<!\()(?<!/)#" + _WIKI_LINK_TARGET_RE)

_MD_LINK_WIKI_RE = re.compile(
    r"\[(?P<text>[^\]]+)\]\(#" + _WIKI_LINK_TARGET_RE + r"\)"
)

_REF_LINK_WIKI_RE = re.compile(
    r"^(?P<prefix>\[[^\]]+\]:\s*)#" + _WIKI_LINK_TARGET_RE + r"\s*$",
    re.MULTILINE,
)

# Fenced code blocks and inline backticks — wiki link extraction and
# resolution must skip these so documentation examples aren't rewritten.
_CODE_REGIONS_RE = re.compile(r"```[\s\S]*?```|`[^`\n]+`")

# Pattern for auto-linking bare URLs (used by markdown2 link-patterns extra)
_AUTOLINK_RE = re.compile(r"(?<!\()(https?://[^\s<>\)\]\"]+)")

# Matches internal wiki URLs — full (https://domain/c/path) or relative (/c/path)
# Used to detect internal links for PageLink tracking.
_INTERNAL_URL_RE = re.compile(
    r"(?:"
    r"\[(?:[^\]]*)\]\((/c/[^)\s]+)\)"  # markdown link with relative path
    r"|"
    r"\[(?:[^\]]*)\]\((https?://[^)\s]+/c/[^)\s]+)\)"  # markdown link with full URL
    r"|"
    r"(?<!\()(/c/[^\s<>\)\]\"]+)"  # bare relative path
    r"|"
    r"(https?://[^\s<>\)\]\"]+/c/[^\s<>\)\]\"]+)"  # bare full URL
    r")"
)

# A URL token that may point at a wiki page — absolute (scheme + host) or
# root-relative — ending at whitespace or any markdown/HTML link delimiter.
# Used by ``internal_urls_to_wiki_links`` to rewrite pasted page URLs. The
# lookbehind skips tokens that are the tail of a word or a longer path,
# sit inside an HTML attribute (``href="..."``), or are wrapped in
# ``<angle brackets>``: rewriting any of those would corrupt the syntax
# around them.
_INTERNAL_URL_TOKEN_RE = re.compile(
    r"""(?<![\w/<"'=])"""
    r"""(?P<url>(?:https?://[^\s<>()\[\]"'/]+)?/c/[^\s<>()\[\]"']+)"""
)

# The ``[label]:`` opening of a reference-style link definition, up to the
# URL. Used to recognise ``[ref]: url "title"`` when deciding whether a
# URL token carries a link title.
_REF_DEF_PREFIX_RE = re.compile(r"[ \t]{0,3}\[[^\]]+\]:[ \t]*")

# Sentence punctuation that a bare URL in prose commonly runs into:
# "see https://wiki.free.law/c/hr/handbook." — not part of the URL.
_TRAILING_PUNCTUATION = ".,;:!?"

# A full wiki-link path (``dir/sub/slug`` or ``slug``) and a bare slug, as
# whole strings — used to check that a page's current path can be spelled
# in wiki-link syntax before rewriting a URL to it.
_WIKI_LINK_PATH_RE = re.compile(rf"{_SLUG_CHARS}(?:/{_SLUG_CHARS})*")
_SLUG_RE = re.compile(_SLUG_CHARS)


def _code_region_ranges(content):
    """Return (start, end) spans for fenced code blocks and inline backticks."""
    return [(m.start(), m.end()) for m in _CODE_REGIONS_RE.finditer(content)]


def _in_code_region(pos, ranges):
    return any(start <= pos < end for start, end in ranges)


def _content_path_from_url_path(url_path):
    """Return the ``dir/slug`` content path a URL path addresses, or None.

    Runs the path through Django's URL resolver and keeps only hits on the
    ``resolve_path`` catch-all — the route that serves pages and
    directories. Anything else under ``/c/`` (``/edit/``, ``/history/``,
    ``.md`` exports, comment and proposal routes, …) addresses a page's
    tooling rather than the page and returns None. Leaning on the resolver
    means new routes are excluded automatically instead of by hand.
    """
    try:
        match = resolve(url_path)
    except Resolver404:
        return None
    if match.url_name != "resolve_path":
        return None
    return match.kwargs.get("path", "").strip("/") or None


def _parse_internal_url(url, base_host):
    """Split an internal wiki URL into ``(dir_path, slug, fragment, query)``.

    Accepts absolute URLs on ``base_host`` and root-relative paths. Returns
    None for other hosts and for anything that isn't a page or directory
    URL (see ``_content_path_from_url_path``).
    """
    parsed = urlparse(url)
    if parsed.scheme and parsed.hostname != base_host:
        return None
    content_path = _content_path_from_url_path(parsed.path)
    if content_path is None:
        return None
    if "/" in content_path:
        dir_path, slug = content_path.rsplit("/", 1)
    else:
        dir_path, slug = "", content_path
    if not slug:
        return None
    return dir_path, slug, parsed.fragment, parsed.query


def _base_host():
    """Hostname of ``settings.BASE_URL`` — the wiki's own domain."""
    return urlparse(getattr(settings, "BASE_URL", "")).hostname or ""


def extract_references_from_internal_urls(content):
    """Extract (dir_path, slug) references from internal wiki URLs.

    Finds URLs like /c/dir/slug or {BASE_URL}/c/dir/slug and returns a
    set of (directory_path, slug) tuples. URL #fragments and code-block
    regions are skipped.
    """
    base_host = _base_host()
    code_ranges = _code_region_ranges(content)
    refs = set()
    for match in _INTERNAL_URL_RE.finditer(content):
        if _in_code_region(match.start(), code_ranges):
            continue
        url = (
            match.group(1)
            or match.group(2)
            or match.group(3)
            or match.group(4)
        )
        if not url:
            continue
        parsed = _parse_internal_url(url, base_host)
        if parsed is None:
            continue
        dir_path, slug, _fragment, _query = parsed
        refs.add((dir_path, slug))
    return refs


def _has_link_title(match):
    """True when a URL token is a link target followed by a ``"title"``.

    ``[text](url "title")`` and ``[ref]: url "title"`` have no wiki-link
    spelling — neither ``_MD_LINK_WIKI_RE`` nor ``_REF_LINK_WIKI_RE``
    accepts a title — so rewriting the URL inside them would leave a link
    the resolver no longer recognises. A bare URL in prose followed by a
    quote or parenthesis is not a link target and doesn't count.
    """
    string = match.string
    after = string[match.end() :]
    if after[:1] not in (" ", "\t"):
        return False
    if after.lstrip(" \t")[:1] not in ('"', "'", "("):
        return False
    start = match.start()
    if string[max(start - 2, 0) : start] == "](":
        return True
    line_start = string.rfind("\n", 0, start) + 1
    return _REF_DEF_PREFIX_RE.fullmatch(string, line_start, start) is not None


def internal_urls_to_wiki_links(content):
    """Rewrite URLs that point at wiki pages into ``#dir/slug`` wiki links.

    Editors often paste a page's URL — ``[help](https://wiki.free.law/c/help/login)``
    — where the wiki-link form ``[help](#help/login)`` belongs. Both render,
    but only the wiki-link form is what the rest of the wiki keys on: link
    resolution through renames and moves, the collision rewriter, title
    rendering for bare references, and so on. ``Page.save()`` runs this
    over content before persisting it so stored pages only ever carry the
    canonical form.

    Rewrites absolute URLs on ``BASE_URL``'s host and root-relative ``/c/``
    paths wherever they appear — ``[text](url)``, ``[ref]: url``, or bare
    in prose — and preserves a ``#fragment``. A URL is only rewritten when
    it resolves to an existing page, directly or through a redirect, so
    directory URLs, page-action URLs, typos, and anything that can't be
    spelled as a wiki link (``.md`` exports, query strings, non-slug
    fragments) are left untouched. A redirected URL is rewritten to the
    page's *current* path. Code regions are skipped.
    """
    if not content or "/c/" not in content:
        return content

    # Inline import to avoid circular dependency
    # (lib/markdown → lib/page_utils → pages/models → lib/markdown)
    from wiki.lib.page_utils import page_for_url_path

    base_host = _base_host()
    code_ranges = _code_region_ranges(content)
    # Each distinct path costs a chain of lookups; resolve it once per call
    # however many times the content repeats it.
    resolved = {}

    def resolve_path(content_path):
        if content_path not in resolved:
            resolved[content_path] = page_for_url_path(content_path)
        return resolved[content_path]

    def replace(match):
        if _in_code_region(match.start(), code_ranges):
            return match.group(0)
        if _has_link_title(match):
            return match.group(0)
        url = match.group("url")
        stripped = url.rstrip(_TRAILING_PUNCTUATION)
        suffix = url[len(stripped) :]
        parsed = _parse_internal_url(stripped, base_host)
        if parsed is None:
            return match.group(0)
        dir_path, slug, fragment, query = parsed
        if query:
            return match.group(0)
        if fragment and not _SLUG_RE.fullmatch(fragment):
            return match.group(0)
        page = resolve_path(f"{dir_path}/{slug}" if dir_path else slug)
        if page is None:
            return match.group(0)
        path = page.content_path
        if not _WIKI_LINK_PATH_RE.fullmatch(path):
            return match.group(0)
        return _append_fragment(f"#{path}", fragment) + suffix

    return _INTERNAL_URL_TOKEN_RE.sub(replace, content)


def extract_slugs_from_internal_urls(content):
    """Return bare slugs referenced by internal wiki URLs.

    Convenience wrapper over ``extract_references_from_internal_urls``.
    """
    return {
        slug for _dir, slug in extract_references_from_internal_urls(content)
    }


ALLOWED_TAGS = {
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "p",
    "a",
    "ul",
    "ol",
    "li",
    "code",
    "pre",
    "blockquote",
    "em",
    "strong",
    "del",
    "table",
    "thead",
    "tbody",
    "tr",
    "th",
    "td",
    "br",
    "hr",
    "img",
    "span",
    "div",
    "input",
    "label",
    "sup",
    "sub",
    "dl",
    "dt",
    "dd",
    "kbd",
    "details",
    "summary",
}

ALLOWED_ATTRIBUTES = {
    "a": {"href", "title"},
    "img": {"src", "alt", "title"},
    "input": {"type", "checked", "disabled"},
    "p": {"class"},
    "span": {"class"},
    "th": {"align"},
    "td": {"align"},
    "h1": {"id"},
    "h2": {"id"},
    "h3": {"id"},
    "h4": {"id"},
    "h5": {"id"},
    "h6": {"id"},
    "code": {"class"},
    "details": {"open"},
}

ALLOWED_URL_SCHEMES = {"http", "https", "mailto"}


class MarkdownResult(str):
    """String subclass that carries a toc_html attribute."""

    toc_html = ""


def _sanitize(html):
    """Sanitize HTML through nh3.

    SECURITY: markdown2 passes raw HTML through unchanged, so user
    content like ``<script>`` or ``<img onerror=...>`` would execute.
    This function strips all tags/attributes not in the allowlists.
    """
    return nh3.clean(
        html,
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRIBUTES,
        url_schemes=ALLOWED_URL_SCHEMES,
    )


def _iter_references(content, code_ranges):
    """Yield (dir_path, slug) tuples for every wiki link across all syntaxes.

    Walks all three regexes (standalone, md-link, ref-link). Matches inside
    fenced code blocks or inline backticks are skipped. ``dir_path`` is the
    full directory path, or ``""`` for bare references.
    """
    for regex in (WIKI_LINK_RE, _MD_LINK_WIKI_RE, _REF_LINK_WIKI_RE):
        for m in regex.finditer(content):
            if _in_code_region(m.start(), code_ranges):
                continue
            yield m.group("dir") or "", m.group("slug")


def resolve_references(references, exclude_pk=None):
    """Resolve a set of ``(dir_path, slug)`` tuples to ``Page`` objects.

    Returns a dict ``{(dir_path, slug): Page}``. Qualified refs (non-empty
    ``dir_path``) match on ``(directory.path, slug)`` exactly. Bare refs
    (``dir_path == ""``) use a ``created_at`` tiebreaker — the oldest
    active page with that slug wins, across any directory. ``SlugRedirect``
    is consulted as a fallback for anything that didn't match directly, and
    ``DirectoryRedirect`` for qualified refs whose directory has since moved.

    Shared by ``resolve_wiki_links`` (link rendering) and
    ``Page._update_page_links`` (PageLink graph maintenance), so both
    layers agree on what each textual reference points to.

    If ``exclude_pk`` is given, the matching page is skipped — useful for
    link-tracking where self-references shouldn't be recorded.
    """
    # Inline import to avoid circular dependency (pages/models ↔ lib/markdown)
    from wiki.pages.models import Page, SlugRedirect

    qualified_refs = {(d, s) for d, s in references if d}
    bare_slugs = {s for d, s in references if not d}

    page_qs = Page.objects.all()
    redirect_qs = SlugRedirect.objects.all()
    if exclude_pk is not None:
        page_qs = page_qs.exclude(pk=exclude_pk)
        redirect_qs = redirect_qs.exclude(page_id=exclude_pk)

    resolved = {}

    if qualified_refs:
        q = Q()
        for d, s in qualified_refs:
            q |= Q(directory__path=d, slug=s)
        for p in page_qs.filter(q).select_related("directory"):
            resolved[(p.directory.path, p.slug)] = p
        missing = qualified_refs - set(resolved.keys())
        if missing:
            rq = Q()
            for d, s in missing:
                rq |= Q(directory__path=d, old_slug=s)
            for r in redirect_qs.filter(rq).select_related(
                "page__directory", "directory"
            ):
                resolved[(r.directory.path, r.old_slug)] = r.page

        missing = qualified_refs - set(resolved.keys())
        if missing:
            # The directory component may be stale rather than the slug: an
            # ancestor directory moved and took the page along with it. The
            # fallback above can't see these — it matches a redirect by its
            # directory's *current* path, which the move just rewrote.
            moved = {
                r.old_path: r.directory_id
                for r in DirectoryRedirect.objects.filter(
                    old_path__in={d for d, _ in missing}
                )
            }
            stale_dir_refs = [(d, s) for d, s in missing if d in moved]

            mq = Q()
            for d, s in stale_dir_refs:
                mq |= Q(directory_id=moved[d], slug=s)
            if mq:
                by_dir_slug = {
                    (p.directory_id, p.slug): p
                    for p in page_qs.filter(mq).select_related("directory")
                }
                for d, s in stale_dir_refs:
                    page = by_dir_slug.get((moved[d], s))
                    if page is not None:
                        resolved[(d, s)] = page

            # A page can be renamed *and* carried along by an ancestor's
            # move, leaving both halves of the ref stale. Resolve the
            # directory hop first, then the rename within it — the same two
            # steps ``moved_target`` takes for the equivalent URL.
            renamed_refs = [
                (d, s) for d, s in stale_dir_refs if (d, s) not in resolved
            ]
            rq = Q()
            for d, s in renamed_refs:
                rq |= Q(directory_id=moved[d], old_slug=s)
            if rq:
                by_dir_old_slug = {
                    (r.directory_id, r.old_slug): r.page
                    for r in redirect_qs.filter(rq).select_related(
                        "page__directory"
                    )
                }
                for d, s in renamed_refs:
                    page = by_dir_old_slug.get((moved[d], s))
                    if page is not None:
                        resolved[(d, s)] = page

    if bare_slugs:
        seen = set()
        for p in (
            page_qs.filter(slug__in=bare_slugs)
            .order_by("slug", "created_at")
            .select_related("directory")
        ):
            if p.slug not in seen:
                seen.add(p.slug)
                resolved[("", p.slug)] = p
        missing = bare_slugs - seen
        if missing:
            for r in (
                redirect_qs.filter(old_slug__in=missing)
                .order_by("old_slug", "page__created_at")
                .select_related("page__directory")
            ):
                if r.old_slug not in seen:
                    seen.add(r.old_slug)
                    resolved[("", r.old_slug)] = r.page

    return resolved


def _build_link_resolver(content, code_ranges, viewer=None):
    """Return ``resolve(dir_path, slug) -> Page | None`` for ``content``.

    Thin wrapper around ``resolve_references`` that extracts the refs
    from ``content`` first.

    When ``viewer`` is provided, a reference to a page that viewer cannot
    view resolves to ``None`` (treated exactly like a missing page). This
    keeps a standalone ``#slug`` from rendering a non-viewable page's title
    and URL — otherwise a public page that references an internal one would
    leak the internal page's title to anyone, including guest-tier users.
    """
    references = set(_iter_references(content, code_ranges))
    resolved = resolve_references(references)

    can_view = None
    if viewer is not None:
        # Inline import to avoid a circular dependency
        # (markdown → permissions → pages.models → markdown).
        from wiki.lib.permissions import can_view_page

        can_view = can_view_page

    def resolve(dir_path, slug):
        page = resolved.get((dir_path, slug))
        if page is None or can_view is None:
            return page
        return page if can_view(viewer, page) else None

    return resolve


def _append_fragment(url, fragment):
    return f"{url}#{fragment}" if fragment else url


def resolve_wiki_links(content, viewer=None, mark_missing=True):
    """Replace #slug and #dir/slug references with proper markdown links.

    Handles three syntaxes:
    - Standalone: #slug → [Title](/dir/path/slug)
    - Inline link: [text](#slug) → [text](/dir/path/slug)
    - Reference link: [ref]: #slug → [ref]: /dir/path/slug

    Qualified (#dir/slug) forms resolve unambiguously via directory path.
    Bare (#slug) forms resolve via the oldest matching page (legacy
    shorthand). Known refs become links; unknown standalone refs render
    as red text (left as written when ``mark_missing`` is False, for
    readers that don't render HTML); unknown md/ref refs are left as-is
    (may be heading anchors).
    """
    code_ranges = _code_region_ranges(content)
    # Bail fast if there are no wiki-link-shaped tokens at all
    if not any(True for _ in _iter_references(content, code_ranges)):
        return content

    resolve = _build_link_resolver(content, code_ranges, viewer)

    def replace_md_link(match):
        if _in_code_region(match.start(), code_ranges):
            return match.group(0)
        text = match.group("text")
        dir_path = match.group("dir") or ""
        slug = match.group("slug")
        fragment = match.group("fragment")
        page = resolve(dir_path, slug)
        if page is not None:
            url = _append_fragment(page.get_absolute_url(), fragment)
            return f"[{text}]({url})"
        return match.group(0)

    content = _MD_LINK_WIKI_RE.sub(replace_md_link, content)
    # Each sub can change content length, so code-region offsets shift —
    # recompute before the next callback that consults them.
    code_ranges_after_md = _code_region_ranges(content)

    def replace_ref_link(match):
        if _in_code_region(match.start(), code_ranges_after_md):
            return match.group(0)
        prefix = match.group("prefix")
        dir_path = match.group("dir") or ""
        slug = match.group("slug")
        fragment = match.group("fragment")
        page = resolve(dir_path, slug)
        if page is not None:
            url = _append_fragment(page.get_absolute_url(), fragment)
            return f"{prefix}{url}"
        return match.group(0)

    content = _REF_LINK_WIKI_RE.sub(replace_ref_link, content)
    code_ranges_after_ref = _code_region_ranges(content)

    def replace_link(match):
        if _in_code_region(match.start(), code_ranges_after_ref):
            return match.group(0)
        dir_path = match.group("dir") or ""
        slug = match.group("slug")
        fragment = match.group("fragment")
        # Skip if this sits inside a reference-style definition — replace_ref_link
        # already handled those.
        line_start = match.string.rfind("\n", 0, match.start()) + 1
        line_end = match.string.find("\n", match.end())
        if line_end == -1:
            line_end = len(match.string)
        line = match.string[line_start:line_end]
        if _REF_LINK_WIKI_RE.match(line):
            return match.group(0)
        page = resolve(dir_path, slug)
        if page is not None:
            url = _append_fragment(page.get_absolute_url(), fragment)
            return f"[{page.title}]({url})"
        if not mark_missing:
            return match.group(0)
        return (
            f'<span class="text-red-500 dark:text-red-400" '
            f'title="Page not found">{match.group(0)}</span>'
        )

    return WIKI_LINK_RE.sub(replace_link, content)


def extract_all_wiki_references(content):
    """Extract (dir_path, slug) references from all wiki link syntaxes.

    Finds references from:
    - Standalone #slug and #dir/slug
    - [text](#slug) / [text](#dir/slug)
    - [ref]: #slug / [ref]: #dir/slug

    Returns a set of (dir_path, slug) tuples. dir_path is "" for bare
    references. Code-block and inline-backtick regions are skipped.
    """
    code_ranges = _code_region_ranges(content)
    return set(_iter_references(content, code_ranges))


def extract_all_wiki_slugs(content):
    """Return the set of bare slugs referenced by any wiki link syntax.

    This is a convenience wrapper over ``extract_all_wiki_references``
    that drops the directory component — useful when callers want a
    coarse "does this page mention slug X anywhere" check. For link
    resolution, prefer ``extract_all_wiki_references``.
    """
    return {slug for _dir, slug in extract_all_wiki_references(content)}


def qualify_bare_links(content, target_slug, qualified_path):
    """Rewrite bare ``#<target_slug>`` references to ``#<qualified_path>``.

    Used when a save introduces a slug collision: links elsewhere in the
    wiki that used the bare form to point at a now-ambiguous slug get
    rewritten in-place to their qualified form. Fragments are preserved.
    ``qualified_path`` is the full directory-plus-slug path (e.g.,
    ``"hr/overview"``). Rewrites happen in standalone ``#slug``,
    ``[text](#slug)``, and ``[ref]: #slug`` forms; matches inside code
    regions are skipped.
    """
    code_ranges = _code_region_ranges(content)

    def _should_rewrite(match):
        if _in_code_region(match.start(), code_ranges):
            return False
        if match.group("dir"):
            return False
        return match.group("slug") == target_slug

    def _new_ref(match):
        fragment = match.group("fragment")
        new = f"#{qualified_path}"
        if fragment:
            new += f"#{fragment}"
        return new

    # Rewrite reference-style definitions first so the standalone pass
    # doesn't mistake them for bare references.
    def replace_ref(match):
        if not _should_rewrite(match):
            return match.group(0)
        return f"{match.group('prefix')}{_new_ref(match)}"

    content = _REF_LINK_WIKI_RE.sub(replace_ref, content)
    code_ranges = _code_region_ranges(content)

    def replace_md(match):
        if not _should_rewrite(match):
            return match.group(0)
        return f"[{match.group('text')}]({_new_ref(match)})"

    content = _MD_LINK_WIKI_RE.sub(replace_md, content)
    code_ranges = _code_region_ranges(content)

    def replace_standalone(match):
        if not _should_rewrite(match):
            return match.group(0)
        # Skip lines that are ref-style definitions (handled above).
        line_start = match.string.rfind("\n", 0, match.start()) + 1
        line_end = match.string.find("\n", match.end())
        if line_end == -1:
            line_end = len(match.string)
        if _REF_LINK_WIKI_RE.match(match.string[line_start:line_end]):
            return match.group(0)
        return _new_ref(match)

    return WIKI_LINK_RE.sub(replace_standalone, content)


# ── Markdown stripping (plain-text extraction) ──────────────────────

_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```")
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_HEADING_RE = re.compile(r"^[ \t]*#{1,6}\s+", re.MULTILINE)
_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
# Asterisk emphasis is stripped anywhere, but underscore emphasis only at word
# edges, so intra-word underscores in identifiers (PRAY_AND_PAY, snake_case)
# survive in plain-text extraction — matching the renderer's middle-word-em.
_BOLD_ITALIC_RE = re.compile(r"\*{1,3}|(?<!\w)_{1,3}|_{1,3}(?!\w)")
_STRIKETHROUGH_RE = re.compile(r"~~")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_HR_RE = re.compile(r"^[-*_]{3,}\s*$", re.MULTILINE)
_BLOCKQUOTE_RE = re.compile(r"^>\s?", re.MULTILINE)
_ALERT_MARKER_STRIP_RE = re.compile(
    r"\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*", re.IGNORECASE
)
_BUTTON_SUFFIX_STRIP_RE = re.compile(r"\{button(?:-(outline|danger))?\}")
_TABS_MARKER_STRIP_RE = re.compile(
    r"^[ \t]*\{%[ \t]*(?:end)?tabs[ \t]*%\}[ \t\r]*$",
    re.MULTILINE | re.IGNORECASE,
)
_UL_RE = re.compile(r"^[\s]*[-*+]\s+", re.MULTILINE)
_OL_RE = re.compile(r"^[\s]*\d+\.\s+", re.MULTILINE)
_WHITESPACE_RE = re.compile(r"\s+")


def strip_markdown(text: str) -> str:
    """Convert markdown to plain text by removing all formatting syntax.

    Strips heading markers, code blocks, links, emphasis, images, HTML
    tags, blockquotes, list markers, and horizontal rules. Heading text,
    link text, and inline-code content are preserved.
    """
    if not text:
        return ""

    text = _FENCED_CODE_RE.sub("", text)
    text = _INLINE_CODE_RE.sub(r"\1", text)
    text = _HEADING_RE.sub("", text)
    text = _IMAGE_RE.sub("", text)
    text = _LINK_RE.sub(r"\1", text)
    text = _BOLD_ITALIC_RE.sub("", text)
    text = _STRIKETHROUGH_RE.sub("", text)
    text = _HTML_TAG_RE.sub("", text)
    text = _HR_RE.sub("", text)
    text = _BLOCKQUOTE_RE.sub("", text)
    text = _ALERT_MARKER_STRIP_RE.sub("", text)
    text = _BUTTON_SUFFIX_STRIP_RE.sub("", text)
    text = _TABS_MARKER_STRIP_RE.sub("", text)
    text = _UL_RE.sub("", text)
    text = _OL_RE.sub("", text)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    return text


_INTERNAL_HREF_RE = re.compile(r'<a\s+href="((?:https?://[^"]*)?/c/[^"]+)"')


def _add_nofollow_to_non_public_links(html):
    """Add rel="nofollow" to internal links pointing to non-public content.

    Finds <a href="/c/..."> tags, uses Django's URL resolver to extract
    content paths, then batch-checks pages and directories. Adds
    rel="nofollow" when the target is non-public or doesn't exist
    (broken link → 404 for crawlers).
    """
    # Inline import to avoid circular dependency (pages/models ↔ lib/markdown)
    from wiki.pages.models import Page

    hrefs = _INTERNAL_HREF_RE.findall(html)
    if not hrefs:
        return html

    # Action URLs (edit, move, etc.) resolve to None here; they're already
    # blocked by robots.txt.
    path_by_href = {}
    slug_set = set()
    for href in hrefs:
        content_path = _content_path_from_url_path(urlparse(href).path)
        if content_path is None:
            continue
        path_by_href[href] = content_path
        slug_set.add(content_path.rsplit("/", 1)[-1])

    if not path_by_href:
        return html

    # Batch-load pages by slug, then index by content_path
    pages = Page.objects.filter(slug__in=slug_set).select_related(
        "directory", "directory__parent", "directory__parent__parent"
    )
    page_by_path = {p.content_path: p for p in pages}

    # For paths that didn't match a page, check directories
    unique_paths = set(path_by_href.values())
    unmatched = unique_paths - set(page_by_path.keys())
    dir_by_path = {}
    if unmatched:
        dirs = Directory.objects.filter(path__in=unmatched).select_related(
            "parent", "parent__parent", "parent__parent__parent"
        )
        dir_by_path = {d.path: d for d in dirs}

    # Determine which hrefs need nofollow
    nofollow_hrefs = set()
    for href, content_path in path_by_href.items():
        page = page_by_path.get(content_path)
        if page:
            effective_vis, _ = resolve_effective_value(page, "visibility")
            if effective_vis != "public":
                nofollow_hrefs.add(href)
            continue

        directory = dir_by_path.get(content_path)
        if directory:
            effective_vis, _ = resolve_effective_value(directory, "visibility")
            if effective_vis != "public":
                nofollow_hrefs.add(href)
            continue

        # Neither page nor directory — broken link leads to 404
        nofollow_hrefs.add(href)

    if not nofollow_hrefs:
        return html

    def add_rel(match):
        href = match.group(1)
        if href in nofollow_hrefs:
            return f'<a rel="nofollow" href="{href}"'
        return match.group(0)

    return _INTERNAL_HREF_RE.sub(add_rel, html)


def _convert_alerts(html):
    """Convert GitHub-style alert blockquotes to styled divs.

    Transforms blockquotes starting with [!NOTE], [!TIP], [!IMPORTANT],
    [!WARNING], or [!CAUTION] into styled alert containers. Runs after
    sanitization so injected HTML is already stripped.
    """

    def replace_alert(match):
        alert_type = match.group(1).upper()
        css_class = alert_type.lower()
        title = _ALERT_TITLES[alert_type]
        content = match.group(2).strip()
        # Ensure content starts with a <p> tag (it was mid-paragraph)
        if not content.startswith("<p>"):
            content = "<p>" + content
        return (
            f'<div class="markdown-alert markdown-alert-{css_class}">'
            f'<p class="markdown-alert-title">{title}</p>'
            f"\n{content}"
            f"\n</div>"
        )

    return _ALERT_BLOCKQUOTE_RE.sub(replace_alert, html)


def _convert_button_links(html):
    """Convert links with {button} suffix to button-styled links.

    Transforms [text](url){button} into a link with btn btn-primary classes.
    Also supports {button-outline}, {button-danger}, {button-ghost}. Runs
    after sanitization so the class attribute is safely added.
    """

    def replace_button(match):
        tag_attrs = match.group(1)
        text = match.group(2)
        variant = match.group(3) or "primary"
        return f'{tag_attrs} class="btn btn-{variant}">{text}</a>'

    return _BUTTON_LINK_RE.sub(replace_button, html)


def _indent_width(line):
    """Columns of leading whitespace, counting tabs the way markdown2 does."""
    return len(_LEADING_WS_RE.match(line).group(0).expandtabs(TAB_WIDTH))


def _is_list_item(line):
    """Whether ``line`` starts a list item (``-``/``*``/``+`` or ``1.``).

    Plain string checks rather than a regex: a ``\\d+`` scan over
    user-controlled lines is flagged as polynomial ReDoS (CodeQL).
    """
    text = line.lstrip(" \t")
    if text[:1] in ("-", "*", "+"):
        rest = text[1:]
    else:
        digits = len(text) - len(text.lstrip("0123456789"))
        if not digits or text[digits : digits + 1] != ".":
            return False
        rest = text[digits + 1 :]
    return rest[:1] in (" ", "\t") and bool(rest.strip())


def _list_item_column(lines, fenced, idx):
    """Marker column of the list item whose content holds line ``idx``.

    For a line indented 4+ columns. Walks back to the list item
    containing the line, passing over the item's own continuation
    paragraphs, each of which must be indented deeper than the one before
    it. The line is the item's content only if it is indented less than 8
    columns past the item's marker; any deeper is an indented code block
    inside the item. Returns None for that, and when the walk reaches a
    top-level paragraph, a heading, or the top of the document instead —
    the line is then an indented code block outside any list.
    """
    width = _indent_width(lines[idx])
    bound = width
    for j in range(idx - 1, -1, -1):
        line = lines[j]
        if fenced[j] or not line.strip():
            continue
        line_width = _indent_width(line)
        if line_width >= bound:
            continue
        if _is_list_item(line):
            return line_width if width < line_width + 8 else None
        if line_width == 0:
            return None
        bound = line_width
    return None


def _stays_in_item(lines, fenced, start, end, item_column):
    """Whether every non-blank line strictly between start and end is
    indented past ``item_column`` (fenced lines aside).

    A line at or left of the item's marker — the next list item, an
    outdented paragraph — means the group has left the list item it
    opened in. Body lines need not line up with the markers.
    """
    return all(
        fenced[j]
        or not lines[j].strip()
        or _indent_width(lines[j]) > item_column
        for j in range(start + 1, end)
    )


def _closed_tabs_ranges(lines):
    """Return (start, end, base) for each convertible {% tabs %} region.

    Fence-aware: markers inside code fences don't count. Only regions
    with a matching ``{% endtabs %}`` at the same indentation (any 0–3
    columns counting as the same, as for headings) are returned. An
    unclosed opening marker yields no range, so headings after it are
    left alone rather than silently consumed for the rest of the
    document.

    ``base`` is the column tab headings are matched from: 0 for a
    top-level region (marker indented up to 3 columns), or the marker's
    indentation for a region nested in a list item. A region indented
    4+ columns is converted only when it is list item content (see
    _list_item_column) and stays within that item from marker to marker;
    otherwise it is an indented code block — literal text, such as a
    syntax example — or would make the tab panels straddle the list's
    closing tags, and is skipped.
    """
    scanned = list(fence_scan(lines))
    fenced = [in_fence for _, _, in_fence in scanned]
    ranges = []
    open_idx = None
    for i, line, in_fence in scanned:
        if in_fence:
            continue
        boundary = _TABS_BOUNDARY_RE.match(line)
        if not boundary:
            continue
        if boundary.group(1) is None:
            open_idx = i
            continue
        if open_idx is None:
            continue
        start, open_idx = open_idx, None
        width = _indent_width(lines[start])
        if width < 4:
            if _indent_width(line) < 4:
                ranges.append((start, i, 0))
            continue
        if _indent_width(line) != width:
            continue
        item_column = _list_item_column(lines, fenced, start)
        if item_column is not None and _stays_in_item(
            lines, fenced, start, i, item_column
        ):
            ranges.append((start, i, width))
    return ranges


def _convert_tab_headings(content):
    """Rewrite H1 lines inside {% tabs %} regions to {% tab %} markers.

    Runs on markdown source, before markdown2, so the tab-name headings
    never get header ids and never enter the TOC — they are UI labels,
    not document structure. Each marker is padded with blank lines so it
    renders as its own ``<p>{% tab Name %}</p>``, which _convert_tabs
    then turns into a panel boundary. The {% tabs %}/{% endtabs %} lines
    of converted regions get the same padding, so a missing blank line
    around a boundary can't merge it into a neighboring paragraph and
    stop _TABS_RE from matching.

    Only properly closed regions are rewritten (see _closed_tabs_ranges),
    and H1s inside code fences are left alone. A tab heading may be
    indented up to 3 columns past its region's base column. Markers keep
    their heading's indentation, so a group stays in the list item it
    was written in.
    """
    if "{%" not in content:
        return content

    lines = content.split("\n")
    ranges = _closed_tabs_ranges(lines)
    if not ranges:
        return content
    boundary_lines = {i for start, end, _ in ranges for i in (start, end)}

    out = []
    for i, line, in_fence in fence_scan(lines):
        if i in boundary_lines:
            out.extend(["", line, ""])
            continue
        region = next((r for r in ranges if r[0] < i < r[1]), None)
        if in_fence or region is None:
            out.append(line)
            continue
        base = region[2]
        heading = (
            _TAB_HEADING_RE.match(line.lstrip(" \t"))
            if base <= _indent_width(line) < base + 4
            else None
        )
        if not heading:
            out.append(line)
            continue
        lead = _LEADING_WS_RE.match(line).group(0)
        out.extend(["", f"{lead}{{% tab {heading.group('name')} %}}", ""])
    return "\n".join(out)


def _isolate_details_lines(content):
    """Pad standalone <details>/<summary> lines with blank lines.

    Runs on markdown source, before markdown2, so each tag becomes its own
    ``<p>`` regardless of whether the author left blank lines around it.
    Markdown between the tags renders normally. Lines inside code fences
    are left alone.
    """
    if "<" not in content:
        return content
    out = []
    for _i, line, in_fence in fence_scan(content.split("\n")):
        if not in_fence and _DETAILS_LINE_RE.fullmatch(line):
            out.extend(["", line.rstrip(), ""])
            continue
        out.append(line)
    return "\n".join(out)


def _unwrap_details_paragraphs(html):
    """Strip the ``<p>`` markdown2 puts around <details>/<summary> lines.

    Must run before sanitizing: the HTML parser closes a ``<p>`` when it
    meets ``<details>``, which would leave empty paragraphs behind.
    """
    lines = html.split("\n")
    for i, line in enumerate(lines):
        match = _DETAILS_PARAGRAPH_RE.fullmatch(line)
        if match:
            lines[i] = match.group(1)
    return "\n".join(lines)


def _convert_tabs(html):
    """Convert {% tabs %}…{% endtabs %} groups to content-tab containers.

    Splits the region on the ``<p>{% tab Name %}</p>`` markers produced by
    _convert_tab_headings and wraps each section in a labeled panel div;
    the tab bar itself is built client-side by code-blocks.js from each
    panel's data-label. Regions with no tab markers, content before the
    first marker, or an empty tab name are left untouched, keeping the
    markers visible as an authoring hint.
    """

    def replace_tabs(match):
        parts = _TAB_MARKER_HTML_RE.split(match.group(1))
        # parts = [before_first_marker, label1, body1, label2, body2, …]
        if len(parts) < 3 or parts[0].strip():
            return match.group(0)
        panels = []
        for label_html, body in zip(parts[1::2], parts[2::2], strict=True):
            label = _HTML_TAG_RE.sub("", label_html)
            label = _WHITESPACE_RE.sub(" ", label).strip()
            if not label:
                return match.group(0)
            # SECURITY: runs post-sanitization, so a quote in the heading
            # text could otherwise break out of the data-label attribute.
            # Unescape first — the label text is already entity-encoded
            # sanitized HTML and would double-escape.
            attr = html_escape(html_unescape(label))
            panels.append(
                f'<div class="content-tab-panel" data-label="{attr}">\n'
                f"{body.strip()}\n</div>"
            )
        return '<div class="content-tabs">\n' + "\n".join(panels) + "\n</div>"

    return _TABS_RE.sub(replace_tabs, html)


def render_markdown(content, viewer=None):
    """Render markdown content to HTML with wiki link resolution and TOC.

    When ``viewer`` is provided, wiki-link references to pages that viewer
    cannot view are left unresolved (rendered as not-found) so the target's
    title and URL aren't disclosed. Pass the request user at every
    user-facing call site; leave it None only for system/no-viewer contexts.
    """
    # Browsers submit textarea content with CRLF; the line-based source
    # pre-passes below expect LF.
    content = content.replace("\r\n", "\n").replace("\r", "\n")
    content = resolve_wiki_links(content, viewer=viewer)
    content = _convert_tab_headings(content)
    content = _isolate_details_lines(content)
    html = markdown2.markdown(
        content,
        extras={
            "fenced-code-blocks": None,
            # Emit the fence's language as a `language-<lang>` class on the
            # <code> element (and skip markdown2's own Pygments pass) so the
            # client-side highlight.js honors the requested language instead
            # of auto-detecting. A bare ```` ``` ```` fence gets no class and
            # still auto-detects; ```` ```plaintext ```` disables highlighting.
            "highlightjs-lang": None,
            "tables": None,
            "header-ids": None,
            "toc": None,
            "strike": None,
            "task_list": None,
            "cuddled-lists": None,
            "link-patterns": None,
            # Disallow emphasis in the middle of words so identifiers like
            # PRAY_AND_PAY or snake_case aren't mangled into PRAY<em>AND</em>PAY.
            # Edge-of-word _italic_, *italic*, **bold**, and __bold__ all
            # work. Requires markdown2 >= 2.5.5: 2.5.4 broke __bold__
            # (#679) and mis-paired two **bold** spans in one paragraph.
            "middle-word-em": False,
        },
        link_patterns=[(_AUTOLINK_RE, r"\1")],
    )
    toc = getattr(html, "toc_html", "")
    sanitized = _sanitize(_unwrap_details_paragraphs(str(html)))
    processed = _add_nofollow_to_non_public_links(sanitized)
    processed = _convert_alerts(processed)
    processed = _convert_button_links(processed)
    processed = _convert_tabs(processed)
    result = MarkdownResult(processed)
    result.toc_html = _sanitize(toc) if toc else ""
    return result
