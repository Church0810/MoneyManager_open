# core/urls.py
from django.urls import path
from . import pwa, views

urlpatterns = [
    path('favicon.ico', pwa.favicon, name='favicon'),
    path('manifest.webmanifest', pwa.manifest, name='pwa_manifest'),
    path('service-worker.js', pwa.worker, name='pwa_worker'),
    path('pwa/offline/', pwa.offline_shell, name='pwa_offline'),
    path('login/', views.login_view, name='login'),
    path('register/', views.register_view, name='register'),
    path('logout/', views.logout_view, name='logout'),

    path('dashboard/', views.dashboard_view, name='dashboard'),  # 新增仪表盘路由
    path('forget-password/', views.forget_password_step1, name='forget_password'),
    path('forget-password/verify/', views.forget_password_step2, name='forget_password_step2'),
    path('profile/', views.profile_view, name='profile'),  # 新增个人中心路由
    path('profile/update_ajax/', views.update_profile_ajax, name='update_profile_ajax'),  # 新增个人中心AJAX路由
    path('api/dashboard/data', views.dashboard_data, name='dashboard_data'),
    path('admin-panel/', views.admin_panel, name='admin_panel'),  # 新增管理员面板路由
    path('admin-panel/toggle-user/<int:user_id>/', views.toggle_user_status, name='toggle_user_status'),  # 切换用户状态
    path('admin-panel/reset-password/<int:user_id>/', views.reset_user_password, name='reset_user_password'),  # 重置密码
    path('admin-panel/delete-user/<int:user_id>/', views.delete_user_ajax, name='delete_user_ajax'),  # 删除用户
    path('admin-panel/cleanup-inactive/', views.cleanup_inactive_users_ajax, name='cleanup_inactive_users'),  # 清理不活跃用户
    path('', views.home_view, name='home'),  # 默认首页指向home_view，未登录用户可见
]