from django.contrib import admin
from django.contrib.auth.admin import GroupAdmin as BaseGroupAdmin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.contrib.auth.models import Group, User
from django.db.models import Count
from unfold.admin import ModelAdmin
from unfold.decorators import display
from unfold.forms import AdminPasswordChangeForm, UserChangeForm, UserCreationForm

from .models import Department, Employee, LeaveRequest

admin.site.unregister(User)
admin.site.unregister(Group)


@admin.register(User)
class UserAdmin(BaseUserAdmin, ModelAdmin):
    form = UserChangeForm
    add_form = UserCreationForm
    change_password_form = AdminPasswordChangeForm


@admin.register(Group)
class GroupAdmin(BaseGroupAdmin, ModelAdmin):
    pass


@admin.register(Department)
class DepartmentAdmin(ModelAdmin):
    list_display = ("name", "min_staff_present", "employee_count")
    list_filter = ("min_staff_present",)
    search_fields = ("name",)
    ordering = ("name",)

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        return queryset.annotate(_employee_count=Count("employees"))

    @display(description="Total Staff", ordering="_employee_count")
    def employee_count(self, obj):
        return obj._employee_count


@admin.register(Employee)
class EmployeeAdmin(ModelAdmin):
    list_display = ("name", "user", "department", "annual_leave_quota", "joining_date")
    list_filter = ("department", "joining_date")
    search_fields = ("name", "user__username", "department__name")
    list_select_related = ("department", "user")
    ordering = ("name",)


@admin.register(LeaveRequest)
class LeaveRequestAdmin(ModelAdmin):
    list_display = (
        "employee",
        "department",
        "leave_type_badge",
        "start_date",
        "end_date",
        "working_days",
        "status_badge",
    )
    list_filter = ("status", "leave_type", "employee__department", "start_date")
    search_fields = ("employee__name", "employee__department__name")
    date_hierarchy = "start_date"
    list_select_related = ("employee", "employee__department")
    ordering = ("-start_date", "-id")

    @display(description="Department", ordering="employee__department__name")
    def department(self, obj):
        return obj.employee.department.name

    @display(
        description="Type",
        ordering="leave_type",
        label={
            "Annual": "info",
            "Sick": "warning",
        },
    )
    def leave_type_badge(self, obj):
        return obj.get_leave_type_display()

    @display(
        description="Status",
        ordering="status",
        label={
            "Approved": "success",
            "Pending": "warning",
            "Rejected": "danger",
        },
    )
    def status_badge(self, obj):
        return obj.get_status_display()
