from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("ingest", "0002_release_item_order_index_subtopic_keywords"),
    ]

    operations = [
        migrations.AddField(
            model_name="item",
            name="options",
            field=models.JSONField(blank=True, default=list),
        ),
    ]