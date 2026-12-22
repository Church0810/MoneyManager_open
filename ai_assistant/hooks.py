from django.dispatch import Signal

# Receivers in T-12 may recalculate current budgets; no automatic deductions.
budget_recalculation_requested = Signal()
