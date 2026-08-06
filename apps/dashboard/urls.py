from django.urls import path

from .views import (
    EmployeeDashboardView,
    ManagerDashboardView,
    EmployeeProductAnalyticsView,
    ManagerProductAnalyticsView,
)


urlpatterns = [
    path(
        "",
        EmployeeDashboardView.as_view(),
        name="employee-dashboard",
    ),

    path(
        "manager/",
        ManagerDashboardView.as_view(),
        name="manager-dashboard",
    ),

    path(
        "products/",
        EmployeeProductAnalyticsView.as_view(),
        name="employee-product-analytics",
    ),

    path(
        "manager/products/",
        ManagerProductAnalyticsView.as_view(),
        name="manager-product-analytics",
    ),
]