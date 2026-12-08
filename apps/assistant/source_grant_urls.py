from django.urls import path
from apps.assistant import source_grant_views as views

urlpatterns = [
    path("settings/assistant/sources", views.settings_page, name="studio-ai-sources"),
    path("settings/assistant/sources/sources", views.sources),
    path("settings/assistant/sources/principals", views.principals),
    path("settings/assistant/sources/access-requests/<uuid:request_id>/decide", views.studio_decide_access_request),
    path("settings/assistant-sources", views.settings_page, name="studio-assistant-source-grants"),
    path("settings/assistant-sources/sources", views.sources, name="studio-assistant-source-choices"),
    path("settings/assistant-sources/principals", views.principals, name="studio-assistant-source-principals"),
    path(
        "settings/assistant-sources/access-requests/<uuid:request_id>/decide",
        views.studio_decide_access_request,
        name="studio-assistant-source-access-decide",
    ),
]
