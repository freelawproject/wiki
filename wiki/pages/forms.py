from django import forms
from django.contrib.auth.models import Group

from wiki.directories.models import Directory
from wiki.lib.data_source import (
    MAX_TTL,
    MIN_TTL,
    validate_data_source_ttl,
    validate_data_source_url,
)
from wiki.lib.inheritance import resolve_effective_value
from wiki.lib.permissions import filter_administerable_directories
from wiki.users.models import AllowedDomain

from .models import Page, PagePermission


class PageMoveForm(forms.Form):
    directory = forms.ModelChoiceField(
        queryset=Directory.objects.all(),
        required=False,
        empty_label="(Root — no directory)",
        widget=forms.Select(attrs={"class": "input-text w-full"}),
    )

    def __init__(self, *args, exclude_current=None, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        qs = Directory.objects.exclude(path="").order_by("path")
        if exclude_current:
            qs = qs.exclude(pk=exclude_current.pk)
        # SECURITY: only offer directories the user may administer. Moving a
        # page can change its effective visibility, so a legitimate
        # destination requires owner-level rights there — not merely view
        # access (which would also leak private directory names).
        if user:
            allowed_pks = [
                d.pk for d in filter_administerable_directories(user, qs)
            ]
            qs = qs.filter(pk__in=allowed_pks)
        self.fields["directory"].queryset = qs
        self.fields["directory"].label_from_instance = lambda d: f"/{d.path}"


class PageForm(forms.ModelForm):
    class Meta:
        model = Page
        fields = [
            "title",
            "content",
            "seo_description",
            "in_sitemap",
            "in_llms_txt",
            "data_source_url",
            "data_source_ttl",
            "visibility",
            "editability",
            "change_message",
        ]
        help_texts = {
            "data_source_ttl": (
                f"How long to cache the response, from {MIN_TTL} to "
                f"{MAX_TTL:,} seconds. Stale data is served for up to 3× "
                "this value if the API is down."
            ),
        }
        widgets = {
            "title": forms.TextInput(
                attrs={
                    "class": "input-text w-full",
                    "autocomplete": "off",
                }
            ),
            "content": forms.Textarea(
                attrs={
                    "class": "w-full",
                    "id": "markdown-editor",
                    "rows": 20,
                }
            ),
            "seo_description": forms.TextInput(
                attrs={
                    "class": "input-text w-full",
                    "placeholder": "Brief page summary for search engines...",
                    "autocomplete": "off",
                }
            ),
            "in_sitemap": forms.Select(attrs={"class": "input-text"}),
            "in_llms_txt": forms.Select(attrs={"class": "input-text"}),
            "data_source_url": forms.URLInput(
                attrs={
                    "class": "input-text w-full",
                    "placeholder": "https://api.example.com/data.json",
                    "autocomplete": "off",
                }
            ),
            "data_source_ttl": forms.NumberInput(
                attrs={
                    "class": "input-text w-24",
                    "min": str(MIN_TTL),
                    "max": str(MAX_TTL),
                }
            ),
            "visibility": forms.Select(attrs={"class": "input-text"}),
            "editability": forms.Select(attrs={"class": "input-text"}),
            "change_message": forms.TextInput(
                attrs={
                    "class": "input-text w-full",
                    "placeholder": "Describe your changes...",
                    "autocomplete": "off",
                }
            ),
        }

    # Settings only an administrator (owner-level) may change. Content-only
    # editors don't see these; on save the page keeps its current values.
    ADMIN_ONLY_FIELDS = (
        "visibility",
        "editability",
        "in_sitemap",
        "in_llms_txt",
    )

    def __init__(
        self,
        *args,
        editing=False,
        directory=None,
        can_administer=True,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.fields["change_message"].required = True
        self.fields["change_message"].widget.attrs["required"] = True
        self.fields["editability"].required = False
        self.fields["in_llms_txt"].required = False
        self.fields["in_sitemap"].required = False
        self.fields["data_source_ttl"].required = False

        # Content-only editors can't touch visibility/editability/sitemap/llms.
        if not can_administer:
            for field_name in self.ADMIN_ONLY_FIELDS:
                self.fields.pop(field_name, None)

        # Build inherit labels for each field (only when the settings fields
        # are present — content-only editors don't get them).
        if "visibility" in self.fields:
            if directory:
                self._add_inherit_choices(directory)
                # Default new pages to "inherit"
                if not editing and not self.instance.pk:
                    for field_name in self.ADMIN_ONLY_FIELDS:
                        self.initial.setdefault(field_name, "inherit")
            else:
                # Root-level page: no directory to inherit from
                self._remove_inherit_choices()

    def _add_inherit_choices(self, directory):
        """Build inherit metadata for each field.

        Adds "inherit" as a valid choice and stores metadata about
        the resolved value and source for custom dropdown rendering.
        """
        field_configs = {
            "visibility": Page.Visibility,
            "editability": Page.Editability,
            "in_sitemap": Page.SitemapStatus,
            "in_llms_txt": Page.LlmsTxtStatus,
        }
        self.inherit_meta = {}
        for field_name, choices_class in field_configs.items():
            eff_value, source = resolve_effective_value(directory, field_name)
            display = dict(choices_class.choices).get(eff_value, eff_value)
            # Keep all explicit choices + inherit for validation
            explicit_choices = [
                c for c in choices_class.choices if c[0] != "inherit"
            ]
            self.fields[field_name].choices = [
                ("inherit", display)
            ] + explicit_choices
            # Store metadata for template rendering
            self.inherit_meta[field_name] = {
                "value": eff_value,
                "display": display,
                "source": source.title,
            }

    def _remove_inherit_choices(self):
        """Remove 'inherit' from all field choices (root-level pages)."""
        for field_name in (
            "visibility",
            "editability",
            "in_sitemap",
            "in_llms_txt",
        ):
            self.fields[field_name].choices = [
                c for c in self.fields[field_name].choices if c[0] != "inherit"
            ]

    def clean_editability(self):
        value = self.cleaned_data.get("editability")
        if value == "inherit":
            return value
        return value or "restricted"

    def clean_in_llms_txt(self):
        value = self.cleaned_data.get("in_llms_txt")
        if value == "inherit":
            return value
        return value or "exclude"

    def clean_in_sitemap(self):
        value = self.cleaned_data.get("in_sitemap")
        if value == "inherit":
            return value
        return value or "include"

    def clean_data_source_url(self):
        url = self.cleaned_data.get("data_source_url", "")
        if url:
            validate_data_source_url(url)
        return url

    def clean_data_source_ttl(self):
        ttl = self.cleaned_data.get("data_source_ttl") or 300
        validate_data_source_ttl(ttl)
        return ttl


class PagePermissionForm(forms.Form):
    username = forms.CharField(
        required=False,
        widget=forms.TextInput(
            attrs={
                "class": "input-text w-full",
                "placeholder": "Type a username...",
                "autocomplete": "off",
                "id": "id_username",
            }
        ),
    )
    group = forms.ModelChoiceField(
        queryset=Group.objects.all().order_by("name"),
        required=False,
        widget=forms.Select(attrs={"class": "input-text w-full"}),
    )
    allowed_domain = forms.ModelChoiceField(
        queryset=AllowedDomain.objects.all().order_by("domain"),
        required=False,
        widget=forms.Select(
            attrs={"class": "input-text w-full", "id": "id_allowed_domain"}
        ),
    )
    permission_type = forms.ChoiceField(
        choices=PagePermission.PermissionType.choices,
        widget=forms.Select(attrs={"class": "input-text"}),
    )
