from django.apps import AppConfig


class AssistantConfig(AppConfig):
    name = "apps.assistant"
    label = "assistant"

    def ready(self):
        from . import work_lifecycle, storage  # noqa: F401
        storage.install_receipt_hooks()
