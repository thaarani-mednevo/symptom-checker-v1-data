from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [('ingest', '0004_document')]

    operations = [
        migrations.AddField(model_name='item', name='response_type',
            field=models.CharField(blank=True, max_length=20, choices=[
                ('single_choice', 'Single choice'), ('multi_choice', 'Multiple choice'),
                ('yes_no', 'Yes / No'), ('text', 'Free text'), ('number', 'Number')])),
        migrations.AddField(model_name='item', name='review_status',
            field=models.CharField(default='pending', max_length=12, choices=[
                ('pending', 'Pending'), ('approved', 'Approved'),
                ('disapproved', 'Disapproved'), ('edited', 'Edited - re-approve')])),
        migrations.AddField(model_name='item', name='review_reason',
            field=models.TextField(blank=True)),
        migrations.AddField(model_name='item', name='review_original',
            field=models.JSONField(blank=True, null=True)),
        migrations.AddField(model_name='item', name='reviewed_at',
            field=models.DateTimeField(blank=True, null=True)),
    ]