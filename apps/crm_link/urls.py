from django.urls import path

from . import views

urlpatterns = [
    path('settings/', views.settings_view),
    path('test/', views.test_view),
    path('sync/', views.sync_view),
    path('inbox/', views.inbox_view),
    path('inbox/<int:pk>/retry/', views.inbox_retry),
    path('problems/', views.problems_view),
    path('webhook/<uuid:key>/', views.webhook_view),
]
