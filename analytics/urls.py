from django.urls import path
from . import views

app_name = 'analytics'

urlpatterns = [
    path('', views.analytics_dashboard, name='dashboard'),
    path('overview/', views.overview, name='overview'),
    path('imported-bills/', views.imported_bills, name='imported_bills'),
    path('financial-standard/', views.financial_standard, name='financial_standard'),
    path('api/transactions/', views.get_transactions_api, name='api_transactions'),
    path('api/update-transaction-status/', views.update_transaction_status, name='api_update_status'),
    path('api/transactions/<int:bill_id>/recommend-category/', views.recommend_transaction_category, name='api_recommend_category'),
    path('category-preferences/<int:preference_id>/approve/', views.approve_category_preference, name='approve_category_preference'),
    path('api/edit-transaction/', views.edit_transaction_api, name='api_edit_transaction'),
    path('api/ai-analysis/', views.get_ai_analysis, name='api_ai_analysis'),
]