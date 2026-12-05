from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [('ingest', '0005_item_review')]

    operations = [
        migrations.AddField(model_name='item', name='meta',
                            field=models.JSONField(blank=True, default=dict)),
        migrations.AddField(model_name='subtopic', name='review_saved',
                            field=models.BooleanField(default=False)),
        migrations.AddField(model_name='subtopic', name='saved_at',
                            field=models.DateTimeField(blank=True, null=True)),
    ]