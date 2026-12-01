from django.urls import path
from . import preview_views as views, review_views as reviews, publication_views as publication
from . import document_views as documents

from . import native_activation_views as activation

from . import regeneration_views as regeneration

from . import publication_access_views as publication_access
from . import publication_flow_views as publication_flows

ROOT = 'api/assistant/sessions/<int:session_id>/'
urlpatterns = [
    path(ROOT + 'publication-access', publication_access.metadata, name='assistant-publication-access'),
    path(ROOT + 'publication-access/groups', publication_access.groups, name='assistant-publication-access-groups'),
    path(ROOT + 'reviews/<uuid:review_id>/disclosure', publication_flows.disclosure, name='assistant-publication-disclosure'),
    path(ROOT + 'reviews/<uuid:review_id>/publish-report', publication_flows.publish, name='assistant-publish-report'),
    path(ROOT + 'publication-flows/<uuid:operation_id>', publication_flows.status, name='assistant-publication-flow'),
    path(ROOT + 'publication-flows/<uuid:operation_id>/cancel', publication_flows.cancel, name='assistant-publication-flow-cancel'),
    path(ROOT + 'work/<uuid:work_id>/publication-flow', publication_flows.current, name='assistant-work-publication-flow'),
    path(ROOT + 'work/<uuid:work_id>/regeneration', regeneration.private_context, name='assistant-private-regeneration-context'),
    path('api/assistant/reports/<int:report_id>/regenerate', regeneration.handoff, name='assistant-regeneration-handoff'),
    path('api/assistant/reports/<int:report_id>/regenerate/<uuid:operation_id>', regeneration.handoff_status, name='assistant-regeneration-handoff-status'),
    path(ROOT + 'native-imports/<uuid:operation_id>', regeneration.import_status, name='assistant-regeneration-import-status'),
    path(ROOT + 'native-imports/<uuid:operation_id>/cancel', regeneration.import_cancel, name='assistant-regeneration-import-cancel'),
    path(ROOT + 'native-imports/<uuid:operation_id>/review', regeneration.prepare, name='assistant-regeneration-prepare'),
    path(ROOT + 'replacement-preparations/<uuid:operation_id>', regeneration.preparation_status, name='assistant-regeneration-preparation-status'),
    path(ROOT + 'replacement-preparations/<uuid:operation_id>/cancel', regeneration.preparation_cancel, name='assistant-regeneration-preparation-cancel'),
    path(ROOT + 'reviews/<uuid:review_id>/replace', regeneration.replace, name='assistant-regeneration-replace'),
    path(ROOT + 'replacement-operations/<uuid:operation_id>', regeneration.replacement_status, name='assistant-regeneration-replacement-status'),
    path(ROOT + 'replacement-operations/<uuid:operation_id>/cancel', regeneration.replacement_cancel, name='assistant-regeneration-replacement-cancel'),
    path(ROOT + 'publication-operations/<uuid:operation_id>/make-available', activation.create, name='assistant-native-activation-create'),
    path(ROOT + 'publication-operations/<uuid:operation_id>/cancel-availability', activation.cancel, name='assistant-native-activation-cancel'),
    path(ROOT + 'reviews/<uuid:review_id>/publish', publication.publish, name='assistant-publication-create'),
    path(ROOT + 'publication-operations/<uuid:operation_id>', publication.status, name='assistant-publication-operation'),
    path(ROOT + 'publication-operations/<uuid:operation_id>/cancel', publication.cancel, name='assistant-publication-cancel'),
    path(ROOT + 'review-operations/<uuid:operation_id>', reviews.operation_status, name='assistant-source-review-operation'),
    path(ROOT + 'review-operations/<uuid:operation_id>/cancel', reviews.operation_cancel, name='assistant-source-review-operation-cancel'),
    path(ROOT + 'work/<uuid:work_id>/review', reviews.create, name='assistant-source-review-create'),
    path(ROOT + 'work/<uuid:work_id>/review-status', reviews.work_status, name='assistant-source-review-work-status'),
    path(ROOT + 'reviews/<uuid:review_id>', reviews.summary, name='assistant-source-review'),
    path(ROOT + 'reviews/<uuid:review_id>/files/<int:index>', reviews.file_text, name='assistant-source-review-file'),
    path(ROOT + 'reviews/<uuid:review_id>/confirm', reviews.confirm, name='assistant-source-review-confirm'),
    path(ROOT + 'reviews/<uuid:review_id>/cancel', reviews.cancel, name='assistant-source-review-cancel'),
    path(ROOT + 'results/<uuid:candidate_id>', views.analysis_result, name='assistant-private-result'),
    path(ROOT + 'work', views.overview, name='assistant-private-work'),
    path(ROOT + 'work/<uuid:work_id>/discard', views.discard, name='assistant-private-discard'),
    path(ROOT + 'candidates/<uuid:candidate_id>/prepare', views.prepare, name='assistant-private-prepare'),
    path(ROOT + 'previews/<uuid:preparation_id>', views.status, name='assistant-private-preview-status'),
    path(ROOT + 'previews/<uuid:preparation_id>/content', views.content, name='assistant-private-preview-content'),
    path(ROOT + 'previews/<uuid:preparation_id>/keep', views.keep, name='assistant-private-preview-keep'),
    path(ROOT + 'previews/<uuid:preparation_id>/cancel', views.cancel, name='assistant-private-preview-cancel'),
    path(ROOT + 'captures', documents.captures, name='assistant-document-captures'),
    path(ROOT + 'captures/<uuid:capture_id>', documents.capture_detail, name='assistant-document-capture-detail'),
    path(ROOT + 'captures/<uuid:capture_id>/image', documents.capture_image, name='assistant-document-capture-image'),
    path(ROOT + 'work/<uuid:work_id>/revisions/<uuid:revision_id>/prepare', documents.prepare, name='assistant-document-prepare'),
    path(ROOT + 'document-preparations/<uuid:preparation_id>', documents.preparation_status, name='assistant-document-preparation-status'),
    path(ROOT + 'document-previews/<uuid:preview_id>/content', documents.preview_content, name='assistant-document-preview-content'),
    path(ROOT + 'document-preparations/<uuid:preparation_id>/keep', documents.keep, name='assistant-document-keep'),
    path(ROOT + 'document-preparations/<uuid:preparation_id>/cancel', documents.cancel, name='assistant-document-cancel'),
]
