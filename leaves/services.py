from __future__ import annotations

from collections.abc import Iterable
from datetime import date, timedelta

import requests
from django.conf import settings
from django.db.models import Sum

from .models import Department, Employee, LeaveRequest

NAGER_API_BASE_URL = "https://date.nager.at/api/v3/PublicHolidays"
HOLIDAY_API_ERROR_MESSAGE = (
    "Public holiday API is unavailable; working days cannot be calculated "
    "and the leave request is rejected."
)
LONG_WEEKEND_MAX_WORKING_DAYS = 3


class HolidayAPIError(Exception):
    """Raised when the Nager.Date public holiday API fails or returns invalid data."""


class LeaveValidationError(Exception):
    """Raised when a leave request violates one or more business rules."""

    def __init__(self, errors: str | Iterable[str]):
        if isinstance(errors, str):
            self.errors = [errors]
        else:
            self.errors = list(errors)
        super().__init__("; ".join(self.errors))


def get_public_holidays(
    years: int | Iterable[int],
    country_code: str | None = None,
) -> dict[date, dict]:
    """
    Fetch public holidays from the Nager.Date API for one or more calendar years.

    Returns a mapping of ``datetime.date`` -> ``{"date": date, "name": str, "global": bool}``.
    Raises ``HolidayAPIError`` if any request fails, times out, returns a non-200
    status code, or yields malformed JSON.
    """
    resolved_country = country_code or getattr(settings, "HOLIDAY_COUNTRY_CODE", "GB")
    year_set = {years} if isinstance(years, int) else set(years)

    holidays: dict[date, dict] = {}
    for year in sorted(year_set):
        url = f"{NAGER_API_BASE_URL}/{year}/{resolved_country}"
        try:
            response = requests.get(url, timeout=5)
        except requests.RequestException as exc:
            raise HolidayAPIError(HOLIDAY_API_ERROR_MESSAGE) from exc

        if response.status_code != 200:
            raise HolidayAPIError(HOLIDAY_API_ERROR_MESSAGE)

        try:
            payload = response.json()
            if not isinstance(payload, list):
                raise ValueError("Expected a JSON list from Nager.Date API.")
            for item in payload:
                holiday_date = date.fromisoformat(item["date"])
                name = str(item["name"])
                is_global = bool(item.get("global", False))

                if holiday_date in holidays:
                    existing = holidays[holiday_date]
                    existing["global"] = existing["global"] or is_global
                    existing_names = existing["name"].split(" / ")
                    if name not in existing_names:
                        existing["name"] = f"{existing['name']} / {name}"
                else:
                    holidays[holiday_date] = {
                        "date": holiday_date,
                        "name": name,
                        "global": is_global,
                    }
        except (ValueError, TypeError, KeyError) as exc:
            raise HolidayAPIError(HOLIDAY_API_ERROR_MESSAGE) from exc

    return holidays


def is_weekend(target_date: date) -> bool:
    """Return True if ``target_date`` falls on a Saturday (5) or Sunday (6)."""
    return target_date.weekday() >= 5


def is_working_day(target_date: date, holiday_dates: set[date] | dict[date, dict]) -> bool:
    """Return True if ``target_date`` is neither a weekend nor a public holiday."""
    return not is_weekend(target_date) and target_date not in holiday_dates


def calculate_working_days(
    start_date: date,
    end_date: date,
    holiday_dates: set[date] | dict[date, dict],
) -> int:
    """Count inclusive days from ``start_date`` to ``end_date`` excluding weekends and public holidays."""
    if start_date > end_date:
        return 0

    working_days = 0
    current = start_date
    while current <= end_date:
        if is_working_day(current, holiday_dates):
            working_days += 1
        current += timedelta(days=1)
    return working_days


def get_previous_working_day(
    target_date: date,
    holiday_dates: set[date] | dict[date, dict],
) -> date:
    """Find the most recent working day strictly before ``target_date``."""
    current = target_date - timedelta(days=1)
    while not is_working_day(current, holiday_dates):
        current -= timedelta(days=1)
    return current


