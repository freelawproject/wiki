"""Tests for markdown utilities: strip_markdown, render_markdown, internal URL extraction."""

import time
from unittest.mock import patch

import pytest
from django.contrib.auth.models import AnonymousUser
from django.urls import reverse

from wiki.lib.markdown import (
    _MD_LINK_WIKI_RE,
    _REF_LINK_WIKI_RE,
    WIKI_LINK_RE,
    _add_nofollow_to_non_public_links,
    _convert_alerts,
    _convert_button_links,
    _convert_tab_headings,
    _convert_tabs,
    _isolate_details_lines,
    _unwrap_details_paragraphs,
    extract_all_wiki_slugs,
    extract_slugs_from_internal_urls,
    internal_urls_to_wiki_links,
    render_markdown,
    resolve_wiki_links,
    strip_markdown,
)
from wiki.pages.models import Page, SlugRedirect


class TestStripMarkdown:
    def test_plain_text_unchanged(self):
        assert strip_markdown("Hello world") == "Hello world"

    def test_empty_input(self):
        assert strip_markdown("") == ""
        assert strip_markdown(None) == ""

    def test_strips_heading_markers(self):
        result = strip_markdown("# Title\n\nBody text.")
        assert "Title" in result
        assert "#" not in result
        assert "Body text." in result

    def test_strips_fenced_code_blocks(self):
        md = "Before.\n\n```python\nprint('hi')\n```\n\nAfter."
        result = strip_markdown(md)
        assert "print" not in result
        assert "Before." in result
        assert "After." in result

    def test_preserves_inline_code_content(self):
        assert "foo" in strip_markdown("Use `foo` here.")
        assert "`" not in strip_markdown("Use `foo` here.")

    def test_strips_images(self):
        result = strip_markdown("See ![alt](img.png) here.")
        assert "alt" not in result
        assert "img.png" not in result

    def test_converts_links_to_text(self):
        result = strip_markdown("Click [here](https://example.com).")
        assert "here" in result
        assert "https://example.com" not in result
        assert "[" not in result

    def test_strips_bold_and_italic(self):
        result = strip_markdown("This is **bold** and *italic*.")
        assert "bold" in result
        assert "italic" in result
        assert "*" not in result

    def test_strips_edge_of_word_underscore_emphasis(self):
        result = strip_markdown("This is _italic_ and __bold__ text.")
        assert "italic" in result
        assert "bold" in result
        assert "_" not in result

    def test_preserves_intra_word_underscores(self):
        # Identifiers like PRAY_AND_PAY / snake_case must not be mangled (#106).
        assert strip_markdown("The PRAY_AND_PAY constant") == (
            "The PRAY_AND_PAY constant"
        )
        assert "snake_case_name" in strip_markdown("a snake_case_name field")

    def test_strips_strikethrough(self):
        result = strip_markdown("This is ~~deleted~~ text.")
        assert "deleted" in result
        assert "~~" not in result

    def test_strips_html_tags(self):
        result = strip_markdown("Hello <strong>world</strong>.")
        assert "world" in result
        assert "<strong>" not in result

    def test_strips_horizontal_rules(self):
        result = strip_markdown("Above\n\n---\n\nBelow")
        assert "---" not in result
        assert "Above" in result

    def test_strips_blockquotes(self):
        result = strip_markdown("> Quoted\n\nNormal")
        assert ">" not in result
        assert "Quoted" in result

    def test_strips_unordered_list_markers(self):
        result = strip_markdown("- Item one\n- Item two")
        assert "Item one" in result
        assert "- " not in result

    def test_strips_ordered_list_markers(self):
        result = strip_markdown("1. First\n2. Second")
        assert "First" in result
        assert "1." not in result

    def test_collapses_whitespace(self):
        result = strip_markdown("Hello   \n\n  world")
        assert result == "Hello world"


class TestRenderMarkdownAutolink:
    """Bare URLs should be auto-linked in rendered output."""

    def test_bare_url_becomes_link(self):
        html = render_markdown("Visit https://example.com today.")
        assert 'href="https://example.com"' in html
        assert ">https://example.com</a>" in html

    def test_url_inside_markdown_link_not_doubled(self):
        html = render_markdown("[Example](https://example.com)")
        assert html.count("https://example.com") == 1

    def test_bare_http_url(self):
        html = render_markdown("See http://example.com for info.")
        assert 'href="http://example.com"' in html


class TestRenderMarkdownEmphasis:
    """Underscores in the middle of words must not become emphasis (#106)."""

    def test_mid_word_underscores_not_emphasized(self):
        html = render_markdown("The PRAY_AND_PAY constant is fixed.")
        assert "PRAY_AND_PAY" in html
        assert "<em>" not in html

    def test_snake_case_preserved(self):
        html = render_markdown("Set the snake_case_name field.")
        assert "snake_case_name" in html
        assert "<em>" not in html

    def test_edge_of_word_underscore_still_italic(self):
        html = render_markdown("This is _really_ important.")
        assert "<em>really</em>" in html

    def test_double_underscore_bold(self):
        # markdown2 2.5.4's middle-word-em extra broke __bold__ (#679);
        # 2.5.5 restored it.
        html = render_markdown("This is __very__ important.")
        assert "<strong>very</strong>" in html

    def test_star_emphasis_unaffected(self):
        html = render_markdown("Use *stars* and **double stars**.")
        assert "<em>stars</em>" in html
        assert "<strong>double stars</strong>" in html

    def test_two_bold_spans_in_one_paragraph(self):
        """Regression: markdown2 2.5.4's middle-word-em regex paired the
        first ** opener with the last closer, turning everything between
        two bold spans into stray <em>/<strong> soup with visible
        asterisks. Fixed upstream in 2.5.5."""
        html = render_markdown(
            "allow **5** docket alerts for free, and a bonus of **10**."
        )
        assert "<strong>5</strong>" in html
        assert "<strong>10</strong>" in html
        assert "<em>" not in html
        assert "*" not in html


class TestExtractSlugsFromInternalUrls:
    """extract_slugs_from_internal_urls should find page slugs in content."""

    @patch("wiki.lib.markdown.settings")
    def test_relative_path(self, mock_settings):
        mock_settings.BASE_URL = "https://wiki.free.law"
        url = reverse("resolve_path", kwargs={"path": "help/my-page"})
        slugs = extract_slugs_from_internal_urls(f"See {url} for info")
        assert "my-page" in slugs

    @patch("wiki.lib.markdown.settings")
    def test_full_url_matching_domain(self, mock_settings):
        mock_settings.BASE_URL = "https://wiki.free.law"
        url = reverse("resolve_path", kwargs={"path": "help/my-page"})
        content = f"Link: https://wiki.free.law{url}"
        slugs = extract_slugs_from_internal_urls(content)
        assert "my-page" in slugs

    @patch("wiki.lib.markdown.settings")
    def test_full_url_different_domain_ignored(self, mock_settings):
        mock_settings.BASE_URL = "https://wiki.free.law"
        url = reverse("resolve_path", kwargs={"path": "help/my-page"})
        content = f"Link: https://other.com{url}"
        slugs = extract_slugs_from_internal_urls(content)
        assert len(slugs) == 0

    @patch("wiki.lib.markdown.settings")
    def test_markdown_link_with_relative_path(self, mock_settings):
        mock_settings.BASE_URL = "https://wiki.free.law"
        url = reverse("resolve_path", kwargs={"path": "help/my-page"})
        content = f"[My Page]({url})"
        slugs = extract_slugs_from_internal_urls(content)
        assert "my-page" in slugs

    @patch("wiki.lib.markdown.settings")
    def test_markdown_link_with_full_url(self, mock_settings):
        mock_settings.BASE_URL = "https://wiki.free.law"
        url = reverse("resolve_path", kwargs={"path": "help/my-page"})
        content = f"[My Page](https://wiki.free.law{url})"
        slugs = extract_slugs_from_internal_urls(content)
        assert "my-page" in slugs

    @patch("wiki.lib.markdown.settings")
    def test_action_urls_ignored(self, mock_settings):
        mock_settings.BASE_URL = "https://wiki.free.law"
        url = reverse("page_edit", kwargs={"path": "help/my-page"})
        content = f"Edit at {url}"
        slugs = extract_slugs_from_internal_urls(content)
        assert len(slugs) == 0

    @patch("wiki.lib.markdown.settings")
    def test_root_level_page(self, mock_settings):
        mock_settings.BASE_URL = "https://wiki.free.law"
        url = reverse("resolve_path", kwargs={"path": "my-page"})
        content = f"See {url} for details"
        slugs = extract_slugs_from_internal_urls(content)
        assert "my-page" in slugs


