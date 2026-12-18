from datetime import date
from functools import wraps

from django.contrib import messages
from django.contrib.auth import login, logout
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from .context_processors import get_employee_profile, is_manager_user
from .forms import LeaveRequestForm, LoginForm
from .models import Department, LeaveRequest
from .services import (
    HolidayAPIError,
    LeaveValidationError,
    get_department_coverage_warnings,
    get_department_summaries,
    get_employee_portal_data,
    get_employee_quota_summaries,
    get_employees_on_leave_today,
    get_holiday_dashboard_info,
    validate_leave_request,
)


def _parse_int_param(raw_value: str | None) -> int | None:
    if not raw_value:
        return None
    try:
        return int(raw_value)
    except (TypeError, ValueError):
        return None


def manager_required(view_func):
    """Allow only HR Managers / Admins; redirect regular employees to their portal."""

    @wraps(view_func)
    @login_required
    def _wrapped(request, *args, **kwargs):
        if not is_manager_user(request.user):
            messages.warning(request, "Manager access required.")
            return redirect("employee_portal")
        return view_func(request, *args, **kwargs)

    return _wrapped


def login_view(request):
    if request.user.is_authenticated:
        return redirect("dashboard" if is_manager_user(request.user) else "employee_portal")

    next_url = request.POST.get("next") or request.GET.get("next") or ""

    if request.method == "POST":
        form = LoginForm(request, data=request.POST)
        if form.is_valid():
            user = form.get_user()
            login(request, user)
            if next_url and url_has_allowed_host_and_scheme(
                next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
            ):
                return redirect(next_url)
            return redirect("dashboard" if is_manager_user(user) else "employee_portal")
    else:
        form = LoginForm(request)

    return render(request, "leaves/login.html", {"form": form, "next": next_url})


@require_POST
def logout_view(request):
    logout(request)
    messages.info(request, "Signed out.")
    return redirect("login")


@login_required
def dashboard_view(request):
    if not is_manager_user(request.user):
        return redirect("employee_portal")

    today = date.today()
    holiday_info = get_holiday_dashboard_info()
    on_leave_today = list(get_employees_on_leave_today(today=today))
    quota_summaries = get_employee_quota_summaries(year=today.year)
    coverage_warnings = get_department_coverage_warnings(days_ahead=7)

    pending_requests_count = LeaveRequest.objects.filter(
        status=LeaveRequest.Status.PENDING
    ).count()
    affected_departments_count = len({w["department"].id for w in coverage_warnings})

    context = {
        "today": today,
        "current_year": today.year,
        "holiday_info": holiday_info,
        "on_leave_today": on_leave_today,
        "quota_summaries": quota_summaries,
        "coverage_warnings": coverage_warnings,
        "kpi": {
            "pending_requests": pending_requests_count,
            "on_leave_today": len(on_leave_today),
            "warning_count": len(coverage_warnings),
            "affected_departments": affected_departments_count,
            "total_employees": len(quota_summaries),
            "total_departments": Department.objects.count(),
        },
    }
    return render(request, "leaves/dashboard.html", context)


@login_required
def employee_portal_view(request):
    employee = get_employee_profile(request.user)
    if employee is None:
        if is_manager_user(request.user):
            return redirect("dashboard")
        return render(
            request,
            "leaves/employee_portal.html",
            {"unlinked_account": True, "current_year": date.today().year},
        )

    selected_status = request.GET.get("status", "all")
    portal = get_employee_portal_data(employee=employee, status_filter=selected_status)
    return render(
        request,
        "leaves/employee_portal.html",
        {
            "unlinked_account": False,
            "portal": portal,
            "current_year": portal["year"],
        },
    )


@login_required
def leave_create_view(request):
    manager = is_manager_user(request.user)
    locked_employee = None

    if not manager:
        locked_employee = get_employee_profile(request.user)
        if locked_employee is None:
            messages.warning(request, "Your account is not linked to an employee profile.")
            return redirect("employee_portal")

    if request.method == "POST":
        form = LeaveRequestForm(request.POST, locked_employee=locked_employee)
        if form.is_valid():
            leave_request = form.save()
            day_label = "working day" if leave_request.working_days == 1 else "working days"
            messages.success(
                request,
                f"Leave request submitted for {leave_request.employee.name} "
                f"({leave_request.start_date} to {leave_request.end_date}, "
                f"{leave_request.working_days} {day_label}) — status: Pending.",
            )
            return redirect("leave_list" if manager else "employee_portal")
    else:
        form = LeaveRequestForm(locked_employee=locked_employee)

    context = {
        "form": form,
        "today": date.today(),
        "locked_employee": locked_employee,
    }
    return render(request, "leaves/leave_form.html", context)


