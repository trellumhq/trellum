from django.apps import AppConfig


class ChatReviewConfig(AppConfig):
    name = 'apps.core.demo_chat'
    label = 'chat_review'

    def ready(self):
        from .scenario import install
        install()
