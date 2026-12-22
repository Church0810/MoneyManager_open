from django.apps import AppConfig


class BudgetConfig(AppConfig):
    name = 'budget'

    def ready(self):
        from . import signals