@manager_required
def leave_list_view(request):
    valid_statuses = {choice for choice, _ in LeaveRequest.Status.choices}
    selected_status = request.GET.get("status", "all").lower()
    if selected_status not in valid_statuses:
        selected_status = "all"

    selected_department = _parse_int_param(request.GET.get("department"))

    base_queryset = LeaveRequest.objects.select_related(
        "employee", "employee__department"
    ).order_by("-start_date", "-id")

    if selected_department is not None:
        base_queryset = base_queryset.filter(employee__department_id=selected_department)

    status_counts = {
        "all": base_queryset.count(),
        "pending": base_queryset.filter(status=LeaveRequest.Status.PENDING).count(),
        "approved": base_queryset.filter(status=LeaveRequest.Status.APPROVED).count(),
        "rejected": base_queryset.filter(status=LeaveRequest.Status.REJECTED).count(),
    }

    queryset = (
        base_queryset
        if selected_status == "all"
        else base_queryset.filter(status=selected_status)
    )

    context = {
        "leave_requests": queryset,
        "departments": Department.objects.all(),
        "selected_status": selected_status,
        "selected_department": selected_department,
        "status_choices": LeaveRequest.Status.choices,
        "status_counts": status_counts,
    }
    return render(request, "leaves/leave_list.html", context)


@require_POST
@login_required
def leave_update_status_view(request, pk: int):
    if not is_manager_user(request.user):
        return HttpResponseForbidden("Manager access required.")

    leave_request = get_object_or_404(
        LeaveRequest.objects.select_related("employee", "employee__department"),
        pk=pk,
    )

    if leave_request.status != LeaveRequest.Status.PENDING:
        messages.warning(
            request,
            f"Leave request #{leave_request.pk} for {leave_request.employee.name} is already "
            f"{leave_request.get_status_display().lower()} and cannot be modified.",
        )
        return redirect("leave_list")

    action = request.POST.get("action", "").strip().lower()

    if action in ("approve", LeaveRequest.Status.APPROVED):
        with transaction.atomic():
            try:
                working_days = validate_leave_request(
                    employee=leave_request.employee,
                    leave_type=leave_request.leave_type,
                    start_date=leave_request.start_date,
                    end_date=leave_request.end_date,
                    exclude_request_id=leave_request.pk,
                )
            except HolidayAPIError as exc:
                messages.error(request, f"Cannot approve leave request: {exc}")
                return redirect("leave_list")
            except LeaveValidationError as exc:
                for error_message in exc.errors:
                    messages.error(request, f"Cannot approve leave request: {error_message}")
                return redirect("leave_list")

            leave_request.working_days = working_days
            leave_request.status = LeaveRequest.Status.APPROVED
            leave_request.save(update_fields=["working_days", "status"])

        messages.success(
            request,
            f"Approved {leave_request.get_leave_type_display().lower()} leave for "
            f"{leave_request.employee.name} ({leave_request.start_date} to "
            f"{leave_request.end_date}, {leave_request.working_days} working day(s)).",
        )
    elif action in ("reject", LeaveRequest.Status.REJECTED):
        leave_request.status = LeaveRequest.Status.REJECTED
        leave_request.save(update_fields=["status"])
        messages.success(
            request,
            f"Rejected {leave_request.get_leave_type_display().lower()} leave for "
            f"{leave_request.employee.name} ({leave_request.start_date} to "
            f"{leave_request.end_date}).",
        )
    else:
        messages.error(request, "Invalid action requested. Choose Approve or Reject.")

    return redirect("leave_list")


@manager_required
def employee_list_view(request):
    today = date.today()
    selected_department = _parse_int_param(request.GET.get("department"))
    employee_summaries = get_employee_quota_summaries(
        year=today.year,
        department_id=selected_department,
    )

    context = {
        "employee_summaries": employee_summaries,
        "current_year": today.year,
        "departments": Department.objects.all(),
        "selected_department": selected_department,
    }
    return render(request, "leaves/employee_list.html", context)


@manager_required
def department_list_view(request):
    department_summaries = get_department_summaries(days_ahead=7)

    context = {
        "department_summaries": department_summaries,
        "today": date.today(),
    }
    return render(request, "leaves/department_list.html", context)
