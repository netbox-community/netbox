from django.apps import apps
from django.contrib.staticfiles import finders

__all__ = (
    'AppDirectoriesFinder',
)


class AppDirectoriesFinder(finders.AppDirectoriesFinder):
    """
    Find static files within installed apps, ignoring apps whose bundled assets NetBox does not use.
    """
    # REST framework's browsable API assets are replaced by NetBox's own (see templates/rest_framework/).
    excluded_apps = ('rest_framework',)

    def __init__(self, app_names=None, *args, **kwargs):
        if app_names is None:
            app_names = [
                app_config.name for app_config in apps.get_app_configs()
                if app_config.name not in self.excluded_apps
            ]
        super().__init__(app_names, *args, **kwargs)
