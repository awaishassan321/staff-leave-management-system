from datetime import date

from django.contrib import messages
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from .forms import LeaveRequestForm
from .models import Department, LeaveRequest
from .services import (
    HolidayAPIError,
    LeaveValidationError,
    get_department_coverage_warnings,
    get_department_summaries,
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


def dashboard_view(request):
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


def leave_create_view(request):
    if request.method == "POST":
        form = LeaveRequestForm(request.POST)
        if form.is_valid():
            leave_request = form.save()
            day_label = "working day" if leave_request.working_days == 1 else "working days"
            messages.success(
                request,
                f"Leave request submitted for {leave_request.employee.name} "
                f"({leave_request.start_date} to {leave_request.end_date}, "
                f"{leave_request.working_days} {day_label}) — status: Pending.",
            )
            return redirect("leave_list")
    else:
        form = LeaveRequestForm()

    context = {
        "form": form,
        "today": date.today(),
    }
    return render(request, "leaves/leave_form.html", context)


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
def leave_update_status_view(request, pk: int):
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


def department_list_view(request):
    department_summaries = get_department_summaries(days_ahead=7)

    context = {
        "department_summaries": department_summaries,
        "today": date.today(),
    }
    return render(request, "leaves/department_list.html", context)
