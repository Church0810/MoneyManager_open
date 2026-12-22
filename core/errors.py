from django.shortcuts import render


ERRORS = {
    400: ('请求有误', '请检查输入或返回上一页后重试。', '检查请求格式和主机配置。'),
    403: ('无法访问此页面', '请核对登录状态与当前账号的访问权限。', '检查访问权限或 CSRF 配置。'),
    404: ('找不到页面', '请核对网址，或从首页重新进入。', '检查路由配置及资源是否存在。'),
    500: ('系统暂时无法处理请求', '请稍后重试。', '检查本地服务日志定位异常。'),
}


def error_page(request, status, *, debug=False):
    title, message, diagnostic = ERRORS[status]
    return render(request, 'core/error.html', {
        'status': status, 'title': title, 'message': message,
        'diagnostic': diagnostic if debug else '',
    }, status=status)


def bad_request(request, exception):
    return error_page(request, 400)


def permission_denied(request, exception):
    return error_page(request, 403)


def page_not_found(request, exception):
    return error_page(request, 404)


def server_error(request):
    return error_page(request, 500)


def csrf_failure(request, reason=""):
    return error_page(request, 403)