class TestInternalUrlsToWikiLinks:
    """internal_urls_to_wiki_links rewrites pasted page URLs to #dir/slug."""

    BASE = "https://wiki.free.law"

    @pytest.fixture(autouse=True)
    def _base_url(self, settings):
        settings.BASE_URL = self.BASE

    def test_markdown_link_with_full_url(self, page_in_directory):
        url = f"{self.BASE}{page_in_directory.get_absolute_url()}"
        content = f"you can find help at [Standards]({url})."
        assert internal_urls_to_wiki_links(content) == (
            "you can find help at [Standards](#engineering/coding-standards)."
        )

    def test_markdown_link_with_relative_path(self, page_in_directory):
        content = f"See [Standards]({page_in_directory.get_absolute_url()})"
        assert internal_urls_to_wiki_links(content) == (
            "See [Standards](#engineering/coding-standards)"
        )

    def test_root_level_page(self, page):
        content = f"Start at [here]({self.BASE}{page.get_absolute_url()})"
        assert internal_urls_to_wiki_links(content) == (
            "Start at [here](#getting-started)"
        )

    def test_nested_directory_page(self, page_in_nested_directory):
        url = f"{self.BASE}{page_in_nested_directory.get_absolute_url()}"
        assert internal_urls_to_wiki_links(f"[CI]({url})") == (
            "[CI](#engineering/devops/ci-pipeline)"
        )

    def test_bare_url_in_prose_keeps_trailing_punctuation(
        self, page_in_directory
    ):
        url = f"{self.BASE}{page_in_directory.get_absolute_url()}"
        content = f"Read {url}, then {url}."
        assert internal_urls_to_wiki_links(content) == (
            "Read #engineering/coding-standards, "
            "then #engineering/coding-standards."
        )

    def test_trailing_slash_and_http_scheme(self, page_in_directory):
        url = f"http://wiki.free.law{page_in_directory.get_absolute_url()}/"
        assert internal_urls_to_wiki_links(f"[x]({url})") == (
            "[x](#engineering/coding-standards)"
        )

    def test_fragment_preserved(self, page_in_directory):
        url = f"{self.BASE}{page_in_directory.get_absolute_url()}#setup"
        assert internal_urls_to_wiki_links(f"[x]({url})") == (
            "[x](#engineering/coding-standards#setup)"
        )

    def test_reference_style_definition(self, page_in_directory):
        url = f"{self.BASE}{page_in_directory.get_absolute_url()}"
        content = f"See [the standards][std].\n\n[std]: {url}\n"
        assert internal_urls_to_wiki_links(content) == (
            "See [the standards][std].\n\n"
            "[std]: #engineering/coding-standards\n"
        )

    def test_rewritten_link_resolves_like_the_original(
        self, page_in_directory
    ):
        """The rewrite must land on syntax resolve_wiki_links understands."""
        url = f"{self.BASE}{page_in_directory.get_absolute_url()}#setup"
        rewritten = internal_urls_to_wiki_links(f"[Standards]({url})")
        assert resolve_wiki_links(rewritten) == (
            f"[Standards]({page_in_directory.get_absolute_url()}#setup)"
        )

    def test_redirected_url_rewritten_to_current_path(
        self, page_in_directory, sub_directory
    ):
        """A URL that only works via SlugRedirect points at the new slug."""
        SlugRedirect.objects.create(
            directory=sub_directory,
            old_slug="old-standards",
            page=page_in_directory,
        )
        url = f"{self.BASE}/c/engineering/old-standards"
        assert internal_urls_to_wiki_links(f"[x]({url})") == (
            "[x](#engineering/coding-standards)"
        )

    def test_url_at_start_of_content(self, page_in_directory):
        """A leading URL has nothing before it — including no ``](``.

        The content deliberately ends in ``](`` so a title check that
        indexes from the end of the string instead of the start of the
        match would misfire.
        """
        url = f"{self.BASE}{page_in_directory.get_absolute_url()}"
        content = f"{url} comes first, then [see]("
        assert internal_urls_to_wiki_links(content) == (
            "#engineering/coding-standards comes first, then [see]("
        )

    def test_bare_url_before_parenthetical_still_rewritten(
        self, page_in_directory
    ):
        """Only link targets carry titles; prose punctuation isn't one."""
        url = f"{self.BASE}{page_in_directory.get_absolute_url()}"
        content = f'Read {url} (it is short) and {url} "quoted".'
        assert internal_urls_to_wiki_links(content) == (
            "Read #engineering/coding-standards (it is short) and "
            '#engineering/coding-standards "quoted".'
        )

    def test_repeated_url_resolved_once(
        self, page_in_directory, django_assert_num_queries
    ):
        url = f"{self.BASE}{page_in_directory.get_absolute_url()}"
        content = f"[a]({url}) [b]({url}) {url}"
        with django_assert_num_queries(1):
            assert internal_urls_to_wiki_links(content) == (
                "[a](#engineering/coding-standards) "
                "[b](#engineering/coding-standards) "
                "#engineering/coding-standards"
            )

    def test_multiple_urls_in_one_document(self, page, page_in_directory):
        content = (
            f"[A]({self.BASE}{page.get_absolute_url()}) and "
            f"[B]({page_in_directory.get_absolute_url()})"
        )
        assert internal_urls_to_wiki_links(content) == (
            "[A](#getting-started) and [B](#engineering/coding-standards)"
        )

    # ── Left alone ──────────────────────────────────────────────────

    def test_no_internal_urls_returns_same_object(self, db):
        content = "Plain text with [a link](https://example.com/x)."
        assert internal_urls_to_wiki_links(content) is content

    def test_other_domain_untouched(self, page_in_directory):
        content = (
            f"[x](https://other.org{page_in_directory.get_absolute_url()})"
        )
        assert internal_urls_to_wiki_links(content) == content

    def test_unknown_page_untouched(self, db):
        content = f"[x]({self.BASE}/c/engineering/no-such-page)"
        assert internal_urls_to_wiki_links(content) == content

    def test_directory_url_untouched(self, page_in_directory, sub_directory):
        content = f"[dir]({self.BASE}{sub_directory.get_absolute_url()})"
        assert internal_urls_to_wiki_links(content) == content

    def test_action_url_untouched(self, page_in_directory):
        url = reverse(
            "page_edit", kwargs={"path": page_in_directory.content_path}
        )
        content = f"[edit it]({self.BASE}{url})"
        assert internal_urls_to_wiki_links(content) == content

    def test_raw_markdown_export_untouched(self, page_in_directory):
        content = f"[md]({self.BASE}{page_in_directory.get_absolute_url()}.md)"
        assert internal_urls_to_wiki_links(content) == content

    def test_query_string_untouched(self, page_in_directory):
        url = f"{self.BASE}{page_in_directory.get_absolute_url()}?rev=3"
        content = f"[x]({url})"
        assert internal_urls_to_wiki_links(content) == content

    def test_non_slug_fragment_untouched(self, page_in_directory):
        url = f"{self.BASE}{page_in_directory.get_absolute_url()}#Step_1"
        content = f"[x]({url})"
        assert internal_urls_to_wiki_links(content) == content

    def test_link_title_untouched(self, page_in_directory):
        url = f"{self.BASE}{page_in_directory.get_absolute_url()}"
        content = f'[x]({url} "Coding Standards")'
        assert internal_urls_to_wiki_links(content) == content

    def test_reference_definition_with_title_untouched(
        self, page_in_directory
    ):
        """``[ref]: url "title"`` has no wiki-link spelling either."""
        url = f"{self.BASE}{page_in_directory.get_absolute_url()}"
        for content in (
            f'[std]: {url} "Coding Standards"',
            f"  [std]: {url} 'Coding Standards'",
            f"See [it][std].\n\n[std]: {url}\t(Coding Standards)\n",
        ):
            assert internal_urls_to_wiki_links(content) == content

    def test_redirect_to_deleted_page_untouched(
        self, user, page_in_directory, sub_directory
    ):
        """A page renamed and then soft-deleted is still gone."""
        SlugRedirect.objects.create(
            directory=sub_directory,
            old_slug="old-standards",
            page=page_in_directory,
        )
        page_in_directory.soft_delete(user)
        content = f"[x]({self.BASE}/c/engineering/old-standards)"
        assert internal_urls_to_wiki_links(content) == content

    def test_html_href_untouched(self, page_in_directory):
        url = f"{self.BASE}{page_in_directory.get_absolute_url()}"
        content = f'<a href="{url}">x</a>'
        assert internal_urls_to_wiki_links(content) == content

    def test_angle_bracket_autolink_untouched(self, page_in_directory):
        url = f"{self.BASE}{page_in_directory.get_absolute_url()}"
        content = f"<{url}>"
        assert internal_urls_to_wiki_links(content) == content

    def test_code_regions_untouched(self, page_in_directory):
        url = f"{self.BASE}{page_in_directory.get_absolute_url()}"
        content = (
            f"Inline `{url}` stays.\n\n```\n[x]({url})\n```\n\n[y]({url})"
        )
        assert internal_urls_to_wiki_links(content) == (
            f"Inline `{url}` stays.\n\n```\n[x]({url})\n```\n\n"
            "[y](#engineering/coding-standards)"
        )

    def test_deleted_page_untouched(self, user, page_in_directory):
        page_in_directory.soft_delete(user)
        content = f"[x]({self.BASE}{page_in_directory.get_absolute_url()})"
        assert internal_urls_to_wiki_links(content) == content

    def test_empty_content(self, db):
        assert internal_urls_to_wiki_links("") == ""


