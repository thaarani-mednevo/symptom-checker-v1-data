import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("ingest", "0001_initial"),
    ]

    operations = [
        # --- Remove Batch model and its FK on Item ---
        migrations.RemoveField(model_name="item", name="batch"),
        migrations.DeleteModel(name="Batch"),

        # --- Add order_index and updated_at to Item ---
        migrations.AddField(
            model_name="item",
            name="order_index",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="item",
            name="updated_at",
            field=models.DateTimeField(auto_now=True),
        ),

        # --- Add keywords to Subtopic ---
        migrations.AddField(
            model_name="subtopic",
            name="keywords",
            field=models.TextField(
                blank=True,
                help_text="Extra detect keywords, comma-separated",
                default="",
            ),
            preserve_default=False,
        ),

        # --- Update Item.source_format choices (new modes) ---
        migrations.AlterField(
            model_name="item",
            name="source_format",
            field=models.CharField(
                choices=[
                    ("manual",    "Manual text"),
                    ("table",     "Table (grid)"),
                    ("wordstyle", "Word-style paragraph"),
                    ("json",      "JSON"),
                    ("vector",    "Vector (JSON w/ embeddings)"),
                    ("csv",       "CSV"),
                    ("pdf",       "PDF"),
                    ("docx",      "Word (.docx)"),
                    ("xlsx",      "Excel (.xlsx)"),
                ],
                default="manual",
                max_length=10,
            ),
        ),

        # --- Update Item ordering ---
        migrations.AlterModelOptions(
            name="item",
            options={
                "ordering": [
                    "subtopic__topic__name",
                    "subtopic__name",
                    "category",
                    "order_index",
                    "id",
                ]
            },
        ),

        # --- Create Release model ---
        migrations.CreateModel(
            name="Release",
            fields=[
                ("id",         models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("version",    models.PositiveIntegerField(unique=True)),
                ("note",       models.CharField(blank=True, max_length=255)),
                ("data",       models.JSONField()),
                ("item_count", models.PositiveIntegerField(default=0)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("created_by", models.CharField(default="doctor", max_length=120)),
            ],
            options={"ordering": ["-version"]},
        ),
    ]