def get_next_working_day(
    target_date: date,
    holiday_dates: set[date] | dict[date, dict],
) -> date:
    """Find the earliest working day strictly after ``target_date``."""
    current = target_date + timedelta(days=1)
    while not is_working_day(current, holiday_dates):
        current += timedelta(days=1)
    return current


def ranges_overlap(start_a: date, end_a: date, start_b: date, end_b: date) -> bool:
    """Return True if two inclusive date ranges overlap: (startA <= endB) and (startB <= endA)."""
    return (start_a <= end_b) and (start_b <= end_a)


def _holidays_strictly_between(
    earlier_date: date,
    later_date: date,
    holidays: dict[date, dict],
) -> list[dict]:
    """Return public holiday records occurring strictly between ``earlier_date`` and ``later_date``."""
    found = []
    current = earlier_date + timedelta(days=1)
    while current < later_date:
        if current in holidays:
            found.append(holidays[current])
        current += timedelta(days=1)
    return found


def get_remaining_annual_quota(
    employee: Employee,
    year: int | None = None,
    exclude_request_id: int | None = None,
) -> int:
    """Return remaining annual leave days for ``employee`` in the given calendar ``year``."""
    target_year = year if year is not None else date.today().year
    queryset = LeaveRequest.objects.filter(
        employee=employee,
        leave_type=LeaveRequest.LeaveType.ANNUAL,
        status=LeaveRequest.Status.APPROVED,
        start_date__year=target_year,
    )
    if exclude_request_id is not None:
        queryset = queryset.exclude(pk=exclude_request_id)

    used_days = queryset.aggregate(total=Sum("working_days"))["total"] or 0
    return employee.annual_leave_quota - used_days