class TestExtractAllWikiSlugs:
    """extract_all_wiki_slugs should find slugs from all wiki link syntaxes."""

    def test_standalone_hash_slug(self):
        assert "my-page" in extract_all_wiki_slugs("See #my-page for info")

    def test_markdown_link_with_hash_slug(self):
        assert "my-page" in extract_all_wiki_slugs(
            "See [my page](#my-page) for info"
        )

    def test_reference_link_with_hash_slug(self):
        slugs = extract_all_wiki_slugs("[ref]: #my-page")
        assert "my-page" in slugs

    def test_all_patterns_combined(self):
        content = (
            "See #standalone-page and [linked](#linked-page).\n\n"
            "[ref]: #ref-page"
        )
        slugs = extract_all_wiki_slugs(content)
        assert slugs == {"standalone-page", "linked-page", "ref-page"}

    def test_no_slugs(self):
        assert extract_all_wiki_slugs("No wiki links here.") == set()


class TestWikiLinkRegexes:
    """Test that wiki link regexes match the correct patterns."""

    def test_standalone_not_matched_in_parens(self):
        """WIKI_LINK_RE should not match #slug inside parentheses."""
        assert list(WIKI_LINK_RE.finditer("(#some-slug)")) == []

    def test_standalone_matched_normally(self):
        matches = [
            m.group("slug")
            for m in WIKI_LINK_RE.finditer("See #some-slug here")
        ]
        assert matches == ["some-slug"]

    def test_standalone_captures_fragment(self):
        m = WIKI_LINK_RE.search("See #some-slug#intro here")
        assert m is not None
        assert m.group("dir") is None
        assert m.group("slug") == "some-slug"
        assert m.group("fragment") == "intro"

    def test_standalone_without_fragment(self):
        m = WIKI_LINK_RE.search("See #some-slug here")
        assert m is not None
        assert m.group("slug") == "some-slug"
        assert m.group("fragment") is None

    def test_standalone_captures_qualified_path(self):
        m = WIKI_LINK_RE.search("See #hr/onboarding here")
        assert m is not None
        assert m.group("dir") == "hr"
        assert m.group("slug") == "onboarding"

    def test_standalone_captures_nested_qualified_path(self):
        m = WIKI_LINK_RE.search("See #hr/docs/ci#setup here")
        assert m is not None
        assert m.group("dir") == "hr/docs"
        assert m.group("slug") == "ci"
        assert m.group("fragment") == "setup"

    def test_md_link_captures_fragment(self):
        m = _MD_LINK_WIKI_RE.search("[click](#my-page#section-one)")
        assert m is not None
        assert m.group("slug") == "my-page"
        assert m.group("fragment") == "section-one"

    def test_md_link_captures_qualified_path(self):
        m = _MD_LINK_WIKI_RE.search("[click](#hr/onboarding)")
        assert m is not None
        assert m.group("dir") == "hr"
        assert m.group("slug") == "onboarding"

    def test_ref_link_captures_fragment(self):
        m = _REF_LINK_WIKI_RE.search("[ref]: #my-page#section-one")
        assert m is not None
        assert m.group("slug") == "my-page"
        assert m.group("fragment") == "section-one"

    def test_ref_link_captures_qualified_path(self):
        m = _REF_LINK_WIKI_RE.search("[ref]: #hr/onboarding")
        assert m is not None
        assert m.group("dir") == "hr"
        assert m.group("slug") == "onboarding"

    def test_standalone_not_matched_after_slash(self):
        """WIKI_LINK_RE should not match #slug after / (URL fragments)."""
        assert (
            list(WIKI_LINK_RE.finditer("https://example.com/page/#section"))
            == []
        )
        assert (
            list(WIKI_LINK_RE.finditer("https://example.com/page/#a-b")) == []
        )

    def test_md_link_regex_matches(self):
        m = _MD_LINK_WIKI_RE.search("[click here](#my-page)")
        assert m is not None
        assert m.group("text") == "click here"
        assert m.group("slug") == "my-page"

    def test_md_link_regex_no_match_for_url(self):
        assert _MD_LINK_WIKI_RE.search("[text](https://example.com)") is None

    def test_ref_link_regex_matches(self):
        m = _REF_LINK_WIKI_RE.search("[ref]: #my-page")
        assert m is not None
        assert m.group("slug") == "my-page"

    def test_ref_link_regex_no_match_for_url(self):
        assert _REF_LINK_WIKI_RE.search("[ref]: https://example.com") is None

    def test_standalone_skips_ref_definition_line(self):
        """Standalone replacement must not mangle #slug inside [ref]: #slug."""
        content = "[food]: #nonexistent-slug"
        # The standalone regex matches #nonexistent-slug ...
        assert WIKI_LINK_RE.search(content) is not None
        # ... but the line is a reference definition, so resolve_wiki_links
        # should leave it alone (tested in TestRefLinkUnknownSlug below).


