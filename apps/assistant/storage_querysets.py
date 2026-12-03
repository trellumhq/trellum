"""Accounting for the bounded conditional receipt metadata update seams."""
from django.db import models, transaction


class ReceiptQuerySet(models.QuerySet):
    @transaction.atomic
    def update(self, **values):
        from .work import lock_scope
        from .storage import changed_receipt_fields, StorageError
        lock_scope()
        if any(hasattr(value, 'resolve_expression') for value in values.values()):
            raise StorageError('chat_receipt_update_requires_literal')
        rows = list(self.select_for_update().values('pk', 'session_id', *values)[:101])
        if len(rows) > 100:
            raise StorageError('chat_receipt_update_requires_batch')
        identity_fields = {'org', 'org_id', 'session', 'session_id', 'studio', 'studio_id', 'user', 'user_id'}
        if set(values) & identity_fields:
            from django.core.exceptions import ValidationError
            raise ValidationError('Durable receipt scope cannot be changed.')
        for row in rows:
            changed_receipt_fields(self.model._meta.model_name, row['pk'], row['session_id'],
                {key: row[key] for key in values}, values)
        return super().update(**values)