def validate_leave_request(
    employee: Employee,
    leave_type: str,
    start_date: date,
    end_date: date,
    exclude_request_id: int | None = None,
) -> int:
    """
    Validate a proposed leave request against all business rules and live UK public holidays.

    Returns the computed ``working_days`` count if valid.
    Raises ``HolidayAPIError`` if the Nager.Date API fails.
    Raises ``LeaveValidationError`` with all violated rule messages if invalid.
    """
    # 1. Date sanity checks
    date_errors: list[str] = []
    valid_types = {choice for choice, _ in LeaveRequest.LeaveType.choices}
    if leave_type not in valid_types:
        date_errors.append(f"Invalid leave type: '{leave_type}'.")

    if start_date > end_date:
        date_errors.append("Start date must be on or before the end date.")

    if start_date < employee.joining_date:
        date_errors.append(
            f"Leave cannot start before the employee's joining date ({employee.joining_date})."
        )

    if date_errors:
        raise LeaveValidationError(date_errors)

    # 2. Live holiday fetch (handle multi-year spans + Jan 1 / Dec 31 long-weekend boundaries)
    years_to_fetch = set(range(start_date.year, end_date.year + 1))
    if start_date.month == 1 and start_date.day <= 7:
        years_to_fetch.add(start_date.year - 1)
    if end_date.month == 12 and end_date.day >= 24:
        years_to_fetch.add(end_date.year + 1)

    holidays = get_public_holidays(years_to_fetch)

    errors: list[str] = []

    # 3. Start / End boundary restrictions (cannot start or end on weekend or public holiday)
    start_is_working = True
    if is_weekend(start_date):
        start_is_working = False
        errors.append(
            f"Leave cannot start on a weekend ({start_date.strftime('%A')}, {start_date})."
        )
    elif start_date in holidays:
        start_is_working = False
        errors.append(
            f"Leave cannot start on a public holiday ({holidays[start_date]['name']}, {start_date})."
        )

    end_is_working = True
    if is_weekend(end_date):
        end_is_working = False
        errors.append(
            f"Leave cannot end on a weekend ({end_date.strftime('%A')}, {end_date})."
        )
    elif end_date in holidays:
        end_is_working = False
        errors.append(
            f"Leave cannot end on a public holiday ({holidays[end_date]['name']}, {end_date})."
        )

    # 4. Working days calculation
    working_days = calculate_working_days(start_date, end_date, holidays)
    if working_days == 0:
        errors.append("Leave request must include at least one working day.")

    # 5. Long-weekend rule
    if start_is_working and end_is_working and working_days > LONG_WEEKEND_MAX_WORKING_DAYS:
        prev_working_day = get_previous_working_day(start_date, holidays)
        holidays_before_start = _holidays_strictly_between(prev_working_day, start_date, holidays)

        next_working_day = get_next_working_day(end_date, holidays)
        holidays_after_end = _holidays_strictly_between(end_date, next_working_day, holidays)

        if holidays_before_start:
            holiday_info = holidays_before_start[-1]
            errors.append(
                f"Long-weekend rule: Leave starting on the first working day after "
                f"{holiday_info['name']} ({holiday_info['date']}) cannot exceed "
                f"{LONG_WEEKEND_MAX_WORKING_DAYS} working days (requested {working_days})."
            )
        elif holidays_after_end:
            holiday_info = holidays_after_end[0]
            errors.append(
                f"Long-weekend rule: Leave ending on the last working day before "
                f"{holiday_info['name']} ({holiday_info['date']}) cannot exceed "
                f"{LONG_WEEKEND_MAX_WORKING_DAYS} working days (requested {working_days})."
            )

    # 6. Notice rule (based on today's date)
    today = date.today()
    if leave_type == LeaveRequest.LeaveType.ANNUAL:
        days_notice = (start_date - today).days
        if working_days > 5:
            if days_notice < 14:
                errors.append(
                    f"Annual leave exceeding 5 working days requires at least 14 days' notice "
                    f"(only {days_notice} day(s) notice given)."
                )
        else:
            if days_notice < 2:
                errors.append(
                    f"Annual leave requires at least 2 days' notice "
                    f"(only {days_notice} day(s) notice given)."
                )
    # Sick leave (and unpaid leave) have no notice rule.

    # 7. Annual quota rule
    if leave_type == LeaveRequest.LeaveType.ANNUAL:
        remaining_quota = get_remaining_annual_quota(
            employee,
            year=start_date.year,
            exclude_request_id=exclude_request_id,
        )
        if working_days > remaining_quota:
            errors.append(
                f"Insufficient annual leave quota for {start_date.year}: requested "
                f"{working_days} working day(s), but only {remaining_quota} remaining."
            )

    # 8. Overlap rule against employee's own approved leaves
    employee_approved_leaves = LeaveRequest.objects.filter(
        employee=employee,
        status=LeaveRequest.Status.APPROVED,
        start_date__lte=end_date,
        end_date__gte=start_date,
    )
    if exclude_request_id is not None:
        employee_approved_leaves = employee_approved_leaves.exclude(pk=exclude_request_id)

    for existing in employee_approved_leaves:
        if ranges_overlap(existing.start_date, existing.end_date, start_date, end_date):
            errors.append(
                f"Leave overlaps with an existing approved {existing.get_leave_type_display().lower()} "
                f"leave ({existing.start_date} to {existing.end_date})."
            )

    # 9. Department coverage rule on every single day of the leave
    department = employee.department
    total_staff = department.employees.count()
    other_approved_leaves = list(
        LeaveRequest.objects.filter(
            employee__department=department,
            status=LeaveRequest.Status.APPROVED,
            start_date__lte=end_date,
            end_date__gte=start_date,
        )
        .exclude(employee=employee)
        .values("employee_id", "start_date", "end_date")
    )

    current_day = start_date
    while current_day <= end_date:
        other_employees_off = {
            lr["employee_id"]
            for lr in other_approved_leaves
            if lr["start_date"] <= current_day <= lr["end_date"]
        }
        approved_on_leave_that_day = len(other_employees_off)
        present_staff = total_staff - approved_on_leave_that_day - 1
        if present_staff < department.min_staff_present:
            errors.append(
                f"Department coverage rule violated in {department.name} on {current_day}: "
                f"only {present_staff} of {total_staff} staff would be present "
                f"(minimum required: {department.min_staff_present})."
            )
        current_day += timedelta(days=1)

    if errors:
        raise LeaveValidationError(errors)

    return working_days


