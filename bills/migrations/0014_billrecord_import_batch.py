from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('bills', '0013_billrecord_version')]
    operations = [
        migrations.AddField(
            model_name='billrecord',
            name='import_batch',
            field=models.CharField('导入批次', max_length=32, blank=True, default='', db_index=True),
        ),
    ]
