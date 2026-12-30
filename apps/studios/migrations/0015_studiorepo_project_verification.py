from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("studios", "0014_studiorepo_configuration_generation")]

    operations = [
        migrations.AddField(
            model_name="studiorepo",
            name="initialization_state",
            field=models.CharField(blank=True, max_length=16, null=True),
        ),
        migrations.AddField(
            model_name="studiorepo",
            name="verified_sha",
            field=models.CharField(blank=True, max_length=64, null=True),
        ),
        migrations.AddField(
            model_name="studiorepo",
            name="verified_generation",
            field=models.PositiveBigIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="studiorepo",
            name="project_identity",
            field=models.CharField(blank=True, max_length=64, null=True),
        ),
        migrations.AlterField(
            model_name="studiorepo",
            name="auth_method",
            field=models.CharField(
                choices=[("https_token", "HTTPS + token"), ("none", "Public / no auth"), ("hosted", "Hosted provider")],
                default="https_token", max_length=16,
            ),
        ),
    ]
