from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("assistant", "0017_assistant_turn_log")]

    operations = [
        migrations.AddField(
            model_name="sourcequery",
            name="chat_resume_at",
            field=models.DateTimeField(null=True),
        ),
    ]