def get_holiday_dashboard_info() -> dict:
    """
    Return public holiday summary for the dashboard:
    - Whether today is a public holiday (with holiday details)
    - Next 3 upcoming public holidays with ``days_remaining`` (fetching next year if needed)
    - ``api_error`` flag and message if the external API fails (never crashes the dashboard)
    """
    today = date.today()
    try:
        holidays = get_public_holidays({today.year})
        upcoming = [
            info for holiday_date, info in sorted(holidays.items()) if holiday_date > today
        ]

        if len(upcoming) < 3:
            next_year_holidays = get_public_holidays({today.year + 1})
            holidays.update(next_year_holidays)
            upcoming = [
                info for holiday_date, info in sorted(holidays.items()) if holiday_date > today
            ]

        today_holiday = holidays.get(today)
        next_three = [
            {
                "date": item["date"],
                "name": item["name"],
                "global": item["global"],
                "days_remaining": (item["date"] - today).days,
            }
            for item in upcoming[:3]
        ]

        return {
            "today": today,
            "is_today_holiday": today_holiday is not None,
            "is_today_weekend": is_weekend(today),
            "today_holiday": today_holiday,
            "upcoming_holidays": next_three,
            "api_error": False,
            "api_error_message": None,
        }
    except HolidayAPIError as exc:
        return {
            "today": today,
            "is_today_holiday": False,
            "is_today_weekend": is_weekend(today),
            "today_holiday": None,
            "upcoming_holidays": [],
            "api_error": True,
            "api_error_message": str(exc),
        }


def get_department_coverage_warnings(days_ahead: int = 7) -> list[dict]:
    """
    Check today through the next ``days_ahead`` days for every department and return
    warnings for any day where ``(total_staff - approved_on_leave_that_day) < min_staff_present``.
    """
    today = date.today()
    end_window = today + timedelta(days=days_ahead)
    departments = list(Department.objects.prefetch_related("employees").all())

    approved_leaves = list(
        LeaveRequest.objects.filter(
            status=LeaveRequest.Status.APPROVED,
            start_date__lte=end_window,
            end_date__gte=today,
        ).select_related("employee", "employee__department")
    )

    leaves_by_department: dict[int, list[LeaveRequest]] = {}
    for leave in approved_leaves:
        leaves_by_department.setdefault(leave.employee.department_id, []).append(leave)

    warnings: list[dict] = []
    for offset in range(days_ahead + 1):
        check_day = today + timedelta(days=offset)
        for dept in departments:
            total_staff = len(dept.employees.all())
            dept_leaves = leaves_by_department.get(dept.id, [])
            on_leave_by_employee = {
                lr.employee_id: lr.employee
                for lr in dept_leaves
                if lr.start_date <= check_day <= lr.end_date
            }
            on_leave_count = len(on_leave_by_employee)
            present_staff = total_staff - on_leave_count

            if present_staff < dept.min_staff_present:
                warnings.append(
                    {
                        "department": dept,
                        "date": check_day,
                        "total_staff": total_staff,
                        "on_leave_count": on_leave_count,
                        "present_staff": present_staff,
                        "min_staff_present": dept.min_staff_present,
                        "shortfall": dept.min_staff_present - present_staff,
                        "employees_on_leave": list(on_leave_by_employee.values()),
                    }
                )

    return warnings


def get_employees_on_leave_today(today: date | None = None):
    """Return approved LeaveRequest records active on ``today`` with computed ``return_date``."""
    target_day = today or date.today()
    leaves = list(
        LeaveRequest.objects.filter(
            status=LeaveRequest.Status.APPROVED,
            start_date__lte=target_day,
            end_date__gte=target_day,
        )
        .select_related("employee", "employee__department")
        .order_by("employee__department__name", "employee__name")
    )
    for leave in leaves:
        next_day = leave.end_date + timedelta(days=1)
        while is_weekend(next_day):
            next_day += timedelta(days=1)
        leave.return_date = next_day
    return leaves


def get_employee_quota_summaries(
    year: int | None = None,
    department_id: int | None = None,
) -> list[dict]:
    """Return annual leave quota usage and remaining days for employees for ``year``."""
    target_year = year if year is not None else date.today().year
    employees = Employee.objects.select_related("department").all()
    if department_id is not None:
        employees = employees.filter(department_id=department_id)

    summaries = []
    for emp in employees:
        remaining = get_remaining_annual_quota(emp, year=target_year)
        used = emp.annual_leave_quota - remaining
        used_pct = (
            min(100, max(0, round((used / emp.annual_leave_quota) * 100)))
            if emp.annual_leave_quota > 0
            else 0
        )
        summaries.append(
            {
                "employee": emp,
                "year": target_year,
                "quota": emp.annual_leave_quota,
                "used_days": used,
                "remaining_days": remaining,
                "used_pct": used_pct,
            }
        )
    return summaries


