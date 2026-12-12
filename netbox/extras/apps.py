from django.apps import AppConfig
from django.conf import settings


class ExtrasConfig(AppConfig):
    name = "extras"

    def ready(self):
        from netbox.event_rules import register_event_rule_action
        from netbox.models.features import register_models

        from . import dashboard, jobs, lookups, search, signals  # noqa: F401
        from .event_rules import NotificationAction, ScriptAction, WebhookAction

        # Register models
        register_models(*self.get_models())

        # Register core event rule actions
        register_event_rule_action(WebhookAction, is_plugin_provided=False)
        if settings.SCRIPTS_ENABLED:
            register_event_rule_action(ScriptAction, is_plugin_provided=False)
        register_event_rule_action(NotificationAction, is_plugin_provided=False)
