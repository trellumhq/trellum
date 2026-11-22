from django.apps import AppConfig


class LiveChatReviewConfig(AppConfig):
    name = 'apps.core.live_chat_review'
    label = 'live_chat_review'

    def ready(self):
        from .profile import install
        install()
