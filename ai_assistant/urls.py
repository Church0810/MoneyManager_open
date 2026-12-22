from django.urls import path
from . import views

app_name = 'ai_assistant'
urlpatterns = [
    path('', views.assistant_page, name='page'),
    path('extract/', views.extract_view, name='extract'),
    path('receipt/', views.receipt_view, name='receipt'),
    path('confirm/', views.confirm_view, name='confirm'),
    path('cancel/', views.cancel_view, name='cancel'),
    path('ask/', views.ask_view, name='ask'),
    path('feedback/', views.feedback_samples_view, name='feedback_samples'),
    path('feedback/<int:sample_id>/convert/', views.feedback_convert_view, name='feedback_convert'),
    path('review/', views.review_view, name='review'),
    path('review/<str:month>/<str:category>/records/', views.review_records_view, name='review_records'),
    path('suggestions/<int:suggestion_id>/records/', views.records_view, name='records'),
]
