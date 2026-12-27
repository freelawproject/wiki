"""Access-model view tests for the pages app.

Covers the #1 review fix (check_page_permissions must not leak private pages)
and the cleanup job that expires dormant domain grants.
"""

import json

import pytest
from django.contrib.auth.models import User
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from wiki.directories.models import Directory, DirectoryPermission
from wiki.pages.models import Page, PagePermission, PageRevision
from wiki.users.models import AccessTier, AllowedDomain, UserProfile


def _page(owner, slug, visibility=Page.Visibility.PUBLIC):
    p = Page.objects.create(
        title=slug,
        slug=slug,
        content="x",
        owner=owner,
        created_by=owner,
        updated_by=owner,
        visibility=visibility,
    )
    PageRevision.objects.create(
        page=p,
        title=p.title,
        content=p.content,
        change_message="init",
        revision_number=1,
        created_by=owner,
    )
    return p


class TestPreviewDoesNotLeakInternalTitles:
    """page_preview renders as the requesting viewer: a guest must not be able
    to resolve an internal page's title/URL by previewing #slug."""

    def _internal_page(self, owner, title):
        # Distinct title vs slug so the test checks the *title* leak, not the
        # slug the previewer typed themselves.
        p = Page.objects.create(
            title=title,
            content="x",
            owner=owner,
            created_by=owner,
            updated_by=owner,
            visibility=Page.Visibility.INTERNAL,
        )
        PageRevision.objects.create(
            page=p,
            title=p.title,
            content=p.content,
            change_message="init",
            revision_number=1,
            created_by=owner,
        )
        return p

    def test_guest_preview_redacts_internal_link(self, client, user, guest):
        internal = self._internal_page(user, "Confidential Roadmap")
        client.force_login(guest)
        r = client.post(
            reverse("page_preview"), {"content": f"See #{internal.slug}"}
        )
        assert r.status_code == 200
        body = r.content.decode()
        assert internal.title not in body
        assert internal.get_absolute_url() not in body

    def test_anonymous_preview_redacts_internal_link(self, client, user):
        """The preview endpoint is open to anonymous users (issue #107), so a
        logged-out previewer must not resolve an internal page's title/URL."""
        internal = self._internal_page(user, "Confidential Roadmap")
        r = client.post(
            reverse("page_preview"), {"content": f"See #{internal.slug}"}
        )
        assert r.status_code == 200
        body = r.content.decode()
        assert internal.title not in body
        assert internal.get_absolute_url() not in body

    def test_staff_preview_resolves_link(self, client, user):
        internal = self._internal_page(user, "Staff Roadmap")
        client.force_login(user)
        r = client.post(
            reverse("page_preview"), {"content": f"See #{internal.slug}"}
        )
        assert internal.title in r.content.decode()


class TestCheckPagePermissionsLeak:
    """#1: the mention/link advisory must not reveal private pages."""

    def test_non_editor_forbidden(self, client, user, other_user):
        # `other_user` (bob, staff) owns an internal page he can edit; alice
        # cannot edit it, so she can't use the advisory against it.
        page = _page(other_user, "secret", Page.Visibility.INTERNAL)
        # editability defaults to restricted, so alice (non-owner) can't edit.
        client.force_login(user)
        resp = client.post(
            reverse("check_page_perms"),
            data=json.dumps(
                {"page_path": page.content_path, "linked_paths": []}
            ),
            content_type="application/json",
        )
        assert resp.status_code == 403

    def test_private_linked_page_not_reported(self, client, user, other_user):
        # alice owns a public page (she can edit it). It links to bob's private
        # page, which alice cannot view — it must not appear in the advisory.
        page = _page(user, "home", Page.Visibility.PUBLIC)
        secret = _page(other_user, "bobs-secret", Page.Visibility.PRIVATE)
        client.force_login(user)
        resp = client.post(
            reverse("check_page_perms"),
            data=json.dumps(
                {
                    "page_path": page.content_path,
                    "linked_paths": [secret.content_path],
                }
            ),
            content_type="application/json",
        )
        assert resp.status_code == 200
        data = resp.json()
        paths = [link["path"] for link in data["restrictive_links"]]
        assert secret.content_path not in paths


