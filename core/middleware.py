# core/middleware.py
from django.conf import settings
from django.contrib import messages
from django.shortcuts import redirect
from django.utils.deprecation import MiddlewareMixin

from core.errors import ERRORS, error_page
from bills.encrypted_fields import PRIVACY_WARNING


class BillPrivacyNoticeMiddleware(MiddlewareMixin):
    def process_view(self, request, view_func, view_args, view_kwargs):
        if request.user.is_authenticated and not settings.PRIVACY_KEY:
            messages.warning(request, PRIVACY_WARNING)


class RemoveLangParameterMiddleware(MiddlewareMixin):
    """
    移除URL中的lang参数
    """
    def process_request(self, request):
        # 检查是否有lang参数
        if 'lang' in request.GET:
            # 创建新的GET参数，不包含lang
            new_get = request.GET.copy()
            new_get.pop('lang')
            
            # 构建新的URL
            new_url = request.path
            if new_get:
                new_url += '?' + new_get.urlencode()
            
            # 重定向到新的URL
            return redirect(new_url)


class ChineseDebugErrorsMiddleware(MiddlewareMixin):
    def process_response(self, request, response):
        content_type = response.get('Content-Type', '')
        if (settings.DEBUG and response.status_code in ERRORS
                and content_type.startswith('text/html')):
            localized = error_page(request, response.status_code, debug=True)
            for header, value in response.items():
                if header.lower() not in ('content-type', 'content-length', 'content-encoding'):
                    localized[header] = value
            localized.cookies = response.cookies
            return localized
        return response
