"""Encrypt bill text at the database boundary, including bulk writes."""
import base64
import os
from binascii import Error as Base64Error

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import models


PREFIX = 'aesgcm:v1:'
PRIVACY_WARNING = '未配置账单加密密钥。新填写的文本不会加密，已加密文本暂时无法查看。'


class UnavailableText(str):
    def __new__(cls, stored):
        value = super().__new__(cls, '加密文本暂不可读')
        value.stored = stored
        return value


def aes_cipher():
    if not settings.PRIVACY_KEY:
        return None
    try:
        key = base64.b64decode(settings.PRIVACY_KEY, altchars=b'-_', validate=True)
        if len(key) != 32:
            raise ValueError
    except (ValueError, Base64Error):
        raise ImproperlyConfigured('PRIVACY_KEY 必须是 Base64 编码的 32 字节密钥。') from None
    return AESGCM(key)


class EncryptedBillText(models.TextField):
    def _associated_data(self):
        return ('bills.BillRecord.' + self.name).encode('ascii')

    def from_db_value(self, value, expression, connection):
        if not value or not value.startswith(PREFIX):
            return value
        cipher = aes_cipher()
        if cipher:
            try:
                raw = base64.b64decode(value[len(PREFIX):], validate=True)
                return cipher.decrypt(raw[:12], raw[12:], self._associated_data()).decode('utf-8')
            except (ValueError, InvalidTag):
                pass
        # Preserve the original ciphertext when an unrelated field is saved.
        return UnavailableText(value)

    def get_db_prep_save(self, value, connection):
        if isinstance(value, UnavailableText):
            return value.stored
        if isinstance(value, str) and value:
            cipher = aes_cipher()
            if cipher:
                nonce = os.urandom(12)
                sealed = cipher.encrypt(nonce, value.encode('utf-8'), self._associated_data())
                return PREFIX + base64.b64encode(nonce + sealed).decode('ascii')
            # Reserve the envelope prefix in fallback mode as well.
            if value.startswith(PREFIX):
                raise ValueError('账单文本不能以加密标识开头。')
        return super().get_db_prep_save(value, connection)
