from django.urls import path

from . import views

urlpatterns = [
    path('items/<int:pk>/', views.item),
    path('hold/', views.hold),
    path('fork/', views.fork),
    path('healthcheck/', views.ok),
    path('ping/', views.ok),
]