class TestCleanupDormantGrants:
    def test_expires_only_stale_dormant_grants(self, db, user):
        page = _page(user, "doc")
        now = timezone.now()

        stale = PagePermission.objects.create(
            page=page,
            grant_domain="old.example",
            permission_type=PagePermission.PermissionType.VIEW,
            dormant_since=now - timezone.timedelta(days=200),
        )
        recent = PagePermission.objects.create(
            page=page,
            grant_domain="recent.example",
            permission_type=PagePermission.PermissionType.VIEW,
            dormant_since=now - timezone.timedelta(days=10),
        )
        active = PagePermission.objects.create(
            page=page,
            grant_domain="active.example",
            permission_type=PagePermission.PermissionType.VIEW,
        )

        call_command("cleanup")

        assert not PagePermission.objects.filter(pk=stale.pk).exists()
        assert PagePermission.objects.filter(pk=recent.pk).exists()
        assert PagePermission.objects.filter(pk=active.pk).exists()


@pytest.fixture
def guest(db):
    AllowedDomain.objects.create(
        domain="acme.com", suffix="acme", tier=AccessTier.GUEST
    )
    u = User.objects.create_user(
        username="carol@acme.com", email="carol@acme.com", password="x"
    )
    UserProfile.objects.create(user=u)
    return u


class TestPageMoveIsOwnerOnly:
    """A guest with an EDIT grant must not be able to move a page (which can
    change its effective visibility). Moving is owner-only."""

    def _dirs(self, owner):
        root = Directory.objects.create(path="", title="Home")
        internal = Directory.objects.create(
            path="internal",
            title="Internal",
            parent=root,
            owner=owner,
            created_by=owner,
            visibility=Directory.Visibility.INTERNAL,
        )
        public = Directory.objects.create(
            path="public",
            title="Public",
            parent=root,
            owner=owner,
            created_by=owner,
            visibility=Directory.Visibility.PUBLIC,
        )
        return internal, public

    def test_edit_grant_cannot_move_page(self, client, user, guest):
        internal, public = self._dirs(user)
        page = Page.objects.create(
            title="Secret",
            slug="secret",
            content="x",
            directory=internal,
            owner=user,
            created_by=user,
            updated_by=user,
            visibility=Page.Visibility.INHERIT,
        )
        PagePermission.objects.create(
            page=page,
            grant_domain="acme.com",
            permission_type=PagePermission.PermissionType.EDIT,
        )
        client.force_login(guest)
        client.post(
            reverse("page_move", kwargs={"path": page.content_path}),
            {"directory": public.pk},
        )
        # Denied; the page stays put (and therefore stays effectively internal).
        page.refresh_from_db()
        assert page.directory_id == internal.id

    def test_owner_can_still_move(self, client, user):
        internal, public = self._dirs(user)
        page = Page.objects.create(
            title="Doc",
            slug="doc",
            content="x",
            directory=internal,
            owner=user,
            created_by=user,
            updated_by=user,
            visibility=Page.Visibility.INHERIT,
        )
        client.force_login(user)
        r = client.post(
            reverse("page_move", kwargs={"path": page.content_path}),
            {"directory": public.pk},
        )
        assert r.status_code == 302
        page.refresh_from_db()
        assert page.directory_id == public.id

    def test_edit_grant_cannot_reparent_via_edit_form(
        self, client, user, guest
    ):
        """The page_edit location picker is a second reparenting path; a guest
        editor must not be able to use it to flip effective visibility."""
        internal, public = self._dirs(user)
        page = Page.objects.create(
            title="Secret",
            slug="secret",
            content="x",
            directory=internal,
            owner=user,
            created_by=user,
            updated_by=user,
            visibility=Page.Visibility.INHERIT,
        )
        PageRevision.objects.create(
            page=page,
            title=page.title,
            content=page.content,
            change_message="init",
            revision_number=1,
            created_by=user,
        )
        PagePermission.objects.create(
            page=page,
            grant_domain="acme.com",
            permission_type=PagePermission.PermissionType.EDIT,
        )
        client.force_login(guest)
        # Guest edits content and tries to reparent to /public via the raw
        # directory_path field that the edit view reads outside the form.
        client.post(
            reverse("page_edit", kwargs={"path": page.content_path}),
            {
                "title": "Secret",
                "content": "edited by guest",
                "change_message": "edit",
                "directory_path": "public",
            },
        )
        page.refresh_from_db()
        # Content edit is allowed; the reparent is ignored.
        assert page.directory_id == internal.id