@pytest.mark.django_db
class TestRefLinkUnknownSlug:
    """Reference-style links with unknown slugs must not be mangled."""

    def test_unknown_ref_slug_not_turned_into_red_span(self):
        """[ref]: #unknown should stay as-is, not become a red span URL."""
        md = "[click here][food]\n\n[food]: #nonexistent-slug"
        html = render_markdown(md)
        # The red span HTML should NOT appear inside an href
        assert "text-red-500" not in html or 'href="' not in html
        # The link text should still appear
        assert "click here" in html

    def test_standalone_slug_still_gets_red_link(self):
        """Standalone #unknown on a normal line should still get red styling."""
        md = "See #nonexistent-slug for details.\n\n[food]: #nonexistent-slug"
        html = render_markdown(md)
        assert "text-red-500" in html
        assert "Page not found" in html

    def test_url_anchor_in_ref_link_not_mangled(self):
        """URL fragment in a reference link must not be treated as wiki slug."""
        md = "[my button][j]{button}\n\n[j]: https://example.com/page/#section-two"
        html = render_markdown(md)
        assert "text-red-500" not in html
        assert 'href="https://example.com/page/#section-two"' in html


@pytest.mark.django_db
class TestWikiLinkFragments:
    """Wiki links may carry a #fragment anchor that must survive resolution."""

    def test_standalone_fragment_appended_to_url(self, page):
        html = render_markdown(f"See #{page.slug}#section-two here")
        assert f"{page.get_absolute_url()}#section-two" in html

    def test_md_link_fragment_appended_to_url(self, page):
        md = f"[click](#{page.slug}#heading-three)"
        html = render_markdown(md)
        assert f"{page.get_absolute_url()}#heading-three" in html

    def test_ref_link_fragment_appended_to_url(self, page):
        md = f"[click][r]\n\n[r]: #{page.slug}#heading-four"
        html = render_markdown(md)
        assert f"{page.get_absolute_url()}#heading-four" in html

    def test_unknown_slug_with_fragment_renders_red_with_fragment(self):
        html = render_markdown("See #nonexistent#section here")
        assert "text-red-500" in html
        assert "#nonexistent#section" in html

    @patch("wiki.lib.markdown.settings")
    def test_internal_url_fragment_stripped_for_slug_extraction(
        self, mock_settings
    ):
        mock_settings.BASE_URL = "https://wiki.free.law"
        url = reverse("resolve_path", kwargs={"path": "help/my-page"})
        slugs = extract_slugs_from_internal_urls(f"See {url}#anchor here")
        assert "my-page" in slugs
        assert "my-page#anchor" not in slugs


@pytest.mark.django_db
class TestResolveWikiLinksWithoutMarkingMissing:
    """With ``mark_missing=False`` an unresolved link stays as written, for
    readers that don't render HTML, such as the JSON API."""

    def test_missing_and_hidden_pages_stay_as_written(self, user, page):
        hidden = Page.objects.create(
            title="Payroll Secrets",
            slug="payroll",
            content="x",
            owner=user,
            created_by=user,
            updated_by=user,
            visibility=Page.Visibility.PRIVATE,
        )
        md = f"See #{page.slug}, #nonexistent and #{hidden.slug}."
        result = resolve_wiki_links(
            md, viewer=AnonymousUser(), mark_missing=False
        )
        assert result == (
            f"See [{page.title}]({page.get_absolute_url()}), "
            f"#nonexistent and #{hidden.slug}."
        )
        # The page's owner gets the link.
        assert hidden.title in resolve_wiki_links(
            md, viewer=user, mark_missing=False
        )


@pytest.mark.django_db
class TestWikiLinkCodeBlockSkipping:
    """Wiki link syntax inside code blocks must not be rewritten."""

    def test_fenced_code_block_not_resolved(self, page):
        md = f"Example:\n\n```\nUse #{page.slug} for links\n```\n"
        html = render_markdown(md)
        # The slug inside the code block should render literally
        assert f"#{page.slug}" in html
        # It should NOT be rewritten into a link to the page URL
        assert page.get_absolute_url() not in html

    def test_inline_backticks_not_resolved(self, page):
        md = f"Write `#{page.slug}` to create a wiki link."
        html = render_markdown(md)
        assert f"#{page.slug}" in html
        assert page.get_absolute_url() not in html

    def test_fenced_code_not_extracted(self):
        md = "```\nSee #some-slug here\n```\n"
        assert extract_all_wiki_slugs(md) == set()

    def test_inline_backticks_not_extracted(self):
        md = "Use `#some-slug` inline."
        assert extract_all_wiki_slugs(md) == set()

    def test_wiki_slugs_outside_code_still_extracted(self):
        md = (
            "Use `#fake-slug` inline and ```\n#another-fake\n``` "
            "but #real-slug works."
        )
        assert extract_all_wiki_slugs(md) == {"real-slug"}

    @patch("wiki.lib.markdown.settings")
    def test_internal_url_in_code_block_not_extracted(self, mock_settings):
        mock_settings.BASE_URL = "https://wiki.free.law"
        url = reverse("resolve_path", kwargs={"path": "help/my-page"})
        md = f"```\nSee {url} here\n```\n"
        assert extract_slugs_from_internal_urls(md) == set()


class TestConvertAlerts:
    """GitHub-style alert blockquotes should be converted to styled divs."""

    def test_note_alert(self):
        html = "<blockquote>\n<p>[!NOTE]<br />\nThis is a note.</p>\n</blockquote>"
        result = _convert_alerts(html)
        assert 'class="markdown-alert markdown-alert-note"' in result
        assert 'class="markdown-alert-title"' in result
        assert ">Note<" in result
        assert "This is a note." in result
        assert "<blockquote>" not in result

    def test_tip_alert(self):
        html = (
            "<blockquote>\n<p>[!TIP]<br />\nHelpful advice.</p>\n</blockquote>"
        )
        result = _convert_alerts(html)
        assert "markdown-alert-tip" in result
        assert ">Tip<" in result

    def test_important_alert(self):
        html = (
            "<blockquote>\n<p>[!IMPORTANT]<br />\nKey info.</p>\n</blockquote>"
        )
        result = _convert_alerts(html)
        assert "markdown-alert-important" in result
        assert ">Important<" in result

    def test_warning_alert(self):
        html = (
            "<blockquote>\n<p>[!WARNING]<br />\nBe careful.</p>\n</blockquote>"
        )
        result = _convert_alerts(html)
        assert "markdown-alert-warning" in result
        assert ">Warning<" in result

    def test_caution_alert(self):
        html = "<blockquote>\n<p>[!CAUTION]<br />\nDanger zone.</p>\n</blockquote>"
        result = _convert_alerts(html)
        assert "markdown-alert-caution" in result
        assert ">Caution<" in result

    def test_case_insensitive(self):
        html = "<blockquote>\n<p>[!note]<br />\nLowercase.</p>\n</blockquote>"
        result = _convert_alerts(html)
        assert "markdown-alert-note" in result

    def test_regular_blockquote_unchanged(self):
        html = "<blockquote>\n<p>Just a regular quote.</p>\n</blockquote>"
        result = _convert_alerts(html)
        assert "<blockquote>" in result
        assert "markdown-alert" not in result

    def test_multi_paragraph_alert(self):
        html = (
            "<blockquote>\n<p>[!NOTE]<br />\n"
            "First paragraph.</p>\n\n<p>Second paragraph.</p>\n</blockquote>"
        )
        result = _convert_alerts(html)
        assert "markdown-alert-note" in result
        assert "First paragraph." in result
        assert "Second paragraph." in result

    def test_alert_without_br(self):
        """Alert marker without <br> separator should still work."""
        html = "<blockquote>\n<p>[!NOTE]\nContent here.</p>\n</blockquote>"
        result = _convert_alerts(html)
        assert "markdown-alert-note" in result
        assert "Content here." in result


