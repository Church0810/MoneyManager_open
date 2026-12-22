from django.contrib.staticfiles import finders
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import render
from django.templatetags.static import static
from django.urls import reverse
from django.views.decorators.http import require_safe


@require_safe
def manifest(request):
    return JsonResponse({
        'id': '/', 'start_url': reverse('home'), 'scope': '/', 'display': 'standalone',
        'lang': 'zh-CN', 'name': '向钱看 · 智能记账', 'short_name': '向钱看',
        'theme_color': '#283879', 'background_color': '#f4f6ff',
        'icons': [
            {'src': static(f'pwa/icon-{size}.png'), 'sizes': f'{size}x{size}', 'type': 'image/png'}
            for size in (192, 512)
        ],
    }, content_type='application/manifest+json')


@require_safe
def worker(request):
    response = render(request, 'core/pwa_worker.js', content_type='application/javascript')
    response['Cache-Control'] = 'no-store'
    return response


@require_safe
def offline_shell(request):
    return render(request, 'core/pwa_offline.html')


@require_safe
def favicon(request):
    path = finders.find('pwa/icon-192.png')
    if not path:
        raise Http404
    return FileResponse(open(path, 'rb'), content_type='image/png')
