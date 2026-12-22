from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('bills', '0012_privacy_controls')]
    operations = [
        migrations.AddField(
            model_name='billrecord',
            name='version',
            field=models.PositiveIntegerField(default=0, verbose_name='编辑版本'),
        ),
    ]
