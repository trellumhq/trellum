from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ('assistant', '0013_analysis_documents'),
    ]

    operations = [
        AddIndexConcurrently(
            model_name='privatepublicationoutput',
            index=models.Index(fields=['document_output'], name='assistant_staged_doc_out_idx'),
        ),
        AddIndexConcurrently(
            model_name='workspacecapture',
            index=models.Index(fields=['session', 'created_at'], name='assistant_capture_session_idx'),
        ),
        AddIndexConcurrently(
            model_name='documentpreviewpreparation',
            index=models.Index(fields=['state', 'accepted_at'], name='assistant_doc_prep_queue_idx'),
        ),
    ]
