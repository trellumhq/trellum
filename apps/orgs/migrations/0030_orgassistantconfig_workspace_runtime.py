import uuid

from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("orgs", "0029_generated_data_policy"), migrations.swappable_dependency(settings.AUTH_USER_MODEL)]
    operations = [
        migrations.AddField(
            model_name="orgassistantconfig",
            name="opencode_effort",
            field=models.CharField(max_length=16, blank=True, null=True),
        ),
        migrations.AddField(
            model_name="orgassistantconfig",
            name="workspace_runtime",
            field=models.CharField(
                max_length=16, blank=True, null=True,
                choices=[("trellum", "Trellum"), ("opencode", "OpenCode")],
            ),
        ),
        migrations.CreateModel(
            name="WorkspaceRuntimeSwitch",
            fields=[
                ("config", models.OneToOneField(on_delete=models.CASCADE, primary_key=True, serialize=False,
                                                to="orgs.orgassistantconfig")),
                ("token", models.UUIDField(default=uuid.uuid4)),
                ("provider_revision", models.PositiveIntegerField()),
                ("state", models.CharField(db_index=True, max_length=16)),
                ("changed_at", models.DateTimeField()),
                ("message", models.CharField(blank=True, max_length=512)),
                ("requester", models.ForeignKey(null=True, on_delete=models.SET_NULL, to=settings.AUTH_USER_MODEL)),
            ],
        ),
    ]
