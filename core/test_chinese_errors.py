from django.core.exceptions import PermissionDenied, SuspiciousOperation
from django.http import JsonResponse
from django.test import SimpleTestCase, override_settings
from django.urls import path

from MoneyManager.urls import handler400, handler403, handler404, handler500


def fail(request, status):
    failures = {400: SuspiciousOperation, 403: PermissionDenied, 500: RuntimeError}
    raise failures[status]('内部诊断内容')


def json_error(request):
    return JsonResponse({'message': '请求错误'}, status=400)


urlpatterns = [path('failure/<int:status>/', fail), path('json-error/', json_error)]


@override_settings(ROOT_URLCONF=__name__)
class ChineseErrorPageTests(SimpleTestCase):
    def setUp(self):
        self.client.raise_request_exception = False

    def test_production_error_pages_preserve_status_and_hide_internal_details(self):
        for status, title in ((400, '请求有误'), (403, '无法访问此页面'),
                              (404, '找不到页面'), (500, '系统暂时无法处理请求')):
            with self.subTest(status=status):
                response = self.client.get(f'/failure/{status}/' if status != 404 else '/missing/')
                self.assertContains(response, title, status_code=status)
                self.assertNotContains(response, '内部诊断内容', status_code=status)
                self.assertNotContains(response, '开发诊断', status_code=status)

    @override_settings(DEBUG=True)
    def test_debug_localizes_html_without_replacing_json_or_leaking_traceback(self):
        for url, status in (('/failure/400/', 400), ('/failure/403/', 403),
                            ('/missing/', 404), ('/failure/500/', 500)):
            with self.subTest(status=status):
                response = self.client.get(url)
                self.assertContains(response, '开发诊断', status_code=status)
                self.assertNotContains(response, '内部诊断内容', status_code=status)
                self.assertNotContains(response, 'Traceback', status_code=status)
        response = self.client.get('/json-error/')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {'message': '请求错误'})
