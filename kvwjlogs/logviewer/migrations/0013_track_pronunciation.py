from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("logviewer", "0012_playbackcategory"),
    ]

    operations = [
        migrations.RunSQL(
            "ALTER TABLE tracks ADD COLUMN title_pronunciation text NULL",
            "ALTER TABLE tracks DROP COLUMN title_pronunciation",
            state_operations=[
                migrations.AddField(
                    model_name="track", name="title_pronunciation",
                    field=models.TextField(blank=True, null=True),
                ),
            ],
        ),
        migrations.RunSQL(
            "ALTER TABLE tracks ADD COLUMN artist_pronunciation text NULL",
            "ALTER TABLE tracks DROP COLUMN artist_pronunciation",
            state_operations=[
                migrations.AddField(
                    model_name="track", name="artist_pronunciation",
                    field=models.TextField(blank=True, null=True),
                ),
            ],
        ),
    ]