class TestConvertButtonLinks:
    """Links with {button} suffix should be converted to button-styled links."""

    def test_basic_button(self):
        html = '<a href="https://example.com">Click</a>{button}'
        result = _convert_button_links(html)
        assert 'class="btn btn-primary"' in result
        assert "{button}" not in result
        assert ">Click</a>" in result

    def test_button_outline(self):
        html = '<a href="/page">Go</a>{button-outline}'
        result = _convert_button_links(html)
        assert 'class="btn btn-outline"' in result

    def test_button_danger(self):
        html = '<a href="/delete">Delete</a>{button-danger}'
        result = _convert_button_links(html)
        assert 'class="btn btn-danger"' in result

    def test_no_button_suffix_unchanged(self):
        html = '<a href="https://example.com">Click</a>'
        result = _convert_button_links(html)
        assert result == html
        assert "btn" not in result

    def test_button_with_space_before(self):
        html = '<a href="https://example.com">Click</a> {button}'
        result = _convert_button_links(html)
        assert 'class="btn btn-primary"' in result

    def test_preserves_existing_attributes(self):
        html = '<a rel="nofollow" href="/page">Go</a>{button}'
        result = _convert_button_links(html)
        assert 'rel="nofollow"' in result
        assert 'class="btn btn-primary"' in result

    def test_literal_button_text_not_after_link(self):
        html = "<p>Use {button} syntax for buttons.</p>"
        result = _convert_button_links(html)
        assert result == html

    def test_earlier_link_not_swallowed_by_later_button(self):
        """A regular link before a button link must not become the button."""
        linking_url = reverse(
            "resolve_path", kwargs={"path": "help/linking-pages"}
        )
        html = (
            f'<p>see <a href="{linking_url}">Linking Pages</a>).</p>\n'
            '<p><a href="https://example.com">Click</a>{button}</p>'
        )
        result = _convert_button_links(html)
        # The first link must remain untouched (no btn class)
        assert f'<a href="{linking_url}">Linking Pages</a>' in result
        # The second link gets the button class
        assert 'class="btn btn-primary"' in result
        assert ">Click</a>" in result


class TestKbdElement:
    """Test that <kbd> tags survive sanitization."""

    def test_kbd_passes_through(self):
        html = render_markdown("Press <kbd>Ctrl</kbd>+<kbd>S</kbd> to save.")
        assert "<kbd>Ctrl</kbd>" in html
        assert "<kbd>S</kbd>" in html

    def test_nested_kbd(self):
        html = render_markdown("<kbd><kbd>Ctrl</kbd>+<kbd>C</kbd></kbd>")
        assert "<kbd><kbd>Ctrl</kbd>+<kbd>C</kbd></kbd>" in html


class TestAlertEndToEnd:
    """Test alert rendering through the full render_markdown pipeline."""

    def test_note_renders(self):
        md = "> [!NOTE]\n> This is a note about something."
        html = render_markdown(md)
        assert "markdown-alert-note" in html
        assert "Note" in html
        assert "This is a note about something." in html

    def test_mixed_content(self):
        md = "Some text.\n\n> [!WARNING]\n> Be careful here.\n\nMore text."
        html = render_markdown(md)
        assert "markdown-alert-warning" in html
        assert "Some text." in html
        assert "More text." in html


class TestButtonEndToEnd:
    """Test button link rendering through the full render_markdown pipeline."""

    def test_button_renders(self):
        md = "[Click here](https://example.com){button}"
        html = render_markdown(md)
        assert 'class="btn btn-primary"' in html
        assert 'href="https://example.com"' in html

    def test_button_outline_renders(self):
        md = "[Secondary](https://example.com){button-outline}"
        html = render_markdown(md)
        assert 'class="btn btn-outline"' in html


class TestStripMarkdownAlerts:
    """strip_markdown should remove alert markers."""

    def test_strips_note_marker(self):
        result = strip_markdown("> [!NOTE]\n> Important info here.")
        assert "[!NOTE]" not in result
        assert "Important info here." in result

    def test_strips_warning_marker(self):
        result = strip_markdown("> [!WARNING]\n> Be careful.")
        assert "[!WARNING]" not in result
        assert "Be careful." in result


class TestStripMarkdownButtons:
    """strip_markdown should remove {button} suffixes."""

    def test_strips_button(self):
        result = strip_markdown("[Click](https://example.com){button}")
        assert "{button}" not in result
        assert "Click" in result

    def test_strips_button_outline(self):
        result = strip_markdown("[Go](/page){button-outline}")
        assert "{button-outline}" not in result
        assert "Go" in result

    def test_strips_button_danger(self):
        result = strip_markdown("[Delete](/x){button-danger}")
        assert "{button-danger}" not in result


class TestStripMarkdownTabs:
    def test_strips_top_level_tabs(self):
        result = strip_markdown("{% tabs %}\n# Mac\nUse brew.\n{% endtabs %}")
        assert result == "Mac Use brew."

    def test_strips_tabs_indented_in_list(self):
        result = strip_markdown(
            "1. First\n\n    {% tabs %}\n    # macOS\n    Use brew.\n"
            "    {% endtabs %}\n\n2. Second"
        )
        assert result == "First macOS Use brew. Second"

    def test_strips_tabs_with_crlf_line_endings(self):
        result = strip_markdown(
            "{% tabs %}\r\n# Mac\r\nUse brew.\r\n{% endtabs %}\r\n"
        )
        assert result == "Mac Use brew."