class TestMentionGrantRequiresAdminister:
    """grant_access_<username> on the edit form writes PagePermission rows, so
    it needs the administer right, not just the edit right."""

    def _mention(self, client, page, level):
        return client.post(
            reverse("page_edit", kwargs={"path": page.content_path}),
            {
                "title": page.title,
                "content": "Hi @bob",
                "change_message": "mention",
                "visibility": Page.Visibility.PRIVATE,
                "grant_access_bob": level,
            },
        )

    def _grant(self, page, user, permission_type):
        PagePermission.objects.create(
            page=page, user=user, permission_type=permission_type
        )

    @pytest.mark.parametrize("level", ["view", "edit"])
    def test_content_editor_cannot_grant(
        self, client, private_page, other_user, guest, level
    ):
        self._grant(private_page, guest, PagePermission.PermissionType.EDIT)
        client.force_login(guest)
        r = self._mention(client, private_page, level)
        assert r.status_code == 302
        private_page.refresh_from_db()
        # The content edit goes through; the grant doesn't.
        assert private_page.content == "Hi @bob"
        assert not private_page.permissions.filter(user=other_user).exists()

    def test_owner_grantee_can_grant(
        self, client, private_page, other_user, guest
    ):
        self._grant(private_page, guest, PagePermission.PermissionType.OWNER)
        client.force_login(guest)
        self._mention(client, private_page, "view")
        assert private_page.permissions.filter(user=other_user).exists()

    def test_grant_survives_moving_out_of_the_administered_directory(
        self, client, user, other_user, guest, private_directory
    ):
        """Rights are judged as of the request: someone who administers the
        page through its directory can move it out and grant in one save."""
        page = _page(user, "plans", Page.Visibility.PRIVATE)
        page.directory = private_directory
        page.save()
        DirectoryPermission.objects.create(
            directory=private_directory, user=guest, permission_type="owner"
        )
        client.force_login(guest)
        # No directory_path: the page moves to the top level.
        self._mention(client, page, "view")
        page.refresh_from_db()
        assert page.directory is None
        assert page.permissions.filter(user=other_user).exists()

    @pytest.mark.parametrize("level", ["edit", "owner"])
    def test_check_reports_whether_requester_can_grant(
        self, client, private_page, other_user, guest, level
    ):
        self._grant(private_page, guest, level)
        client.force_login(guest)
        r = client.post(
            reverse("check_page_perms"),
            json.dumps(
                {"page_path": private_page.content_path, "usernames": ["bob"]}
            ),
            content_type="application/json",
        )
        data = r.json()
        assert data["users_without_access"][0]["username"] == "bob"
        assert data["can_grant_access"] is (level == "owner")


