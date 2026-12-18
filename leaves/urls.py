from django.urls import path

from . import views

urlpatterns = [
    path("login/", views.login_view, name="login"),
    path("logout/", views.logout_view, name="logout"),
    path("", views.dashboard_view, name="dashboard"),
    path("my-portal/", views.employee_portal_view, name="employee_portal"),
    path("leaves/", views.leave_list_view, name="leave_list"),
    path("leaves/new/", views.leave_create_view, name="leave_create"),
    path("leaves/<int:pk>/status/", views.leave_update_status_view, name="leave_update_status"),
    path("employees/", views.employee_list_view, name="employee_list"),
    path("departments/", views.department_list_view, name="department_list"),
]
