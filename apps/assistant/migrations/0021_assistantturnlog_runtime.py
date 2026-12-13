from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("assistant", "0020_source_everyone_audience")]
    operations = [
        migrations.AddField(
            model_name="assistantturnlog", name="runtime",
            field=models.CharField(blank=True, max_length=16, null=True),
        ),
    ]
