from datetime import date, timedelta

from django.contrib.auth.models import Group, User
from django.core.management.base import BaseCommand
from django.db import transaction

from leaves.models import Department, Employee, LeaveRequest


def _prev_or_same_weekday(day: date) -> date:
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


def _next_or_same_weekday(day: date) -> date:
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


def _shift_weekdays(day: date, offset: int) -> date:
    step = 1 if offset >= 0 else -1
    remaining = abs(offset)
    current = day
    while remaining > 0:
        current += timedelta(days=step)
        if current.weekday() < 5:
            remaining -= 1
    return current


def _count_weekdays(start: date, end: date) -> int:
    total = 0
    current = start
    while current <= end:
        if current.weekday() < 5:
            total += 1
        current += timedelta(days=1)
    return total


class Command(BaseCommand):
    help = "Seed realistic departments, employees, and leave requests for development and testing."

    def add_arguments(self, parser):
        parser.add_argument(
            "--clear",
            action="store_true",
            help="Delete existing leave requests, employees, and departments before seeding.",
        )

    @transaction.atomic
    def handle(self, *args, **options):
        if options["clear"]:
            LeaveRequest.objects.all().delete()
            Employee.objects.all().delete()
            Department.objects.all().delete()
            self.stdout.write(self.style.WARNING("Cleared existing data."))

        today = date.today()

        # 1. Departments
        departments_spec = [
            ("Engineering", 3),
            ("HR", 2),
            ("Operations", 3),
        ]
        departments = {}
        dept_created = 0
        for name, min_staff in departments_spec:
            dept, created = Department.objects.get_or_create(
                name=name,
                defaults={"min_staff_present": min_staff},
            )
            departments[name] = dept
            if created:
                dept_created += 1

        # 2. Employees (12 total across 3 departments with varied joining dates)
        employees_spec = [
            # Engineering (5 staff, min_staff_present=3)
            ("Alice Morgan", "Engineering", 20, date(today.year - 3, 2, 14)),
            ("Ben Carter", "Engineering", 20, date(today.year - 2, 6, 3)),
            ("Clara Patel", "Engineering", 22, date(today.year - 1, 9, 15)),
            ("Daniel Okafor", "Engineering", 20, today - timedelta(days=180)),
            ("Eva Lindqvist", "Engineering", 20, today - timedelta(days=14)),
            # HR (3 staff, min_staff_present=2)
            ("Fiona Brooks", "HR", 20, date(today.year - 4, 4, 1)),
            ("George Vance", "HR", 20, date(today.year - 2, 11, 10)),
            ("Hannah Kim", "HR", 20, date(today.year - 1, 3, 20)),
            # Operations (4 staff, min_staff_present=3)
            ("Ian Gallagher", "Operations", 20, date(today.year - 3, 8, 5)),
            ("Jasmine Reed", "Operations", 20, date(today.year - 2, 1, 22)),
            ("Kevin Alvarez", "Operations", 18, date(today.year - 1, 5, 19)),
            ("Liam Chen", "Operations", 20, today - timedelta(days=150)),
        ]
        employees = {}
        emp_created = 0
        users_created = 0
        for name, dept_name, quota, joining_date in employees_spec:
            emp, created = Employee.objects.get_or_create(
                name=name,
                department=departments[dept_name],
                defaults={
                    "annual_leave_quota": quota,
                    "joining_date": joining_date,
                },
            )
            if created:
                emp_created += 1

            # Create and link a standard Employee portal login (first name lowercase)
            first_name, *rest = name.split(" ")
            last_name = " ".join(rest)
            username = first_name.lower()
            emp_user, u_created = User.objects.get_or_create(
                username=username,
                defaults={
                    "first_name": first_name,
                    "last_name": last_name,
                    "email": f"{username}@leavedesk.local",
                    "is_staff": False,
                    "is_superuser": False,
                },
            )
            if u_created:
                emp_user.set_password("employee123")
                emp_user.save()
                users_created += 1

            if emp.user_id != emp_user.id:
                emp.user = emp_user
                emp.save(update_fields=["user"])

            employees[name] = emp

        # 2b. Demo Superadmin & HR Manager accounts (strict 3-role separation)
        hr_group, _ = Group.objects.get_or_create(name="HR Managers")

        superadmin_user, superadmin_created = User.objects.get_or_create(
            username="superadmin",
            defaults={
                "first_name": "Super",
                "last_name": "Admin",
                "email": "superadmin@leavedesk.local",
                "is_staff": True,
                "is_superuser": True,
            },
        )
        if superadmin_created:
            superadmin_user.set_password("admin123")
            superadmin_user.save()
            users_created += 1

        manager_user, manager_created = User.objects.get_or_create(
            username="manager",
            defaults={
                "first_name": "HR",
                "last_name": "Manager",
                "email": "manager@leavedesk.local",
                "is_staff": False,
                "is_superuser": False,
            },
        )
        if manager_created:
            manager_user.set_password("manager123")
            manager_user.save()
            users_created += 1
        elif manager_user.is_staff or manager_user.is_superuser:
            manager_user.is_staff = False
            manager_user.is_superuser = False
            manager_user.save(update_fields=["is_staff", "is_superuser"])
        manager_user.groups.add(hr_group)

        # Helper anchor dates relative to today so seeded scenarios stay valid anytime
        active_start = _shift_weekdays(_prev_or_same_weekday(today), -1)
        active_end = _shift_weekdays(_next_or_same_weekday(today), 1)
        today_wd_start = _prev_or_same_weekday(today)
        today_wd_end = _next_or_same_weekday(today)

        # Upcoming weekdays strictly within the next 7 days (triggers HR coverage warning: 1 present < 2)
        upcoming_1 = _next_or_same_weekday(today + timedelta(days=1))
        upcoming_2 = _shift_weekdays(upcoming_1, 1)
        upcoming_3 = _shift_weekdays(upcoming_1, 2)

        # Past weekdays earlier in the current year (for realistic remaining quota display)
        year_start_safe = _next_or_same_weekday(date(today.year, 1, 5))

        def _past_window(days_ago: int, length_weekdays: int):
            candidate = _prev_or_same_weekday(today - timedelta(days=days_ago))
            if candidate.year < today.year:
                candidate = year_start_safe
            end = _shift_weekdays(candidate, length_weekdays - 1)
            if end >= today:
                end = _prev_or_same_weekday(today - timedelta(days=1))
                candidate = _shift_weekdays(end, -(length_weekdays - 1))
            return candidate, end

        alice_start, alice_end = _past_window(75, 5)
        clara_start, clara_end = _past_window(50, 4)
        jasmine_start, jasmine_end = _past_window(60, 5)
        fiona_past_start, fiona_past_end = _past_window(85, 3)
        liam_rej_start, liam_rej_end = _past_window(25, 4)

        # Future pending requests (outside the 7-day window)
        pending_1_start = _next_or_same_weekday(today + timedelta(days=25))
        pending_1_end = _shift_weekdays(pending_1_start, 2)
        pending_2_start = _next_or_same_weekday(today + timedelta(days=32))
        pending_2_end = _shift_weekdays(pending_2_start, 1)
        pending_3_start = _next_or_same_weekday(today + timedelta(days=38))
        pending_3_end = _shift_weekdays(pending_3_start, 1)

        # 3. Leave Requests
        leave_requests_spec = [
            # Active today (Approved)
            (
                "Ian Gallagher",
                LeaveRequest.LeaveType.ANNUAL,
                active_start,
                active_end,
                LeaveRequest.Status.APPROVED,
            ),
            (
                "Ben Carter",
                LeaveRequest.LeaveType.SICK,
                today_wd_start,
                today_wd_end,
                LeaveRequest.Status.APPROVED,
            ),
            # Within next 7 days (Approved) - 2 of 3 HR staff off -> 1 present < min 2
            (
                "Fiona Brooks",
                LeaveRequest.LeaveType.ANNUAL,
                upcoming_1,
                upcoming_2,
                LeaveRequest.Status.APPROVED,
            ),
            (
                "George Vance",
                LeaveRequest.LeaveType.ANNUAL,
                upcoming_1,
                upcoming_3,
                LeaveRequest.Status.APPROVED,
            ),
            # Earlier approved annual leaves in current year
            (
                "Alice Morgan",
                LeaveRequest.LeaveType.ANNUAL,
                alice_start,
                alice_end,
                LeaveRequest.Status.APPROVED,
            ),
            (
                "Clara Patel",
                LeaveRequest.LeaveType.ANNUAL,
                clara_start,
                clara_end,
                LeaveRequest.Status.APPROVED,
            ),
            (
                "Jasmine Reed",
                LeaveRequest.LeaveType.ANNUAL,
                jasmine_start,
                jasmine_end,
                LeaveRequest.Status.APPROVED,
            ),
            (
                "Fiona Brooks",
                LeaveRequest.LeaveType.ANNUAL,
                fiona_past_start,
                fiona_past_end,
                LeaveRequest.Status.APPROVED,
            ),
            # Pending requests
            (
                "Daniel Okafor",
                LeaveRequest.LeaveType.ANNUAL,
                pending_1_start,
                pending_1_end,
                LeaveRequest.Status.PENDING,
            ),
            (
                "Kevin Alvarez",
                LeaveRequest.LeaveType.UNPAID,
                pending_2_start,
                pending_2_end,
                LeaveRequest.Status.PENDING,
            ),
            (
                "Hannah Kim",
                LeaveRequest.LeaveType.ANNUAL,
                pending_3_start,
                pending_3_end,
                LeaveRequest.Status.PENDING,
            ),
            # Rejected request
            (
                "Liam Chen",
                LeaveRequest.LeaveType.ANNUAL,
                liam_rej_start,
                liam_rej_end,
                LeaveRequest.Status.REJECTED,
            ),
        ]

        lr_created = 0
        for emp_name, leave_type, start_dt, end_dt, status in leave_requests_spec:
            working_days = _count_weekdays(start_dt, end_dt)
            _, created = LeaveRequest.objects.get_or_create(
                employee=employees[emp_name],
                leave_type=leave_type,
                start_date=start_dt,
                end_date=end_dt,
                defaults={
                    "working_days": working_days,
                    "status": status,
                },
            )
            if created:
                lr_created += 1

        self.stdout.write(
            self.style.SUCCESS(
                f"Seed complete: {dept_created} departments, {emp_created} employees, "
                f"{users_created} user accounts, and {lr_created} leave requests created "
                f"(totals: {Department.objects.count()} departments, "
                f"{Employee.objects.count()} employees, "
                f"{LeaveRequest.objects.count()} leave requests).\n"
                "Demo logins -> Superadmin: superadmin (fresh seed: admin123) | "
                "Manager: manager/manager123 | Employee: alice/employee123"
            )
        )
