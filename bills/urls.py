from django.urls import path
from . import privacy_views, views

app_name = 'bills'

urlpatterns = [
    path('privacy/export/', privacy_views.export_data, name='privacy_export'),
    path('privacy/delete/', privacy_views.delete_data, name='privacy_delete'),
    path('import-bill/', views.import_bill, name='import_bill'),
    path('import-bill/classification/<int:job_id>/', views.import_classification_status, name='import_classification_status'),
    path('download-template/', views.download_template, name='download_template'),
    path('manual-entry/', views.manual_entry, name='manual_entry'),
    path('delete-import-batch/', views.delete_import_batch, name='delete_import_batch'),
    path('delete/<int:bill_id>/', views.delete_bill, name='delete_bill'),
    path('batch-delete/', views.batch_delete_bills, name='batch_delete_bills'),
    path('batch-delete-by-date/', views.batch_delete_bills_by_date, name='batch_delete_bills_by_date'),
]