class TestConvertTabHeadings:
    """H1 lines inside {% tabs %} regions become {% tab %} markers."""

    def test_h1_inside_tabs_rewritten(self):
        md = "{% tabs %}\n# One\nBody.\n{% endtabs %}"
        out = _convert_tab_headings(md)
        assert "{% tab One %}" in out
        assert "# One" not in out

    def test_h1_outside_tabs_untouched(self):
        md = "# Title\n\n{% tabs %}\n# One\n{% endtabs %}"
        out = _convert_tab_headings(md)
        assert out.startswith("# Title")
        assert "{% tab One %}" in out

    def test_h1_inside_fence_untouched(self):
        md = "{% tabs %}\n# One\n```\n# comment\n```\n{% endtabs %}"
        out = _convert_tab_headings(md)
        assert "{% tab One %}" in out
        assert "# comment" in out
        assert "{% tab comment %}" not in out

    def test_h2_not_a_tab(self):
        md = "{% tabs %}\n# One\n## Sub\n{% endtabs %}"
        out = _convert_tab_headings(md)
        assert "## Sub" in out

    def test_closing_hashes_stripped(self):
        md = "{% tabs %}\n# One #\nBody\n{% endtabs %}"
        assert "{% tab One %}" in _convert_tab_headings(md)

    def test_markers_inside_fence_ignored(self):
        md = "```\n{% tabs %}\n# Not a tab\n{% endtabs %}\n```"
        assert _convert_tab_headings(md) == md

    def test_no_markers_fast_path(self):
        md = "# Plain page\n\nNo tabs here."
        assert _convert_tab_headings(md) == md

    def test_unclosed_region_leaves_headings_untouched(self):
        """An unclosed {% tabs %} must not consume headings for the
        rest of the document."""
        md = "{% tabs %}\n# One\nBody.\n\n# Later Heading\nMore text."
        assert _convert_tab_headings(md) == md

    def test_nested_fence_inside_tab_untouched(self):
        """A ```` fence wrapping a literal ``` example stays one fence:
        the scanner must not desync on the inner delimiters and misread
        a code comment as a tab heading."""
        md = (
            "{% tabs %}\n"
            "# One\n"
            "````markdown\n"
            "```python\n"
            "# a comment, not a tab\n"
            "x = 1\n"
            "```\n"
            "````\n"
            "{% endtabs %}"
        )
        out = _convert_tab_headings(md)
        assert "# a comment, not a tab" in out
        assert "{% tab a comment, not a tab %}" not in out

    def test_heading_after_closed_region_untouched(self):
        md = "{% tabs %}\n# One\n{% endtabs %}\n# After"
        out = _convert_tab_headings(md)
        assert "{% tab One %}" in out
        assert out.rstrip().endswith("# After")

    def test_indented_region_keeps_indent(self):
        """A group indented under a list item: headings match relative
        to the {% tabs %} line, and markers keep its indentation so they
        stay inside the list item."""
        md = "1. Item\n\n    {% tabs %}\n    # One\n    Body.\n    {% endtabs %}"
        out = _convert_tab_headings(md)
        assert "    {% tab One %}" in out
        assert "# One" not in out

    def test_slightly_indented_marker_with_flush_headings(self):
        """Up to 3 columns of indentation is still top level, for the
        markers as for the headings — they needn't line up."""
        md = "  {% tabs %}\n# One\nBody.\n{% endtabs %}"
        assert "{% tab One %}" in _convert_tab_headings(md)

    def test_indented_code_block_untouched(self):
        """4+ columns outside a list item is an indented code block,
        e.g. a syntax example, and must stay literal."""
        md = "Example:\n\n    {% tabs %}\n    # One\n    Body.\n    {% endtabs %}"
        assert _convert_tab_headings(md) == md

    def test_outdented_endtabs_does_not_pair(self):
        """An {% endtabs %} outdented out of the list item must not close
        a {% tabs %} inside it."""
        md = "1. Item\n\n    {% tabs %}\n    # One\n    Body.\n{% endtabs %}"
        assert _convert_tab_headings(md) == md

    def test_indented_fence_comment_untouched(self):
        md = (
            "   {% tabs %}\n"
            "   # One\n"
            "   ```bash\n"
            "   # comment\n"
            "   ```\n"
            "   {% endtabs %}"
        )
        out = _convert_tab_headings(md)
        assert "   {% tab One %}" in out
        assert "   # comment" in out

    def test_group_after_continuation_paragraph(self):
        """An indented continuation paragraph between the item and the
        group doesn't hide the list item."""
        md = (
            "1. Item\n\n   More detail.\n\n"
            "    {% tabs %}\n    # One\n    Body.\n    {% endtabs %}"
        )
        assert "    {% tab One %}" in _convert_tab_headings(md)

    def test_code_block_inside_list_item_untouched(self):
        """8 columns under a top-level item is a code block in that item:
        a syntax example that must stay literal."""
        md = (
            "1. Item\n\n"
            "        {% tabs %}\n        # One\n        Body.\n"
            "        {% endtabs %}"
        )
        assert _convert_tab_headings(md) == md

    def test_group_spanning_list_items_does_not_pair(self):
        """A group opened in one item can't close in the next: the panels
        would wrap the </li><li> between them."""
        md = (
            "1. A\n\n    {% tabs %}\n    # One\n    Body.\n\n"
            "2. B\n\n    {% endtabs %}"
        )
        assert _convert_tab_headings(md) == md

    def test_body_shallower_than_markers_stays_in_item(self):
        """Body lines needn't line up with the markers: shallower than
        the markers but still inside the list item is fine."""
        md = (
            "1. Item\n\n"
            "     {% tabs %}\n     # One\n    Body.\n     {% endtabs %}\n\n"
            "2. Next"
        )
        assert "     {% tab One %}" in _convert_tab_headings(md)

    def test_tab_and_space_indentation_equivalent(self):
        """Unsaved content (proposal review) can still hold tabs: a tab
        and four spaces are the same indentation."""
        md = "1. Item\n\n    {% tabs %}\n\t# One\n\tBody.\n\t{% endtabs %}"
        assert "{% tab One %}" in _convert_tab_headings(md)

    def test_long_digit_run_is_fast(self):
        """Regression guard for CodeQL py/polynomial-redos on the list
        marker check."""
        md = (
            "9" * 20000 + "\n"
        ) * 50 + "    {% tabs %}\n    # A\n    {% endtabs %}"
        start = time.monotonic()
        _convert_tab_headings(md)
        assert time.monotonic() - start < 1.0


class TestConvertTabs:
    """{% tabs %} groups with {% tab %} markers become tab containers."""

    ONE = "<p>{% tab One %}</p>\n<p>First body.</p>"
    TWO = "<p>{% tab Two %}</p>\n<p>Second body.</p>"

    def _group(self, inner):
        return f"<p>{{% tabs %}}</p>\n{inner}\n<p>{{% endtabs %}}</p>"

    def test_basic_group(self):
        result = _convert_tabs(self._group(f"{self.ONE}\n{self.TWO}"))
        assert '<div class="content-tabs">' in result
        assert result.count('class="content-tab-panel"') == 2
        assert 'data-label="One"' in result
        assert 'data-label="Two"' in result
        assert "<p>First body.</p>" in result
        assert "{%" not in result

    def test_marker_spacing_variants(self):
        html = (
            "<p>{%tabs%}</p>\n"
            "<p>{%  tab  One  %}</p>\n<p>Body.</p>\n"
            "<p>{%  ENDTABS  %}</p>"
        )
        result = _convert_tabs(html)
        assert '<div class="content-tabs">' in result
        assert 'data-label="One"' in result
        assert "{%" not in result

    def test_single_tab_converts(self):
        result = _convert_tabs(self._group(self.ONE))
        assert '<div class="content-tabs">' in result
        assert result.count('class="content-tab-panel"') == 1

    def test_multiple_groups(self):
        group = self._group(self.ONE)
        result = _convert_tabs(f"{group}\n<p>Between.</p>\n{group}")
        assert result.count('<div class="content-tabs">') == 2
        assert "<p>Between.</p>" in result

    def test_content_before_first_marker_left_untouched(self):
        html = self._group(f"<p>Stray paragraph.</p>\n{self.ONE}")
        assert _convert_tabs(html) == html

    def test_no_markers_left_untouched(self):
        html = self._group("<p>Stray paragraph.</p>")
        assert _convert_tabs(html) == html

    def test_unclosed_marker_left_untouched(self):
        html = f"<p>{{% tabs %}}</p>\n{self.ONE}"
        assert _convert_tabs(html) == html

    def test_empty_group_left_untouched(self):
        html = "<p>{% tabs %}</p>\n<p>{% endtabs %}</p>"
        assert _convert_tabs(html) == html

    def test_empty_label_left_untouched(self):
        html = self._group("<p>{% tab  %}</p>\n<p>Body.</p>")
        assert _convert_tabs(html) == html

    def test_label_quote_escaped(self):
        html = self._group('<p>{% tab Say "hi" %}</p>\n<p>Body.</p>')
        result = _convert_tabs(html)
        assert 'data-label="Say &quot;hi&quot;"' in result

    def test_label_tags_stripped(self):
        html = self._group("<p>{% tab <em>Fancy</em> %}</p>\n<p>Body.</p>")
        result = _convert_tabs(html)
        assert 'data-label="Fancy"' in result

    def test_unclosed_marker_with_many_blocks_is_fast(self):
        """Regression guard against catastrophic regex backtracking.

        An unclosed {% tabs %} followed by many code blocks must fail to
        match in linear time; the pre-tempered-dot regex took exponential
        time on this input (CodeQL alert #10).
        """
        html = "<p>{% tabs %}</p>" + "<pre><code>x</code></pre>" * 40
        start = time.monotonic()
        assert _convert_tabs(html) == html
        assert time.monotonic() - start < 1.0


