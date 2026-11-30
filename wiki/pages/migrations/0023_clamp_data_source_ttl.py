from django.db import migrations

# The bounds the editor and the API enforce (MIN_TTL and MAX_TTL in
# wiki/lib/data_source.py), copied so this migration doesn't change if they do.
MIN_TTL = 10
MAX_TTL = 24 * 60 * 60


def clamp_data_source_ttl(apps, schema_editor):
    """Bring cache times saved before the bounds existed into range.

    The editor refuses to save a page whose cache time is out of range, even
    when the edit doesn't touch it, so those pages couldn't be edited at all.
    """
    Page = apps.get_model("pages", "Page")
    Page.objects.filter(data_source_ttl__gt=MAX_TTL).update(
        data_source_ttl=MAX_TTL
    )
    Page.objects.filter(data_source_ttl__lt=MIN_TTL).update(
        data_source_ttl=MIN_TTL
    )


class Migration(migrations.Migration):
    dependencies = [
        ("pages", "0022_page_history_is_public"),
    ]

    operations = [
        migrations.RunPython(clamp_data_source_ttl, migrations.RunPython.noop),
    ]
