from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ('assistant', '0011_ai_workspace'),
    ]

    operations = [
        AddIndexConcurrently(
            model_name='assistantsession',
            index=models.Index(fields=['org', 'user', '-updated_at', '-id'], name='assistant_owned_recent_idx'),
        ),
        AddIndexConcurrently(
            model_name='assistantsession',
            index=models.Index(fields=['creation_key'], name='assistant_creation_key_idx'),
        ),
        AddIndexConcurrently(
            model_name='assistantsession',
            index=models.Index(fields=['updated_at', 'id'], name='assistant_retention_scan_idx'),
        ),
        AddIndexConcurrently(
            model_name='assistantsession',
            index=models.Index(fields=['org', 'updated_at', 'id'], name='assistant_org_retention_idx'),
        ),
        AddIndexConcurrently(
            model_name='assistantsession',
            index=models.Index(condition=models.Q(('storage_bytes__isnull', True)), fields=['org', 'id'], name='assistant_bytes_pending_idx'),
        ),
        AddIndexConcurrently(
            model_name='assistantsession',
            index=models.Index(fields=['user', 'studio', 'purpose', '-updated_at'], name='assistant_purpose_recent_idx'),
        ),
        AddIndexConcurrently(
            model_name='sourcequery',
            index=models.Index(condition=models.Q(('result_expired_at__isnull', True), ('state', 'succeeded')), fields=['org', 'finished_at', 'id'], name='assistant_query_result_age_idx'),
        ),
    ]