class TestContentTabsEndToEnd:
    """Test {% tabs %} rendering through the full render_markdown pipeline."""

    def test_tabs_render(self):
        md = (
            "{% tabs %}\n\n"
            "# macOS\n\nInstall with brew.\n\n"
            "# Linux\n\nInstall with apt.\n\n"
            "{% endtabs %}\n"
        )
        html = render_markdown(md)
        assert '<div class="content-tabs">' in html
        assert 'data-label="macOS"' in html
        assert 'data-label="Linux"' in html
        assert "Install with brew." in html
        assert "{% tabs %}" not in html

    def test_mixed_content(self):
        md = (
            "Intro text.\n\n"
            "{% tabs %}\n\n# One\n\nBody.\n\n{% endtabs %}\n\n"
            "Outro text.\n"
        )
        html = render_markdown(md)
        assert '<div class="content-tabs">' in html
        assert "Intro text." in html
        assert "Outro text." in html

    def test_tab_headings_excluded_from_toc(self):
        md = (
            "## Real Section\n\n"
            "{% tabs %}\n\n# TabName\n\nBody.\n\n{% endtabs %}\n"
        )
        html = render_markdown(md)
        assert "Real Section" in html.toc_html
        assert "TabName" not in html.toc_html
        assert "<h1" not in html

    def test_tabs_inside_numbered_list(self):
        """An indented group renders inside its list item without
        breaking the list's numbering."""
        md = (
            "1. First\n"
            "2. Second\n\n"
            "    {% tabs %}\n"
            "    # macOS\n"
            "    Use brew.\n\n"
            "    # Linux\n"
            "    Use apt.\n"
            "    {% endtabs %}\n\n"
            "3. Third\n"
        )
        html = render_markdown(md)
        assert html.count("<ol>") == 1
        assert html.count("<li>") == 3
        assert 'data-label="macOS"' in html
        assert 'data-label="Linux"' in html
        assert "<h1" not in html
        assert "{%" not in html
        tabs_at = html.index('<div class="content-tabs">')
        assert html.index("Second") < tabs_at < html.index("Third")
        assert html.rindex("</div>", 0, html.index("Third")) < html.index(
            "</li>", tabs_at
        )

    def test_indented_code_block_example_stays_literal(self):
        md = "Example:\n\n    {% tabs %}\n    # One\n    Body.\n    {% endtabs %}\n"
        html = render_markdown(md)
        assert "<pre><code>{% tabs %}\n# One\nBody.\n{% endtabs %}" in html
        assert "content-tabs" not in html

    def test_outdented_endtabs_in_list_keeps_html_balanced(self):
        md = "1. Item\n\n    {% tabs %}\n    # One\n    Body.\n{% endtabs %}\n"
        html = render_markdown(md)
        assert "content-tabs" not in html
        assert html.count("<div") == html.count("</div>")

    def test_h2_inside_tab_body_renders(self):
        md = "{% tabs %}\n\n# One\n\n## Inside\n\nBody.\n\n{% endtabs %}\n"
        html = render_markdown(md)
        assert "<h2" in html
        assert 'data-label="One"' in html

    def test_code_fences_inside_tabs(self):
        md = (
            "{% tabs %}\n\n"
            "# Shell\n\n```bash\necho hi\n```\n\n"
            "# Python\n\n```python\nx = 1\n```\n\n"
            "{% endtabs %}\n"
        )
        html = render_markdown(md)
        assert '<div class="content-tabs">' in html
        assert html.count('class="content-tab-panel"') == 2
        assert "language-bash" in html
        assert "language-python" in html

    def test_h1_inside_fence_not_a_tab(self):
        md = "{% tabs %}\n\n# Real\n\n```\n# comment\n```\n\n{% endtabs %}\n"
        html = render_markdown(md)
        assert html.count('class="content-tab-panel"') == 1
        assert "# comment" in html

    def test_content_before_first_heading_left_unconverted(self):
        md = "{% tabs %}\n\nStray text.\n\n# One\n\nBody.\n\n{% endtabs %}\n"
        html = render_markdown(md)
        assert "content-tabs" not in html
        assert "{% tabs %}" in html

    def test_group_without_headings_left_unconverted(self):
        md = "{% tabs %}\n\n```python\nx = 1\n```\n\n{% endtabs %}\n"
        html = render_markdown(md)
        assert "content-tabs" not in html
        assert "{% tabs %}" in html

    def test_markers_inside_fence_left_untouched(self):
        md = "```\n{% tabs %}\n{% endtabs %}\n```\n"
        html = render_markdown(md)
        assert "content-tabs" not in html
        assert "{% tabs %}" in html

    def test_label_with_quote_is_escaped(self):
        md = '{% tabs %}\n\n# Say "hi"\n\nBody.\n\n{% endtabs %}\n'
        html = render_markdown(md)
        assert 'data-label="Say &quot;hi&quot;"' in html

    def test_markdown_in_tab_name_stripped(self):
        md = "{% tabs %}\n\n# **Bold** Name\n\nBody.\n\n{% endtabs %}\n"
        html = render_markdown(md)
        assert 'data-label="Bold Name"' in html

    def test_unclosed_group_leaves_document_intact(self):
        """A {% tabs %} with no {% endtabs %} must leave the rest of the
        document's headings (and their TOC entries) untouched."""
        md = "{% tabs %}\n\n# Section One\n\nBody.\n\n# Section Two\n\nMore.\n"
        html = render_markdown(md)
        assert "{% tab " not in html
        assert "content-tabs" not in html
        assert html.count("<h1") == 2
        assert "Section One" in html.toc_html

    def test_no_blank_lines_around_markers_still_converts(self):
        """Boundary markers are padded during conversion, so a missing
        blank line before {% endtabs %} (or around {% tabs %}) must not
        merge the marker into a neighboring paragraph and leak the
        markers as literal text."""
        md = (
            "Intro.\n{% tabs %}\n"
            "# macOS\nInstall with brew.\n"
            "# Linux\nInstall with apt.\n"
            "{% endtabs %}\nOutro.\n"
        )
        html = render_markdown(md)
        assert '<div class="content-tabs">' in html
        assert html.count('class="content-tab-panel"') == 2
        assert "{%" not in html
        assert "Intro." in html
        assert "Outro." in html


class TestStripMarkdownCodeTabs:
    """strip_markdown should remove {% tabs %} markers."""

    def test_strips_tab_markers(self):
        md = "Before.\n\n{% tabs %}\n\n```python\nx = 1\n```\n\n{% endtabs %}\n\nAfter."
        result = strip_markdown(md)
        assert "{% tabs %}" not in result
        assert "{% endtabs %}" not in result
        assert "Before." in result
        assert "After." in result


