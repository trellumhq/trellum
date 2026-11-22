from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("orgs", "0025_orgssoconfig_test_signin")]
    operations = [migrations.AddField(
        model_name="orgassistantconfig", name="openai_api",
        field=models.CharField(blank=True, null=True, max_length=24,
            choices=[("chat_completions", "Chat Completions (existing integrations)"),
                     ("responses", "Responses (direct OpenAI)")]),
    )]
