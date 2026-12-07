from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("assistant", "0018_source_chat_resume")]

    operations = [
        AddIndexConcurrently(
            model_name="sourcequery",
            index=models.Index(
                fields=["chat_resume_at", "id"],
                condition=models.Q(chat_resume_at__isnull=False),
                name="assistant_source_resume_idx",
            ),
        ),
    ]
