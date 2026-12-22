from django.urls import path
from . import views

app_name = 'smart_suggestions'

urlpatterns = [
    path('', views.suggestion_list, name='suggestion_list'),
    path('history/', views.history_list, name='history_list'),
    path('history/<int:suggestion_id>/', views.history_detail, name='history_detail'),
    path('report/<int:suggestion_id>/records/', views.workspace_records, name='workspace_records'),
    path('api/generate/', views.generate_suggestions, name='generate_suggestions'),
    path('api/list/', views.get_suggestions, name='get_suggestions'),
    path('api/mark-read/<int:suggestion_id>/', views.mark_as_read, name='mark_as_read'),
    path('api/feedback/', views.submit_feedback, name='submit_feedback'),
    path('api/chat/', views.chat_view, name='chat_view'),
    path('api/conversation/<int:conversation_id>/manage/', views.conversation_manage, name='conversation_manage'),
]