def get_department_summaries(days_ahead: int = 7) -> list[dict]:
    """
    Return staffing summary for every department: total staff, staff currently on leave
    today, currently present staff, and upcoming coverage warnings over the next ``days_ahead`` days.
    """
    today = date.today()
    departments = list(Department.objects.prefetch_related("employees").all())
    on_leave_today = list(get_employees_on_leave_today(today=today))
    warnings = get_department_coverage_warnings(days_ahead=days_ahead)

    on_leave_by_dept: dict[int, set[int]] = {}
    for leave in on_leave_today:
        on_leave_by_dept.setdefault(leave.employee.department_id, set()).add(leave.employee_id)

    warnings_by_dept: dict[int, list[dict]] = {}
    for warning in warnings:
        warnings_by_dept.setdefault(warning["department"].id, []).append(warning)

    summaries = []
    for dept in departments:
        total_staff = len(dept.employees.all())
        on_leave_today_count = len(on_leave_by_dept.get(dept.id, set()))
        present_today = total_staff - on_leave_today_count
        dept_warnings = warnings_by_dept.get(dept.id, [])
        summaries.append(
            {
                "department": dept,
                "total_staff": total_staff,
                "on_leave_today_count": on_leave_today_count,
                "present_today": present_today,
                "is_understaffed_today": present_today < dept.min_staff_present,
                "upcoming_warnings": dept_warnings,
            }
        )
    return summaries


def get_employee_portal_data(
    employee: Employee,
    year: int | None = None,
    status_filter: str = "all",
) -> dict:
    """
    Return scoped self-service dashboard data for a single logged-in employee:
    personal quota breakdown, own leave requests, status counts, holiday feed,
    and high-level department staffing status today.
    """
    today = date.today()
    target_year = year if year is not None else today.year

    remaining = get_remaining_annual_quota(employee, year=target_year)
    used = employee.annual_leave_quota - remaining
    used_pct = (
        min(100, max(0, round((used / employee.annual_leave_quota) * 100)))
        if employee.annual_leave_quota > 0
        else 0
    )

    base_requests = LeaveRequest.objects.filter(employee=employee).order_by("-start_date", "-id")
    counts = {
        "all": base_requests.count(),
        "pending": base_requests.filter(status=LeaveRequest.Status.PENDING).count(),
        "approved": base_requests.filter(status=LeaveRequest.Status.APPROVED).count(),
        "rejected": base_requests.filter(status=LeaveRequest.Status.REJECTED).count(),
    }

    valid_statuses = {choice for choice, _ in LeaveRequest.Status.choices}
    normalized_status = status_filter.lower() if status_filter else "all"
    if normalized_status not in valid_statuses:
        normalized_status = "all"

    leave_requests = (
        base_requests
        if normalized_status == "all"
        else base_requests.filter(status=normalized_status)
    )

    department = employee.department
    dept_total = department.employees.count()
    dept_off_today = (
        LeaveRequest.objects.filter(
            employee__department=department,
            status=LeaveRequest.Status.APPROVED,
            start_date__lte=today,
            end_date__gte=today,
        )
        .values("employee_id")
        .distinct()
        .count()
    )
    dept_present_today = dept_total - dept_off_today

    return {
        "today": today,
        "year": target_year,
        "employee": employee,
        "quota": employee.annual_leave_quota,
        "used_days": used,
        "remaining_days": remaining,
        "used_pct": used_pct,
        "counts": counts,
        "selected_status": normalized_status,
        "leave_requests": leave_requests,
        "holiday_info": get_holiday_dashboard_info(),
        "department_status": {
            "department": department,
            "total_staff": dept_total,
            "present_today": dept_present_today,
            "min_staff_present": department.min_staff_present,
            "is_understaffed": dept_present_today < department.min_staff_present,
        },
    }
