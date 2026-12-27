"""Browser tests for interactive UI components.

Uses Playwright + Django LiveServer to test JavaScript-dependent behavior
that can't be verified with the Django test client alone.

Run with: pytest wiki/tests_browser.py -v
"""

import os

import pytest

os.environ.setdefault("DJANGO_ALLOW_ASYNC_UNSAFE", "true")
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from wiki.directories.models import Directory
from wiki.pages.models import Page as WikiPage
from wiki.pages.models import PagePermission, PageRevision
from wiki.users.models import UserProfile


@pytest.fixture
def browser_page():
    """A Playwright browser page (avoids conftest 'page' collision)."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        pw_page = browser.new_page()
        yield pw_page
        browser.close()


@pytest.fixture
def browser_user(db):
    """User with a known password for browser login."""
    u = User.objects.create_user(
        username="playwright@free.law",
        email="playwright@free.law",
        password="testpass123",
    )
    UserProfile.objects.create(user=u, display_name="Playwright")
    u.is_staff = True
    u.save()
    return u


@pytest.fixture
def dir_tree(browser_user):
    """Root + child directories with different visibility settings."""
    root = Directory.objects.create(path="", title="Home")
    Directory.objects.create(
        path="staff",
        title="Staff",
        parent=root,
        owner=browser_user,
        created_by=browser_user,
        visibility=Directory.Visibility.INTERNAL,
    )
    Directory.objects.create(
        path="docs",
        title="Docs",
        parent=root,
        owner=browser_user,
        created_by=browser_user,
        visibility=Directory.Visibility.PUBLIC,
    )
    return root


@pytest.fixture
def sample_page(browser_user, dir_tree):
    """A page inside the 'staff' directory."""
    staff_dir = Directory.objects.get(path="staff")
    p = WikiPage.objects.create(
        title="Staff Guide",
        slug="staff-guide",
        content="Internal info.",
        directory=staff_dir,
        owner=browser_user,
        created_by=browser_user,
        updated_by=browser_user,
    )
    PageRevision.objects.create(
        page=p,
        title=p.title,
        content=p.content,
        change_message="Initial creation",
        revision_number=1,
        created_by=browser_user,
    )
    return p


def _force_login(browser_page, live_server, user):
    """Log in by setting the session cookie via Django test client."""
    client = Client()
    client.force_login(user)
    cookie = client.cookies["sessionid"]

    browser_page.goto(live_server.url)
    browser_page.context.add_cookies(
        [
            {
                "name": "sessionid",
                "value": cookie.value,
                "domain": "localhost",
                "path": "/",
            }
        ]
    )


def _get_visible_option_labels(listbox):
    """Collect the display text of all visible options in a listbox.

    Waits for the listbox and every option to finish rendering before
    reading. ``is_visible()`` doesn't retry, so sampling right after the
    opening click can catch options mid-layout on a slow machine and
    silently drop them (a recurring CI flake) — ``expect`` polls until
    each option is actually visible.
    """
    expect(listbox).to_be_visible()
    options = listbox.locator("[role='option']")
    # count() is a non-waiting snapshot — anchor on the first option so
    # the count can't be taken before the options attach.
    expect(options.first).to_be_visible()
    texts = []
    for i in range(options.count()):
        opt = options.nth(i)
        expect(opt).to_be_visible()
        label = opt.locator(".text-sm.font-medium")
        if label.count() > 0:
            texts.append(label.text_content().strip())
        else:
            texts.append(opt.text_content().strip())
    return texts


@pytest.mark.django_db(transaction=True)
class TestInheritSelectDropdown:
    """Verify that inherit-select dropdowns render correctly."""

    def test_directory_edit_no_duplicate_options(
        self, browser_page, live_server, browser_user, dir_tree
    ):
        """On directory edit, the inherited value should not appear
        as both the inherit option and an explicit option."""
        _force_login(browser_page, live_server, browser_user)

        url = reverse("directory_edit", kwargs={"path": "staff"})
        browser_page.goto(f"{live_server.url}{url}")

        # Open the visibility dropdown
        vis_button = browser_page.locator(
            "[data-field='visibility'] button[role='combobox']"
        )
        vis_button.click()

        listbox = browser_page.locator("#listbox_visibility")
        texts = _get_visible_option_labels(listbox)

        # The parent (Home) has visibility "Public". The inherit option
        # shows "Public / Provided by Home". The explicit "Public"
        # option should be hidden to avoid duplication.
        assert texts.count("Public") == 1, (
            f"Expected 'Public' once, got {texts}"
        )

    def test_directory_edit_explicit_matching_inherited(
        self, browser_page, live_server, browser_user, dir_tree
    ):
        """When a directory has explicit visibility='public' and
        the parent also has 'public', the dropdown should show:
        - 'Public / Provided by Home' (inherit option)
        - 'Staff'
        - 'Private'
        NOT a separate 'Public' explicit option (it's redundant)."""
        _force_login(browser_page, live_server, browser_user)

        url = reverse("directory_edit", kwargs={"path": "docs"})
        browser_page.goto(f"{live_server.url}{url}")

        # Button should show "Public" (proper label, not raw "public")
        vis_button = browser_page.locator(
            "[data-field='visibility'] button[role='combobox']"
        )
        expect(vis_button).to_contain_text("Public")

        # Open the dropdown
        vis_button.click()
        listbox = browser_page.locator("#listbox_visibility")
        texts = _get_visible_option_labels(listbox)

        # Should be exactly 3 options, with "Public" appearing once
        assert texts == ["Public", "Staff", "Private"], (
            f"Expected ['Public', 'Staff', 'Private'], got {texts}"
        )

    def test_new_page_in_dir_uses_inherit_select_on_load(
        self, browser_page, live_server, browser_user, dir_tree
    ):
        """When creating a page within a directory (e.g. /c/staff/new/),
        the form should use inherit-select components on initial load,
        not plain <select> elements."""
        _force_login(browser_page, live_server, browser_user)

        url = reverse("page_create_in_dir", kwargs={"path": "staff"})
        browser_page.goto(f"{live_server.url}{url}")

        # Should NOT have a plain <select> for visibility
        plain_select = browser_page.locator("select[name='visibility']")
        assert plain_select.count() == 0, (
            "Expected inherit-select, got plain <select>"
        )

        # Should have the inherit-select Alpine component
        vis_button = browser_page.locator(
            "[data-field='visibility'] button[role='combobox']"
        )
        expect(vis_button).to_be_visible()
        expect(vis_button).to_contain_text("Staff")

    def test_new_page_selects_upgrade_on_dir_pick(
        self, browser_page, live_server, browser_user, dir_tree
    ):
        """On /c/new/, plain <select> fields should upgrade to
        inherit-select components when a directory is picked."""
        _force_login(browser_page, live_server, browser_user)

        browser_page.goto(f"{live_server.url}{reverse('page_create')}")

        # Initially should be a plain <select>
        plain_select = browser_page.locator("select[name='visibility']")
        assert plain_select.count() == 1

        # Pick the "Staff" directory (internal visibility)
        location_input = browser_page.locator("#location-input")
        location_input.click()
        with browser_page.expect_response("**/api/dir-inherit/**"):
            browser_page.locator("#dir-dropdown").locator("text=Staff").click()

        # Plain select should be gone, replaced by inherit-select
        assert plain_select.count() == 0
        vis_button = browser_page.locator(
            "[data-field='visibility'] button[role='combobox']"
        )
        expect(vis_button).to_be_visible()
        expect(vis_button).to_contain_text("Staff")

    def test_page_form_inherit_select_updates_on_dir_change(
        self, browser_page, live_server, browser_user, dir_tree
    ):
        """When the user changes the directory in the location picker,
        the inherit dropdowns should update to reflect the new
        directory's inherited values."""
        _force_login(browser_page, live_server, browser_user)

        # Start creating a page in "Staff" (internal visibility)
        url = reverse("page_create_in_dir", kwargs={"path": "staff"})
        browser_page.goto(f"{live_server.url}{url}")

        # The visibility button should show "Staff"
        vis_button = browser_page.locator(
            "[data-field='visibility'] button[role='combobox']"
        )
        expect(vis_button).to_contain_text("Staff")

        # Backspace to remove "Staff" and pick "Docs" (public).
        location_input = browser_page.locator("#location-input")
        location_input.click()
        with browser_page.expect_response("**/api/dir-search/**"):
            location_input.press("Backspace")
        # Wait for the dropdown to have the "Docs" item, then select
        # it via JS to avoid race conditions with dropdown rebuilds.
        browser_page.wait_for_function("""
            () => document.querySelector('#dir-dropdown [data-title="Docs"]')
        """)
        browser_page.evaluate("""() => {
            var el = document.querySelector('#dir-dropdown [data-title="Docs"]');
            if (el) el.dispatchEvent(new MouseEvent('mousedown', {bubbles: true}));
        }""")

        # The visibility button should update to show "Public"
        expect(vis_button).to_contain_text("Public", timeout=10000)

    def test_page_form_no_duplicate_after_dir_change(
        self, browser_page, live_server, browser_user, dir_tree
    ):
        """After changing directory, the dropdown options should not
        contain duplicate data-value attributes."""
        _force_login(browser_page, live_server, browser_user)

        # Start in "Staff" dir, then switch to "Docs"
        url = reverse("page_create_in_dir", kwargs={"path": "staff"})
        browser_page.goto(f"{live_server.url}{url}")

        location_input = browser_page.locator("#location-input")
        location_input.click()
        with browser_page.expect_response("**/api/dir-search/**"):
            location_input.press("Backspace")
        # Use JS dispatch to avoid race conditions with dropdown rebuilds
        # (same pattern as test_page_form_inherit_select_updates_on_dir_change)
        browser_page.wait_for_function("""
            () => document.querySelector('#dir-dropdown [data-title="Docs"]')
        """)
        with browser_page.expect_response("**/api/dir-inherit/**"):
            browser_page.evaluate("""() => {
                var el = document.querySelector('#dir-dropdown [data-title="Docs"]');
                if (el) el.dispatchEvent(new MouseEvent('mousedown', {bubbles: true}));
            }""")

        # Verify the button updated (inherit resolved to "Public")
        vis_button = browser_page.locator(
            "[data-field='visibility'] button[role='combobox']"
        )
        expect(vis_button).to_contain_text("Public")

        # Check data-value attributes for duplicates (no need to
        # open the dropdown — just inspect the DOM directly)
        options = browser_page.locator("#listbox_visibility [role='option']")
        values = []
        for i in range(options.count()):
            val = options.nth(i).get_attribute("data-value")
            values.append(val)
        assert len(values) == len(set(values)), (
            f"Duplicate data-value in options: {values}"
        )
        # "public" should not appear as an explicit option since it
        # matches the inherited value
        assert "public" not in values, (
            f"Explicit 'public' should be filtered, got: {values}"
        )


@pytest.mark.django_db(transaction=True)
class TestLocationPickerKeyboard:
    """Verify arrow key navigation in the location picker dropdown."""

    def test_arrow_keys_highlight_items(
        self, browser_page, live_server, browser_user, dir_tree
    ):
        """Arrow keys should move the highlight through dropdown items."""
        _force_login(browser_page, live_server, browser_user)
        browser_page.goto(f"{live_server.url}{reverse('page_create')}")

        location_input = browser_page.locator("#location-input")
        location_input.click()

        # Wait for dropdown to appear
        dropdown = browser_page.locator("#dir-dropdown")
        dropdown.locator("[data-path]").first.wait_for(state="visible")

        items = dropdown.locator("[data-path], [data-new]")
        count = items.count()
        assert count >= 2, f"Need at least 2 items, got {count}"

        # First item should be highlighted by default
        first = items.nth(0)
        assert "bg-gray-100" in first.get_attribute("class")

        # Arrow down to second item
        location_input.press("ArrowDown")
        second = items.nth(1)
        assert "bg-gray-100" in second.get_attribute("class")
        assert "bg-gray-100" not in first.get_attribute("class")

        # Arrow up back to first
        location_input.press("ArrowUp")
        assert "bg-gray-100" in first.get_attribute("class")
        assert "bg-gray-100" not in second.get_attribute("class")

    def test_enter_selects_highlighted_item(
        self, browser_page, live_server, browser_user, dir_tree
    ):
        """Enter should select the currently highlighted item."""
        _force_login(browser_page, live_server, browser_user)
        browser_page.goto(f"{live_server.url}{reverse('page_create')}")

        location_input = browser_page.locator("#location-input")
        location_input.click()

        dropdown = browser_page.locator("#dir-dropdown")
        dropdown.locator("[data-path]").first.wait_for(state="visible")

        # Get the first item's title before selecting
        first_title = (
            dropdown.locator("[data-path], [data-new]")
            .first.text_content()
            .strip()
        )

        # Press Enter to select the first (default highlighted) item
        location_input.press("Enter")

        # The location chips should now contain the selected directory
        chips = browser_page.locator("#location-chips")
        expect(chips).to_contain_text(first_title)


@pytest.mark.django_db(transaction=True)
class TestPageCreateFromRoot:
    """Test page creation from /c/new/ using the location picker.

    Regression tests for a bug where selecting a directory via the
    location picker caused silent form validation failure because
    'inherit' was not a valid choice when starting from root level.
    """

    def test_create_page_in_new_subdirectory(
        self, browser_page, live_server, browser_user, dir_tree
    ):
        """From /c/new/, pick an existing dir, create a new subdir,
        fill the form, and verify the page is created."""
        _force_login(browser_page, live_server, browser_user)
        browser_page.goto(f"{live_server.url}{reverse('page_create')}")

        location_input = browser_page.locator("#location-input")
        dropdown = browser_page.locator("#dir-dropdown")

        # Step 1: Select existing "Docs" directory
        location_input.click()
        dropdown.locator("[data-path]").first.wait_for(state="visible")
        with browser_page.expect_response("**/api/dir-inherit/**"):
            dropdown.locator("text=Docs").click()

        # Step 2: Type a new directory name and press Tab to create it
        location_input.fill("Operations")
        dropdown.locator("[data-new]").wait_for(state="visible")
        location_input.press("Tab")

        # Verify both segments appear as chips
        chips = browser_page.locator("#location-chips")
        expect(chips).to_contain_text("Docs")
        expect(chips).to_contain_text("Operations")

        # Step 3: Fill in the form
        browser_page.locator("#id_title").fill("Ops Runbook")
        browser_page.locator("#id_change_message").clear()
        browser_page.locator("#id_change_message").fill("Add ops runbook")

        # Step 4: Submit
        browser_page.get_by_role("button", name="Create Page").click()

        # Should redirect to the new page
        expected = reverse(
            "resolve_path",
            kwargs={"path": "docs/operations/ops-runbook"},
        )
        browser_page.wait_for_url(f"**{expected}")
        expect(browser_page.locator("h1")).to_contain_text("Ops Runbook")

        # Verify directory was created
        assert Directory.objects.filter(path="docs/operations").exists()

    def test_create_page_selecting_existing_directory(
        self, browser_page, live_server, browser_user, dir_tree
    ):
        """From /c/new/, pick an existing directory and submit.
        Inherit fields (in_sitemap, in_llms_txt) should be accepted."""
        _force_login(browser_page, live_server, browser_user)
        browser_page.goto(f"{live_server.url}{reverse('page_create')}")

        location_input = browser_page.locator("#location-input")
        dropdown = browser_page.locator("#dir-dropdown")

        # Select existing "Docs" directory
        location_input.click()
        dropdown.locator("[data-path]").first.wait_for(state="visible")
        with browser_page.expect_response("**/api/dir-inherit/**"):
            dropdown.locator("text=Docs").click()

        # Fill in the form
        browser_page.locator("#id_title").fill("Quick Start")
        browser_page.locator("#id_change_message").clear()
        browser_page.locator("#id_change_message").fill("Add guide")

        # Submit — in_sitemap and in_llms_txt stay "inherit"
        browser_page.get_by_role("button", name="Create Page").click()

        # Should redirect to the new page
        expected = reverse("resolve_path", kwargs={"path": "docs/quick-start"})
        browser_page.wait_for_url(f"**{expected}")
        expect(browser_page.locator("h1")).to_contain_text("Quick Start")

    def test_validation_error_preserves_location_picker(
        self, browser_page, live_server, browser_user, dir_tree
    ):
        """When form validation fails, the location picker should
        preserve the selected directory."""
        _force_login(browser_page, live_server, browser_user)
        browser_page.goto(f"{live_server.url}{reverse('page_create')}")

        location_input = browser_page.locator("#location-input")
        dropdown = browser_page.locator("#dir-dropdown")

        # Select "Staff" directory
        location_input.click()
        dropdown.locator("[data-path]").first.wait_for(state="visible")
        with browser_page.expect_response("**/api/dir-inherit/**"):
            dropdown.locator("text=Staff").click()

        # Leave title empty (triggers validation error)
        browser_page.locator("#id_change_message").clear()
        browser_page.locator("#id_change_message").fill("Test")

        # Submit — should fail
        browser_page.get_by_role("button", name="Create Page").click()
        browser_page.wait_for_load_state("networkidle")

        # Location picker should still show "Staff"
        chips = browser_page.locator("#location-chips")
        expect(chips).to_contain_text("Staff")


@pytest.fixture
def bulk_move_pages(browser_user, dir_tree):
    """Two pages inside 'staff', for the bulk-move browser test."""
    staff_dir = Directory.objects.get(path="staff")
    pages = []
    for slug, title in [("alpha", "Alpha Page"), ("beta", "Beta Page")]:
        p = WikiPage.objects.create(
            title=title,
            slug=slug,
            content="x",
            directory=staff_dir,
            owner=browser_user,
            created_by=browser_user,
            updated_by=browser_user,
        )
        PageRevision.objects.create(
            page=p,
            title=p.title,
            content=p.content,
            change_message="Initial creation",
            revision_number=1,
            created_by=browser_user,
        )
        pages.append(p)
    return pages


@pytest.mark.django_db(transaction=True)
class TestBulkMoveUI:
    """Select pages on a directory listing and move them via the UI.

    The one part of the bulk-move feature that can't be verified through
    the Django test client alone: checkbox selection swapping in the
    "Bulk Move…" button, and that button carrying the selection through
    to the confirmation page.
    """

    def test_select_and_move_pages(
        self,
        browser_page,
        live_server,
        browser_user,
        dir_tree,
        bulk_move_pages,
    ):
        _force_login(browser_page, live_server, browser_user)
        staff_url = reverse("resolve_path", kwargs={"path": "staff"})
        browser_page.goto(f"{live_server.url}{staff_url}")

        move_button = browser_page.get_by_role("button", name="Bulk Move…")
        expect(move_button).to_be_hidden()

        checkboxes = browser_page.locator('input[name="page_ids"]')
        expect(checkboxes).to_have_count(2)
        checkboxes.nth(0).check()
        checkboxes.nth(1).check()
        expect(move_button).to_be_visible()

        move_button.click()

        # Confirmation page lists both selected pages up front.
        expect(browser_page.locator("h1")).to_contain_text("Move 2 page")
        body = browser_page.locator("body")
        expect(body).to_contain_text("Alpha Page")
        expect(body).to_contain_text("Beta Page")

        browser_page.locator("#id_directory").select_option(label="/docs")
        browser_page.get_by_role("button", name="Move 2 Page").click()

        # Redirected back to the (now empty of these pages) staff listing.
        browser_page.wait_for_url(f"**{staff_url}**")
        expect(browser_page.locator("body")).not_to_contain_text("Alpha Page")

        for p in bulk_move_pages:
            p.refresh_from_db()
            assert p.directory.path == "docs"

    def test_card_background_not_clickable_while_selecting(
        self,
        browser_page,
        live_server,
        browser_user,
        dir_tree,
        bulk_move_pages,
    ):
        """A page card's title link stays clickable, but the rest of the
        card shouldn't be — otherwise a slightly-off click while checking
        several boxes in a row navigates away by accident."""
        _force_login(browser_page, live_server, browser_user)
        staff_url = reverse("resolve_path", kwargs={"path": "staff"})
        beta_page = bulk_move_pages[1]
        beta_url = beta_page.get_absolute_url()
        browser_page.goto(f"{live_server.url}{staff_url}")

        card = browser_page.locator(".card", has_text="Beta Page")
        card_box = card.bounding_box()
        # A point inside the card's fixed py-3.5 top padding — no child
        # element reaches into that strip (they're all vertically
        # centered), so it's genuine background regardless of how wide
        # any text inside happens to render. Deriving this from text
        # bounding boxes instead (e.g. the gap next to the timestamp)
        # is what broke on CI: slightly different font metrics there
        # shifted the computed point onto the title link.
        bg_x = card_box["x"] + card_box["width"] / 2
        bg_y = card_box["y"] + 5

        # With nothing selected, the whole card is a click target.
        browser_page.mouse.click(bg_x, bg_y)
        browser_page.wait_for_url(f"**{beta_url}")

        # Back on the listing, select a page — the background click
        # target should now be disabled.
        browser_page.goto(f"{live_server.url}{staff_url}")
        checkbox = browser_page.locator('input[name="page_ids"]').first
        checkbox.check()
        # Wait for Alpine's reactive update (hiding the overlay) to
        # actually land before clicking — checking the box doesn't wait
        # for its @change handler's DOM update to finish, and on a
        # slower runner the click can land before x-show flips the
        # overlay to hidden. The Bulk Move button reacts to the exact
        # same hasSelection state, so waiting for it doubles as a
        # barrier for the overlay's update too.
        move_button = browser_page.get_by_role("button", name="Bulk Move…")
        expect(move_button).to_be_visible()

        browser_page.mouse.click(bg_x, bg_y)
        browser_page.wait_for_timeout(300)
        assert browser_page.url == f"{live_server.url}{staff_url}"
        expect(checkbox).to_be_checked()

        # The title text itself is still clickable.
        browser_page.locator("a", has_text="Beta Page").first.click()
        browser_page.wait_for_url(f"**{beta_url}")

    def test_select_all_checkbox_appears_only_after_selection(
        self,
        browser_page,
        live_server,
        browser_user,
        dir_tree,
        bulk_move_pages,
    ):
        """The select-all checkbox stays hidden (and "Pages" unindented)
        until a page is checked, so it lines up with "Directories" above
        it — which has no checkbox of its own."""
        Directory.objects.create(
            path="staff/nested",
            title="Nested",
            parent=Directory.objects.get(path="staff"),
            owner=browser_user,
            created_by=browser_user,
        )
        _force_login(browser_page, live_server, browser_user)
        staff_url = reverse("resolve_path", kwargs={"path": "staff"})
        browser_page.goto(f"{live_server.url}{staff_url}")

        select_all = browser_page.locator(
            "input[aria-label='Select all pages']"
        )
        pages_heading = browser_page.locator("h2", has_text="Pages")
        dirs_heading = browser_page.locator("h2", has_text="Directories")

        expect(select_all).to_be_hidden()
        assert (
            pages_heading.bounding_box()["x"]
            == dirs_heading.bounding_box()["x"]
        )

        browser_page.locator('input[name="page_ids"]').first.check()
        expect(select_all).to_be_visible()
        assert (
            pages_heading.bounding_box()["x"]
            > dirs_heading.bounding_box()["x"]
        )


@pytest.fixture
def wiki_link_pages(browser_user, dir_tree):
    """A pair of pages whose titles share a prefix, for autocomplete tests.

    'Staff Guide' lives in /staff (from dir_tree), 'Stations' at root.
    A query for "sta" matches both; "stat" matches only Stations.
    """
    staff_dir = Directory.objects.get(path="staff")
    staff_guide = WikiPage.objects.create(
        title="Staff Guide",
        slug="staff-guide",
        content="Internal info.",
        directory=staff_dir,
        owner=browser_user,
        created_by=browser_user,
        updated_by=browser_user,
    )
    PageRevision.objects.create(
        page=staff_guide,
        title=staff_guide.title,
        content=staff_guide.content,
        change_message="Initial",
        revision_number=1,
        created_by=browser_user,
    )
    stations = WikiPage.objects.create(
        title="Stations",
        slug="stations",
        content="Public list.",
        owner=browser_user,
        created_by=browser_user,
        updated_by=browser_user,
    )
    PageRevision.objects.create(
        page=stations,
        title=stations.title,
        content=stations.content,
        change_message="Initial",
        revision_number=1,
        created_by=browser_user,
    )
    return staff_guide, stations


def _focus_editor(browser_page):
    """Focus the CodeMirror editor on the page-create form."""
    cm = browser_page.locator(".CodeMirror textarea").first
    cm.focus()
    return cm


@pytest.mark.django_db(transaction=True)
class TestWikiLinkAutocomplete:
    """The #wiki-link dropdown must react to every user edit, not just
    insertions, and must not reopen itself after the user picks a suggestion."""

    def test_backspace_hides_dropdown_when_query_too_short(
        self, browser_page, live_server, browser_user, wiki_link_pages
    ):
        """Typing #sta shows matches; backspacing to #s should hide the
        dropdown (query under the 2-char threshold). Regression guard
        against the bug where deletion didn't fire the refresh at all."""
        _force_login(browser_page, live_server, browser_user)
        browser_page.goto(f"{live_server.url}{reverse('page_create')}")
        _focus_editor(browser_page)
        dropdown = browser_page.locator("#slug-dropdown")

        with browser_page.expect_response("**/api/page-search/**"):
            browser_page.keyboard.type("#sta")
        dropdown.locator("[data-path]").first.wait_for(state="visible")

        browser_page.keyboard.press("Backspace")
        browser_page.keyboard.press("Backspace")
        expect(dropdown).to_be_hidden()

    def test_backspace_refreshes_results_when_query_still_valid(
        self, browser_page, live_server, browser_user, wiki_link_pages
    ):
        """Typing #stat matches only 'Stations'; backspacing to #sta should
        fire a new search and include 'Staff Guide' in the results. Regression
        guard against the dropdown showing stale matches from the longer query."""
        _force_login(browser_page, live_server, browser_user)
        browser_page.goto(f"{live_server.url}{reverse('page_create')}")
        _focus_editor(browser_page)
        dropdown = browser_page.locator("#slug-dropdown")

        with browser_page.expect_response("**/api/page-search/**"):
            browser_page.keyboard.type("#stat")
        dropdown.locator("[data-path]").first.wait_for(state="visible")
        # Only "Stations" matches "stat"
        expect(dropdown).to_contain_text("Stations")
        expect(dropdown).not_to_contain_text("Staff Guide")

        # Backspace one char — query is now "sta", should re-query and
        # pick up the broader match set.
        with browser_page.expect_response("**/api/page-search/**"):
            browser_page.keyboard.press("Backspace")
        expect(dropdown).to_contain_text("Staff Guide")
        expect(dropdown).to_contain_text("Stations")

    def test_selection_does_not_reopen_dropdown(
        self, browser_page, live_server, browser_user, wiki_link_pages
    ):
        """Picking an item inserts the qualified path and closes the
        dropdown. Regression guard against the `change` handler reopening
        the dropdown right after the programmatic insert."""
        _force_login(browser_page, live_server, browser_user)
        browser_page.goto(f"{live_server.url}{reverse('page_create')}")
        _focus_editor(browser_page)
        dropdown = browser_page.locator("#slug-dropdown")

        with browser_page.expect_response("**/api/page-search/**"):
            browser_page.keyboard.type("#staf")
        dropdown.locator("[data-path]").first.wait_for(state="visible")

        # Enter picks the highlighted item (first by default)
        browser_page.keyboard.press("Enter")
        expect(dropdown).to_be_hidden()
        # Give any lingering change handler a chance to fire
        browser_page.wait_for_timeout(250)
        expect(dropdown).to_be_hidden()

    def test_selection_inserts_qualified_path(
        self, browser_page, live_server, browser_user, wiki_link_pages
    ):
        """Picker inserts the full #dir/slug, not just #slug — so
        references stay unambiguous even once sibling slugs collide."""
        _force_login(browser_page, live_server, browser_user)
        browser_page.goto(f"{live_server.url}{reverse('page_create')}")
        _focus_editor(browser_page)
        dropdown = browser_page.locator("#slug-dropdown")

        with browser_page.expect_response("**/api/page-search/**"):
            browser_page.keyboard.type("#staff g")
        # The search uses the segment after the last '/' — "staff g" is one
        # segment and matches "Staff Guide". Wait for results.
        dropdown.locator("[data-path]").first.wait_for(state="visible")
        browser_page.keyboard.press("Enter")

        # The editor should now contain the qualified path
        body = browser_page.locator(".CodeMirror").first.text_content()
        assert "#staff/staff-guide" in body

    def test_escape_hides_dropdown(
        self, browser_page, live_server, browser_user, wiki_link_pages
    ):
        """Escape closes the dropdown even with a matching query, and
        typing another character re-opens it (not stuck dismissed)."""
        _force_login(browser_page, live_server, browser_user)
        browser_page.goto(f"{live_server.url}{reverse('page_create')}")
        _focus_editor(browser_page)
        dropdown = browser_page.locator("#slug-dropdown")

        with browser_page.expect_response("**/api/page-search/**"):
            browser_page.keyboard.type("#sta")
        dropdown.locator("[data-path]").first.wait_for(state="visible")

        browser_page.keyboard.press("Escape")
        expect(dropdown).to_be_hidden()

        # Typing more chars should reopen the dropdown
        with browser_page.expect_response("**/api/page-search/**"):
            browser_page.keyboard.type("f")
        dropdown.locator("[data-path]").first.wait_for(state="visible")


# ── Tabbed content groups ({% tabs %}) ───────────────────────────────

_TABS_GROUP_FULL = (
    "{% tabs %}\n\n"
    "# macOS\n\nInstall with brew.\n\n"
    "# Linux\n\nInstall with apt.\n\n"
    "# Windows\n\nInstall with winget.\n\n"
    "{% endtabs %}"
)
_TABS_GROUP_SHORT = (
    "{% tabs %}\n\n"
    "# macOS\n\nUpdate with brew.\n\n"
    "# Linux\n\nUpdate with apt.\n\n"
    "{% endtabs %}"
)
_TABS_GROUP_CODE = (
    "{% tabs %}\n\n"
    "# Python\n\n```python\nimport requests\n```\n\n"
    "# Shell\n\n```bash\ncurl -L https://example.com/api/\n```\n\n"
    "{% endtabs %}"
)
_TABS_GROUP_DUP = (
    "{% tabs %}\n\n"
    "# Step\n\nFirst step.\n\n"
    "# Step\n\nSecond step.\n\n"
    "{% endtabs %}"
)


@pytest.fixture
def tabbed_pages(browser_user, dir_tree):
    """Two pages with tabbed content groups in the public docs directory."""
    docs = Directory.objects.get(path="docs")

    def make(slug, title, content):
        p = WikiPage.objects.create(
            title=title,
            slug=slug,
            content=content,
            directory=docs,
            owner=browser_user,
            created_by=browser_user,
            updated_by=browser_user,
        )
        PageRevision.objects.create(
            page=p,
            title=p.title,
            content=p.content,
            change_message="Initial creation",
            revision_number=1,
            created_by=browser_user,
        )
        return p

    first = make(
        "install-guide",
        "Install Guide",
        f"Intro.\n\n{_TABS_GROUP_FULL}\n\nMiddle.\n\n{_TABS_GROUP_SHORT}\n",
    )
    second = make(
        "usage-guide",
        "Usage Guide",
        f"{_TABS_GROUP_FULL}\n\n{_TABS_GROUP_CODE}\n\n{_TABS_GROUP_DUP}\n",
    )
    return first, second


@pytest.mark.django_db(transaction=True)
class TestContentTabs:
    """Tabbed content groups: labels, cross-group sync, persistence."""

    def _goto(self, browser_page, live_server, wiki_page):
        url = reverse("resolve_path", kwargs={"path": wiki_page.content_path})
        browser_page.goto(f"{live_server.url}{url}")

    def test_labels_and_default_selection(
        self, browser_page, live_server, browser_user, tabbed_pages
    ):
        _force_login(browser_page, live_server, browser_user)
        self._goto(browser_page, live_server, tabbed_pages[0])

        groups = browser_page.locator(".content-tabs")
        expect(groups).to_have_count(2)
        first_tabs = groups.nth(0).locator("[role='tab']")
        expect(first_tabs).to_have_text(["macOS", "Linux", "Windows"])
        expect(first_tabs.nth(0)).to_have_attribute("aria-selected", "true")

        panels = groups.nth(0).locator(".content-tab-panel")
        expect(panels.nth(0)).to_be_visible()
        expect(panels.nth(1)).to_be_hidden()
        expect(panels.nth(2)).to_be_hidden()

    def test_click_syncs_all_groups(
        self, browser_page, live_server, browser_user, tabbed_pages
    ):
        _force_login(browser_page, live_server, browser_user)
        self._goto(browser_page, live_server, tabbed_pages[0])

        groups = browser_page.locator(".content-tabs")
        groups.nth(0).get_by_role("tab", name="Linux").click()

        # Both groups switch to Linux
        expect(
            groups.nth(0).get_by_role("tab", name="Linux")
        ).to_have_attribute("aria-selected", "true")
        expect(
            groups.nth(1).get_by_role("tab", name="Linux")
        ).to_have_attribute("aria-selected", "true")
        expect(
            groups.nth(1).locator(".content-tab-panel").nth(0)
        ).to_be_hidden()
        expect(
            groups.nth(1).locator(".content-tab-panel").nth(1)
        ).to_be_visible()

    def test_groups_without_label_keep_selection(
        self, browser_page, live_server, browser_user, tabbed_pages
    ):
        """Selecting a tab only switches groups that offer that name."""
        _force_login(browser_page, live_server, browser_user)
        self._goto(browser_page, live_server, tabbed_pages[0])

        groups = browser_page.locator(".content-tabs")
        groups.nth(0).get_by_role("tab", name="Windows").click()

        expect(
            groups.nth(0).get_by_role("tab", name="Windows")
        ).to_have_attribute("aria-selected", "true")
        # The short group has no Windows tab and stays on macOS
        expect(
            groups.nth(1).get_by_role("tab", name="macOS")
        ).to_have_attribute("aria-selected", "true")

    def test_selection_persists_across_pages(
        self, browser_page, live_server, browser_user, tabbed_pages
    ):
        _force_login(browser_page, live_server, browser_user)
        self._goto(browser_page, live_server, tabbed_pages[0])

        browser_page.locator(".content-tabs").nth(0).get_by_role(
            "tab", name="Windows"
        ).click()

        self._goto(browser_page, live_server, tabbed_pages[1])
        group = browser_page.locator(".content-tabs").nth(0)
        expect(group.get_by_role("tab", name="Windows")).to_have_attribute(
            "aria-selected", "true"
        )
        expect(group.locator(".content-tab-panel").nth(2)).to_be_visible()

    def test_keyboard_navigation(
        self, browser_page, live_server, browser_user, tabbed_pages
    ):
        _force_login(browser_page, live_server, browser_user)
        self._goto(browser_page, live_server, tabbed_pages[0])

        group = browser_page.locator(".content-tabs").nth(0)
        group.get_by_role("tab", name="macOS").focus()
        browser_page.keyboard.press("ArrowRight")

        expect(group.get_by_role("tab", name="Linux")).to_have_attribute(
            "aria-selected", "true"
        )
        expect(group.locator(".content-tab-panel").nth(1)).to_be_visible()

    def test_tabs_render_in_editor_preview(
        self, browser_page, live_server, browser_user, dir_tree
    ):
        """The editor's Preview tab enhances injected HTML, so tab groups
        get their tab bar there too — not just on detail views."""
        _force_login(browser_page, live_server, browser_user)
        browser_page.goto(f"{live_server.url}{reverse('page_create')}")

        browser_page.wait_for_selector(".CodeMirror")
        browser_page.evaluate(
            "(content) => document.querySelector('.CodeMirror')"
            ".CodeMirror.setValue(content)",
            _TABS_GROUP_FULL,
        )
        with browser_page.expect_response("**/api/preview/**"):
            browser_page.locator(".editor-tab[data-tab='preview']").click()

        preview = browser_page.locator("#tab-preview-content")
        expect(preview.locator(".content-tabs-bar")).to_be_visible()
        tabs = preview.locator("[role='tab']")
        expect(tabs).to_have_text(["macOS", "Linux", "Windows"])
        expect(tabs.nth(0)).to_have_attribute("aria-selected", "true")

    def test_duplicate_names_clicked_tab_wins(
        self, browser_page, live_server, browser_user, tabbed_pages
    ):
        """Within one group, clicking a duplicate-named tab activates
        the clicked tab, not the first tab with that name."""
        _force_login(browser_page, live_server, browser_user)
        self._goto(browser_page, live_server, tabbed_pages[1])

        group = browser_page.locator(".content-tabs").nth(2)
        tabs = group.locator("[role='tab']")
        expect(tabs).to_have_text(["Step", "Step"])

        tabs.nth(1).click()
        expect(tabs.nth(1)).to_have_attribute("aria-selected", "true")
        expect(group.locator(".content-tab-panel").nth(1)).to_be_visible()
        expect(group.locator(".content-tab-panel").nth(0)).to_be_hidden()

    def test_code_blocks_inside_tabs_get_copy_button(
        self, browser_page, live_server, browser_user, tabbed_pages
    ):
        """Code fences inside tab panels are enhanced like any other."""
        browser_page.context.grant_permissions(
            ["clipboard-read", "clipboard-write"]
        )
        _force_login(browser_page, live_server, browser_user)
        self._goto(browser_page, live_server, tabbed_pages[1])

        group = browser_page.locator(".content-tabs").nth(1)
        group.get_by_role("tab", name="Shell").click()
        group.locator(
            ".content-tab-panel:not([hidden]) .copy-code-btn"
        ).click()

        clipboard = browser_page.evaluate(
            "() => navigator.clipboard.readText()"
        )
        assert "curl -L" in clipboard


@pytest.mark.django_db(transaction=True)
class TestMobileTocToggle:
    """Issue #150: mobile "On this page" accordion for the TOC."""

    def test_toggle_expands_and_jumps_to_heading(
        self, browser_page, live_server, page
    ):
        browser_page.set_viewport_size({"width": 375, "height": 800})
        browser_page.goto(f"{live_server.url}{page.get_absolute_url()}")

        # title is a static marker for the button; aria-label/aria-expanded
        # change with state, so don't use them to locate the element.
        button = browser_page.locator('button[title="On this page"]')
        panel = browser_page.locator('[x-data="tocToggle"] nav')

        expect(panel).to_be_hidden()
        expect(button).to_have_attribute("aria-expanded", "false")
        expect(button).to_have_attribute("aria-label", "On this page")

        button.click()
        expect(panel).to_be_visible()
        expect(button).to_have_attribute("aria-expanded", "true")
        expect(button).to_have_attribute(
            "aria-label", "Hide table of contents"
        )

        link = panel.locator("a").first
        href = link.get_attribute("href")
        link.click()

        assert browser_page.url.endswith(href)


def _editor_value(browser_page):
    """Return the CodeMirror document text (the textarea lags behind it)."""
    return browser_page.evaluate(
        "document.querySelector('.CodeMirror').CodeMirror.getValue()"
    )


@pytest.mark.django_db(transaction=True)
class TestEditorIndentation:
    """The editor must never put a tab character into the document.

    EasyMDE's default (indentWithTabs: true) made CodeMirror's smart
    indent rebuild an indented line's leading whitespace out of tabs on
    Enter, and the Tab key insert a literal tab. Regression guards for
    both paths.
    """

    def test_enter_after_indented_line_continues_with_spaces(
        self, browser_page, live_server, browser_user, dir_tree
    ):
        _force_login(browser_page, live_server, browser_user)
        browser_page.goto(f"{live_server.url}{reverse('page_create')}")
        _focus_editor(browser_page)
        browser_page.keyboard.type("    indented")
        browser_page.keyboard.press("Enter")
        browser_page.keyboard.type("next")

        value = _editor_value(browser_page)
        assert "\t" not in value
        assert value == "    indented\n    next"

    def test_tab_key_indents_list_item_with_spaces(
        self, browser_page, live_server, browser_user, dir_tree
    ):
        """Enter continues the list; Tab nests the new item by four spaces,
        and the next Enter carries that indentation forward as spaces."""
        _force_login(browser_page, live_server, browser_user)
        browser_page.goto(f"{live_server.url}{reverse('page_create')}")
        _focus_editor(browser_page)
        browser_page.keyboard.type("- item")
        browser_page.keyboard.press("Enter")
        browser_page.keyboard.press("Tab")
        browser_page.keyboard.type("sub")
        browser_page.keyboard.press("Enter")
        browser_page.keyboard.type("next")

        value = _editor_value(browser_page)
        assert "\t" not in value
        assert value == "- item\n    - sub\n    - next"

    def test_tab_key_in_paragraph_inserts_spaces(
        self, browser_page, live_server, browser_user, dir_tree
    ):
        _force_login(browser_page, live_server, browser_user)
        browser_page.goto(f"{live_server.url}{reverse('page_create')}")
        _focus_editor(browser_page)
        browser_page.keyboard.type("text")
        browser_page.keyboard.press("Enter")
        browser_page.keyboard.press("Enter")
        browser_page.keyboard.press("Tab")
        browser_page.keyboard.type("indented")

        value = _editor_value(browser_page)
        assert "\t" not in value
        assert value == "text\n\n    indented"


def _editor_cursor(browser_page):
    """Return the cursor as ``{"line", "ch", "top"}``.

    ``top`` is where the cursor is actually drawn, which is what tells two
    rows of one wrapped paragraph apart. It is read from the live selection
    rather than from a rebuilt position, because a position at a wrap point
    is ambiguous — it ends one row and starts the next, and only the live
    cursor carries the bias that decides which.
    """
    return browser_page.evaluate(
        "() => {"
        "  const cm = document.querySelector('.CodeMirror').CodeMirror;"
        "  const c = cm.getCursor();"
        "  return {line: c.line, ch: c.ch, top: cm.cursorCoords(null, 'div').top};"
        "}"
    )


def _editor_selection(browser_page):
    return browser_page.evaluate(
        "() => document.querySelector('.CodeMirror').CodeMirror.getSelection()"
    )


def _set_editor(browser_page, text, line, ch):
    """Replace the document with ``text`` and put the cursor at (line, ch)."""
    browser_page.evaluate(
        "([text, line, ch]) => {"
        "  const cm = document.querySelector('.CodeMirror').CodeMirror;"
        "  cm.setValue(text);"
        "  cm.setCursor({line: line, ch: ch});"
        "  cm.focus();"
        "}",
        [text, line, ch],
    )


# One logical line, long enough to wrap onto several rows at any plausible
# editor width.
WRAPPING_PARAGRAPH = (
    "I walk to school each day and when I get there I eat a chocolate pie, "
    "which is a fine thing to do on a weekday morning when the sun is out "
    "and the sidewalk is dry and nobody is in any particular hurry at all."
)


@pytest.mark.django_db(transaction=True)
class TestEditorHomeAndEnd:
    """Home and End must move within the wrapped row holding the cursor.

    lineWrapping makes a paragraph a single logical line, and CodeMirror's
    PC keymap moves Home/End by logical line — so they used to jump to the
    ends of the whole paragraph however many rows it covered.
    """

    def _open_editor(self, browser_page, live_server, browser_user):
        _force_login(browser_page, live_server, browser_user)
        browser_page.goto(f"{live_server.url}{reverse('page_create')}")
        _focus_editor(browser_page)

    def _row_tops(self, browser_page):
        """Load the wrapping paragraph; return the first and last row's tops.

        Leaves the cursor at the end of the paragraph.
        """
        _set_editor(browser_page, WRAPPING_PARAGRAPH, 0, 0)
        first_row = _editor_cursor(browser_page)["top"]
        _set_editor(
            browser_page, WRAPPING_PARAGRAPH, 0, len(WRAPPING_PARAGRAPH)
        )
        last_row = _editor_cursor(browser_page)["top"]
        # Nothing below is meaningful unless the paragraph really wrapped.
        assert first_row != last_row
        return first_row, last_row

    def test_home_goes_to_start_of_wrapped_row(
        self, browser_page, live_server, browser_user, dir_tree
    ):
        self._open_editor(browser_page, live_server, browser_user)
        _, last_row = self._row_tops(browser_page)

        browser_page.keyboard.press("Home")

        cursor = _editor_cursor(browser_page)
        assert cursor["line"] == 0
        # Start of the last row, not of the paragraph.
        assert 0 < cursor["ch"] < len(WRAPPING_PARAGRAPH)
        assert cursor["top"] == last_row

    def test_end_goes_to_end_of_wrapped_row(
        self, browser_page, live_server, browser_user, dir_tree
    ):
        self._open_editor(browser_page, live_server, browser_user)
        first_row, _ = self._row_tops(browser_page)
        _set_editor(browser_page, WRAPPING_PARAGRAPH, 0, 0)

        browser_page.keyboard.press("End")

        cursor = _editor_cursor(browser_page)
        assert cursor["line"] == 0
        # End of the first row, not of the paragraph.
        assert 0 < cursor["ch"] < len(WRAPPING_PARAGRAPH)
        assert cursor["top"] == first_row

    def test_shift_home_selects_back_to_start_of_wrapped_row(
        self, browser_page, live_server, browser_user, dir_tree
    ):
        """Selection still extends: CodeMirror reuses the unshifted binding
        for any command whose name starts with "go"."""
        self._open_editor(browser_page, live_server, browser_user)
        _set_editor(
            browser_page, WRAPPING_PARAGRAPH, 0, len(WRAPPING_PARAGRAPH)
        )

        browser_page.keyboard.press("Shift+Home")

        selection = _editor_selection(browser_page)
        assert selection
        assert WRAPPING_PARAGRAPH.endswith(selection)
        assert len(selection) < len(WRAPPING_PARAGRAPH)

    def test_shift_end_selects_to_end_of_wrapped_row(
        self, browser_page, live_server, browser_user, dir_tree
    ):
        self._open_editor(browser_page, live_server, browser_user)
        _set_editor(browser_page, WRAPPING_PARAGRAPH, 0, 0)

        browser_page.keyboard.press("Shift+End")

        selection = _editor_selection(browser_page)
        assert selection
        assert WRAPPING_PARAGRAPH.startswith(selection)
        assert len(selection) < len(WRAPPING_PARAGRAPH)

    def test_home_on_unwrapped_line_keeps_smart_home(
        self, browser_page, live_server, browser_user, dir_tree
    ):
        """On a short indented line Home still goes to the first non-blank
        character, then to column zero."""
        self._open_editor(browser_page, live_server, browser_user)
        _set_editor(browser_page, "    hello", 0, 9)

        browser_page.keyboard.press("Home")
        assert _editor_cursor(browser_page)["ch"] == 4

        browser_page.keyboard.press("Home")
        assert _editor_cursor(browser_page)["ch"] == 0

    def test_end_on_unwrapped_line_goes_to_line_end(
        self, browser_page, live_server, browser_user, dir_tree
    ):
        self._open_editor(browser_page, live_server, browser_user)
        _set_editor(browser_page, "    hello", 0, 0)

        browser_page.keyboard.press("End")

        assert _editor_cursor(browser_page)["ch"] == 9

    def test_home_and_end_stay_on_their_own_line(
        self, browser_page, live_server, browser_user, dir_tree
    ):
        """Neither key may wander onto a neighbouring paragraph."""
        self._open_editor(browser_page, live_server, browser_user)
        _set_editor(browser_page, "first line\nsecond line", 1, 6)

        browser_page.keyboard.press("Home")
        cursor = _editor_cursor(browser_page)
        assert (cursor["line"], cursor["ch"]) == (1, 0)

        browser_page.keyboard.press("End")
        cursor = _editor_cursor(browser_page)
        assert (cursor["line"], cursor["ch"]) == (1, 11)


@pytest.mark.django_db(transaction=True)
class TestMentionGrantModal:
    """The save-time modal offers grants only to people who can make them."""

    @pytest.mark.parametrize("level", ["edit", "owner"])
    def test_grant_choices_match_rights(
        self, browser_page, live_server, browser_user, level
    ):
        author = User.objects.create_user(username="author@free.law")
        bob = User.objects.create_user(
            username="bob@free.law", email="bob@free.law"
        )
        UserProfile.objects.create(user=bob, display_name="Bob")
        page = WikiPage.objects.create(
            title="Plans",
            content="Hi @bob",
            owner=author,
            visibility=WikiPage.Visibility.PRIVATE,
        )
        PagePermission.objects.create(
            page=page, user=browser_user, permission_type=level
        )
        _force_login(browser_page, live_server, browser_user)
        browser_page.goto(
            live_server.url
            + reverse("page_edit", kwargs={"path": page.content_path})
        )
        browser_page.locator("#id_change_message").fill("x")
        browser_page.locator("#page-form button[type=submit]").first.click()

        expect(browser_page.locator("#perm-modal-users")).to_contain_text(
            "Bob"
        )
        can_grant = level == "owner"
        expect(browser_page.locator("#perm-modal-can-grant")).to_be_visible(
            visible=can_grant
        )
        expect(browser_page.locator("#perm-modal-cannot-grant")).to_be_visible(
            visible=not can_grant
        )
        expect(browser_page.locator(".grant-select")).to_have_count(
            int(can_grant)
        )

        with browser_page.expect_navigation():
            browser_page.locator("#perm-grant-btn").click()
        assert page.permissions.filter(user=bob).exists() is can_grant


@pytest.mark.django_db(transaction=True)
class TestNamesAndTitlesAreNotParsedAsHtml:
    """Display names and page titles are other people's text: wherever a
    script puts them on the page, markup in them shows up literally."""

    NAME = '<i class="injected">Bob</i>'
    TITLE = '<i class="injected">Budget</i>'

    @pytest.fixture
    def bob(self, db):
        u = User.objects.create_user(
            username="bob@acme.com", email="bob@acme.com"
        )
        UserProfile.objects.create(user=u, display_name=self.NAME)
        return u

    @pytest.fixture
    def plans(self, browser_user):
        return WikiPage.objects.create(
            title="Plans",
            content="Hi @bob, see #budget-doc",
            owner=browser_user,
            visibility=WikiPage.Visibility.INTERNAL,
        )

    def _open(self, browser_page, live_server, browser_user, name, page):
        _force_login(browser_page, live_server, browser_user)
        browser_page.goto(
            live_server.url + reverse(name, kwargs={"path": page.content_path})
        )

    def test_permission_modal(
        self, browser_page, live_server, browser_user, bob, plans
    ):
        budget = WikiPage.objects.create(
            title=self.TITLE,
            owner=browser_user,
            visibility=WikiPage.Visibility.PRIVATE,
        )
        WikiPage.objects.filter(pk=budget.pk).update(slug="budget-doc")
        self._open(browser_page, live_server, browser_user, "page_edit", plans)
        browser_page.locator("#id_change_message").fill("x")
        browser_page.locator("#page-form button[type=submit]").first.click()

        expect(browser_page.locator("#perm-modal-users")).to_contain_text(
            self.NAME
        )
        expect(browser_page.locator("#perm-modal-links")).to_contain_text(
            self.TITLE
        )
        expect(browser_page.locator(".injected")).to_have_count(0)

    def test_mention_dropdown(
        self, browser_page, live_server, browser_user, bob, plans
    ):
        self._open(browser_page, live_server, browser_user, "page_edit", plans)
        change_message = browser_page.locator("#id_change_message")
        change_message.fill("")
        change_message.press_sequentially("@bo")

        option = browser_page.locator("[data-username=bob]")
        expect(option).to_contain_text(self.NAME)
        expect(browser_page.locator(".injected")).to_have_count(0)
        option.click()
        expect(change_message).to_have_value("@bob")

    def test_username_autocomplete(
        self, browser_page, live_server, browser_user, bob, plans
    ):
        self._open(
            browser_page, live_server, browser_user, "page_permissions", plans
        )
        username = browser_page.locator("#id_username")
        username.press_sequentially("bob")

        option = browser_page.locator("#username-dropdown > div")
        expect(option).to_contain_text(self.NAME)
        expect(browser_page.locator(".injected")).to_have_count(0)
        option.click()
        expect(username).to_have_value("bob")