class TestAddNofollowToNonPublicLinks:
    """Test _add_nofollow_to_non_public_links adds rel=nofollow correctly."""

    def test_public_page_no_nofollow(self, page):
        """Links to public pages should not get nofollow."""
        html = f'<a href="{page.get_absolute_url()}">link</a>'
        result = _add_nofollow_to_non_public_links(html)
        assert "nofollow" not in result

    def test_private_page_gets_nofollow(self, private_page):
        """Links to private pages should get nofollow."""
        html = f'<a href="{private_page.get_absolute_url()}">link</a>'
        result = _add_nofollow_to_non_public_links(html)
        assert 'rel="nofollow"' in result

    def test_page_in_directory_public(self, page_in_directory):
        """Links to public pages inside directories should not get nofollow."""
        html = f'<a href="{page_in_directory.get_absolute_url()}">link</a>'
        result = _add_nofollow_to_non_public_links(html)
        assert "nofollow" not in result

    def test_page_inheriting_private_gets_nofollow(
        self, private_directory, user
    ):
        """A page inheriting private visibility from its directory gets nofollow."""
        p = Page.objects.create(
            title="Hidden",
            slug="hidden-page",
            content="secret",
            directory=private_directory,
            owner=user,
            created_by=user,
            updated_by=user,
            visibility=Page.Visibility.INHERIT,
        )
        html = f'<a href="{p.get_absolute_url()}">link</a>'
        result = _add_nofollow_to_non_public_links(html)
        assert 'rel="nofollow"' in result

    def test_private_directory_link_gets_nofollow(self, private_directory):
        """Links to private directories should get nofollow."""
        html = f'<a href="{private_directory.get_absolute_url()}">link</a>'
        result = _add_nofollow_to_non_public_links(html)
        assert 'rel="nofollow"' in result

    def test_public_directory_no_nofollow(self, sub_directory):
        """Links to public directories should not get nofollow."""
        html = f'<a href="{sub_directory.get_absolute_url()}">link</a>'
        result = _add_nofollow_to_non_public_links(html)
        assert "nofollow" not in result

    def test_broken_link_gets_nofollow(self, db):
        """Links to non-existent pages/dirs should get nofollow (will 404)."""
        html = '<a href="/c/does-not-exist">link</a>'
        result = _add_nofollow_to_non_public_links(html)
        assert 'rel="nofollow"' in result

    def test_broken_nested_link_gets_nofollow(self, db):
        """Broken links to nested paths should also get nofollow."""
        html = '<a href="/c/some/deep/path/missing">link</a>'
        result = _add_nofollow_to_non_public_links(html)
        assert 'rel="nofollow"' in result

    def test_no_internal_links_returns_unchanged(self):
        """HTML without internal /c/ links should pass through unchanged."""
        html = '<a href="https://example.com">external</a>'
        result = _add_nofollow_to_non_public_links(html)
        assert result == html

    def test_absolute_url_private_page(self, private_page):
        """Absolute URLs (https://...) to private pages should get nofollow."""
        url = f"https://wiki.free.law{private_page.get_absolute_url()}"
        html = f'<a href="{url}">link</a>'
        result = _add_nofollow_to_non_public_links(html)
        assert 'rel="nofollow"' in result

    def test_multiple_links_mixed_visibility(self, page, private_page):
        """Mix of public/private links: only private gets nofollow."""
        html = (
            f'<a href="{page.get_absolute_url()}">public</a> '
            f'<a href="{private_page.get_absolute_url()}">private</a>'
        )
        result = _add_nofollow_to_non_public_links(html)
        assert f'<a href="{page.get_absolute_url()}">' in result
        assert (
            f'<a rel="nofollow" href="{private_page.get_absolute_url()}">'
            in result
        )

    def test_fragment_anchor_not_false_nofollow(self, page):
        """Links with #fragment to public pages should NOT get nofollow."""
        url = f"{page.get_absolute_url()}#some-heading"
        html = f'<a href="{url}">link</a>'
        result = _add_nofollow_to_non_public_links(html)
        assert "nofollow" not in result

    def test_fragment_anchor_private_still_nofollow(self, private_page):
        """Links with #fragment to private pages should still get nofollow."""
        url = f"{private_page.get_absolute_url()}#heading"
        html = f'<a href="{url}">link</a>'
        result = _add_nofollow_to_non_public_links(html)
        assert 'rel="nofollow"' in result


class TestLeadParagraph:
    """Test that <p class="lead"> survives the sanitizer."""

    def test_lead_class_preserved_through_render(self):
        md = '<p class="lead">This is the intro.</p>\n\nBody text.'
        result = render_markdown(md)
        assert '<p class="lead">This is the intro.</p>' in result

    def test_unknown_class_preserved_by_nh3(self):
        md = '<p class="evil">Text.</p>'
        result = render_markdown(md)
        assert "evil" in result

    def test_lead_class_preserved_with_mixed_content(self):
        md = '<p class="lead">Text with <strong>bold</strong> and <em>italic</em>.</p>'
        result = render_markdown(md)
        assert 'class="lead"' in result


class TestDetailsElement:
    def test_basic_details(self):
        html = render_markdown(
            "<details>\n<summary>More</summary>\n\nBody **bold**\n\n</details>"
        )
        assert "<details>" in html
        assert "<summary>More</summary>" in html
        assert "<strong>bold</strong>" in html
        assert "</details>" in html
        assert "<p></p>" not in html
        assert "<p><details" not in html

    def test_github_nested_example_with_heading_summaries(self):
        md = (
            "<details closed>\n"
            "<summary><h2>Screenshots</h2></summary>\n"
            "<details open>\n"
            "<summary><h4>Desktop</h4></summary>\n"
            "\n![shot](https://example.com/a.png)\n\n"
            "</details>\n"
            "</details>\n"
        )
        html = render_markdown(md)
        assert html.count("<details") == 2
        assert html.count("</details>") == 2
        assert "<summary><h2>Screenshots</h2></summary>" in html
        assert "<details open" in html
        assert '<img src="https://example.com/a.png"' in html
        assert "<p></p>" not in html

    def test_summary_headings_stay_out_of_toc(self):
        html = render_markdown(
            "<details>\n<summary><h2>Hidden</h2></summary>\n\nx\n\n</details>"
        )
        assert "Hidden" not in html.toc_html

    def test_details_in_code_fence_stays_literal(self):
        html = render_markdown("```html\n<details>\n</details>\n```")
        assert "&lt;details&gt;" in html
        assert "<details>" not in html

    def test_dangerous_attributes_stripped(self):
        html = render_markdown(
            "<details ontoggle=alert(1) open>\n"
            "<summary onclick=alert(1)>x</summary>\n\nb\n\n</details>"
        )
        assert "ontoggle" not in html
        assert "onclick" not in html
        assert "<details open" in html

    def test_strip_markdown_keeps_summary_text(self):
        text = strip_markdown(
            "<details>\n<summary>Title</summary>\n\nBody\n\n</details>"
        )
        assert text == "Title Body"

    def test_crlf_line_endings(self):
        md = "<details>\r\n<summary>More</summary>\r\n\r\nBody\r\n\r\n</details>\r\n"
        html = render_markdown(md)
        assert "<details>" in html
        assert "<summary>More</summary>" in html
        assert "<p></p>" not in html

    def test_one_line_details_and_summary(self):
        html = render_markdown(
            "<details><summary>Click</summary>\n\nBody\n\n</details>"
        )
        assert "<details><summary>Click</summary>" in html
        assert "<p></p>" not in html

    def test_summary_with_attributes(self):
        html = render_markdown(
            '<details>\n<summary class="x" onclick="alert(1)">Hi</summary>\n\n'
            "Body\n\n</details>"
        )
        assert "<summary>Hi</summary>" in html
        assert "onclick" not in html
        assert "<p></p>" not in html

    def test_details_inside_list_item_keeps_list_intact(self):
        md = (
            "1. Run it\n"
            "   <details>\n"
            "   <summary>Logs</summary>\n\n"
            "   output\n\n"
            "   </details>\n"
            "2. Next step\n"
        )
        html = render_markdown(md)
        assert html.count("<ol") == 1
        assert html.index("<details>") < html.index("Next step")

    def test_unwrap_is_linear_on_long_unclosed_summary_line(self):
        start = time.monotonic()
        _unwrap_details_paragraphs("<p><summary>" * 200_000)
        _isolate_details_lines("<summary>" * 200_000)
        assert time.monotonic() - start < 1
