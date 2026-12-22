from django import template

register = template.Library()

@register.filter
def multiply(value, arg):
    """Multiplies the value by the argument."""
    try:
        return float(value) * float(arg)
    except (ValueError, TypeError):
        return 0

@register.filter
def divide(value, arg):
    """Divides the value by the argument."""
    try:
        arg = float(arg)
        if arg != 0:
            return float(value) / arg
        return 0
    except (ValueError, TypeError, ZeroDivisionError):
        return 0

@register.filter
def sum_list(value):
    """Sums all values in a list."""
    try:
        return sum(float(x) for x in value if x is not None)
    except (ValueError, TypeError):
        return 0

# Alias for sum_list filter
@register.filter
def sum(value):
    """Sums all values in a list."""
    return sum_list(value)

@register.filter
def mul(value, arg):
    """Alias for multiply filter"""
    return multiply(value, arg)