class TestPostedDirectoryIsAuthorized:
    """The location picker's directory_path is what a page is saved into, so
    it's what has to be checked, whatever directory the URL names."""

    def _create(self, client, directory_path, url=None, **extra):
        return client.post(
            url or reverse("page_create"),
            {
                "title": "Planted",
                "content": "x",
                "visibility": "inherit",
                "editability": "inherit",
                "in_sitemap": "inherit",
                "in_llms_txt": "inherit",
                "change_message": "x",
                "directory_path": directory_path,
                **extra,
            },
        )

    def _move(self, client, page, directory_path, **extra):
        return client.post(
            reverse("page_edit", kwargs={"path": page.content_path}),
            {
                "title": page.title,
                "content": "edited",
                "visibility": "public",
                "change_message": "x",
                "directory_path": directory_path,
                **extra,
            },
        )

    @pytest.mark.parametrize(
        "path",
        [
            "secret-team",
            "/secret-team/",
            " //secret-team// ",
            "secret-team/new",
            "/secret-team/new/",
            "secret-team//new",
        ],
    )
    def test_cannot_create_in_unviewable_directory(
        self, client, guest, private_directory, path
    ):
        client.force_login(guest)
        assert self._create(client, path).status_code == 404
        assert not Page.objects.exists()
        assert Directory.objects.count() == 2

    def test_invalid_form_does_not_leak_unviewable_directory(
        self, client, guest, private_directory
    ):
        client.force_login(guest)
        r = self._create(client, private_directory.path, title="")
        assert r.status_code == 404

    @pytest.mark.parametrize("path", ["engineering", "engineering/new"])
    def test_cannot_create_in_uneditable_directory(
        self, client, guest, sub_directory, path
    ):
        """The picker offers any viewable directory, so this is a mistake a
        person can make: they get the form back with their work in it."""
        client.force_login(guest)
        r = self._create(client, path, content="hours of work")
        assert r.status_code == 200
        content = r.content.decode()
        assert "have permission to create pages in that directory" in content
        assert "hours of work" in content
        assert not Page.objects.exists()
        assert Directory.objects.count() == 2

    def test_editable_url_directory_does_not_vouch_for_posted_one(
        self, client, guest, sub_directory, private_directory
    ):
        DirectoryPermission.objects.create(
            directory=sub_directory, user=guest, permission_type="edit"
        )
        client.force_login(guest)
        url = reverse(
            "page_create_in_dir", kwargs={"path": sub_directory.path}
        )
        r = self._create(client, private_directory.path, url=url)
        assert r.status_code == 404
        assert not Page.objects.exists()

    def test_edit_grant_allows_creating(self, client, guest, sub_directory):
        DirectoryPermission.objects.create(
            directory=sub_directory, user=guest, permission_type="edit"
        )
        client.force_login(guest)
        assert self._create(client, "/engineering/").status_code == 302
        assert Page.objects.get().directory == sub_directory

    def test_anyone_can_create_at_top_level(
        self, client, guest, root_directory
    ):
        client.force_login(guest)
        assert self._create(client, "brand-new").status_code == 302
        assert Page.objects.get().directory.path == "brand-new"

    @pytest.mark.parametrize("path", ["secret-team", "/secret-team/"])
    def test_page_owner_cannot_move_into_unviewable_directory(
        self, client, guest, private_directory, path
    ):
        page = _page(guest, "mine")
        client.force_login(guest)
        assert self._move(client, page, path).status_code == 404
        page.refresh_from_db()
        assert page.directory is None
        assert page.content == "x"

    def test_page_owner_needs_administer_on_destination(
        self, client, guest, sub_directory
    ):
        """Same bar as page_move: edit rights there aren't enough."""
        page = _page(guest, "mine")
        grant = DirectoryPermission.objects.create(
            directory=sub_directory, user=guest, permission_type="edit"
        )
        client.force_login(guest)
        r = self._move(client, page, sub_directory.path)
        assert r.status_code == 200
        assert "have permission to move pages" in r.content.decode()
        page.refresh_from_db()
        assert page.directory is None

        grant.permission_type = "owner"
        grant.save()
        r = self._move(client, page, sub_directory.path)
        assert r.status_code == 302
        page.refresh_from_db()
        assert page.directory == sub_directory

    def test_page_owner_can_save_in_place(
        self, client, guest, private_directory
    ):
        """Owning a page in a directory you don't administer (or can't even
        view) doesn't stop you saving it where it is."""
        page = _page(guest, "mine")
        page.directory = private_directory
        page.save()
        client.force_login(guest)
        r = self._move(client, page, private_directory.path)
        assert r.status_code == 302
        page.refresh_from_db()
        assert page.content == "edited"
        assert page.directory == private_directory

    def test_content_editor_cannot_probe_directories(
        self, client, guest, user, private_directory
    ):
        """A content editor's posted location is ignored, including when an
        invalid form is rendered again."""
        page = _page(user, "theirs")
        PagePermission.objects.create(
            page=page, user=guest, permission_type="edit"
        )
        client.force_login(guest)
        r = self._move(client, page, private_directory.path, title="")
        assert r.status_code == 200
        assert private_directory.title not in r.content.decode()
