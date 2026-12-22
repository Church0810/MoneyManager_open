"""Only task text and whitelisted context may enter model prompts."""
import re

from django.conf import settings


def minimize_text(user, text):
    text = str(text)
    for secret in (settings.LLM_API_KEY, settings.PRIVACY_KEY):
        if secret and secret.strip():
            text = text.replace(secret.strip(), '[隐私已隐藏]')
    profile = getattr(user, 'profile', None)
    answer = getattr(profile, 'security_answer', '')
    if answer:
        text = re.sub(re.escape(answer), '[隐私已隐藏]', text, flags=re.I)
    # Full account/card identifiers including common space/hyphen formatting.
    text = re.sub(r'(?<!\d)(?:\d[ -]?){12,19}(?!\d)', '[卡号已隐藏]', text)
    text = re.sub(r'(?i)(security_answer|密保答案)\s*[:：=]\s*[^\s，,；;]+',
                  r'\1：[隐私已隐藏]', text)
    return text
