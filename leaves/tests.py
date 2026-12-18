from datetime import date
from unittest.mock import MagicMock, patch

import requests
from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from .forms import LeaveRequestForm
from .models import Department, Employee, LeaveRequest
from .services import (
    HOLIDAY_API_ERROR_MESSAGE,
    HolidayAPIError,
    LeaveValidationError,
    get_department_coverage_warnings,
    get_holiday_dashboard_info,
    get_public_holidays,
    get_remaining_annual_quota,
    ranges_overlap,
    validate_leave_request,
)

# Representative UK public holiday payloads (matching Nager.Date JSON schema)
MOCK_HOLIDAYS_BY_YEAR = {
    2026: [
        {"date": "2026-01-01", "name": "New Year's Day", "global": False},
        {"date": "2026-04-03", "name": "Good Friday", "global": True},
        {"date": "2026-04-06", "name": "Easter Monday", "global": False},
        {"date": "2026-05-04", "name": "Early May Bank Holiday", "global": True},
        {"date": "2026-05-25", "name": "Spring Bank Holiday", "global": True},
        {"date": "2026-12-25", "name": "Christmas Day", "global": True},
        {"date": "2026-12-28", "name": "St. Stephen's Day", "global": True},
    ],
    2027: [
        {"date": "2027-01-01", "name": "New Year's Day", "global": False},
        {"date": "2027-03-26", "name": "Good Friday", "global": True},
        {"date": "2027-03-29", "name": "Easter Monday", "global": False},
        {"date": "2027-05-03", "name": "Early May Bank Holiday", "global": True},
    ],
}


def make_mock_nager_get(holidays_by_year=None):
    """Return a side_effect callable for ``requests.get`` serving deterministic holiday JSON."""
    data_map = MOCK_HOLIDAYS_BY_YEAR if holidays_by_year is None else holidays_by_year

    def _mock_get(url, timeout=5):
        parts = url.rstrip("/").split("/")
        year = int(parts[-2])
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = data_map.get(year, [])
        return response

    return _mock_get


def make_fake_date(fixed_today: date):
    """Create a ``date`` subclass with ``today()`` pinned to ``fixed_today``."""

    class FakeDate(date):
        @classmethod
        def today(cls):
            return fixed_today

    return FakeDate


class PublicHolidayAPITests(TestCase):
    @patch("leaves.services.requests.get")
    def test_get_public_holidays_parses_date_name_and_global(self, mock_get):
        mock_get.side_effect = make_mock_nager_get()

        holidays = get_public_holidays({2026})

        mock_get.assert_called_once_with(
            "https://date.nager.at/api/v3/PublicHolidays/2026/GB",
            timeout=5,
        )
        self.assertIn(date(2026, 5, 4), holidays)
        may_holiday = holidays[date(2026, 5, 4)]
        self.assertEqual(may_holiday["date"], date(2026, 5, 4))
        self.assertEqual(may_holiday["name"], "Early May Bank Holiday")
        self.assertTrue(may_holiday["global"])

        # Non-global UK entries (e.g. New Year's Day with regional counties) are also preserved
        self.assertIn(date(2026, 1, 1), holidays)
        self.assertFalse(holidays[date(2026, 1, 1)]["global"])

    @patch("leaves.services.requests.get")
    def test_get_public_holidays_fetches_multiple_years(self, mock_get):
        mock_get.side_effect = make_mock_nager_get()

        holidays = get_public_holidays({2026, 2027})

        called_urls = [call.args[0] for call in mock_get.call_args_list]
        self.assertEqual(
            called_urls,
            [
                "https://date.nager.at/api/v3/PublicHolidays/2026/GB",
                "https://date.nager.at/api/v3/PublicHolidays/2027/GB",
            ],
        )
        self.assertIn(date(2026, 12, 25), holidays)
        self.assertIn(date(2027, 1, 1), holidays)

    @patch("leaves.services.requests.get", side_effect=requests.Timeout("Connection timed out"))
    def test_get_public_holidays_raises_on_timeout(self, mock_get):
        with self.assertRaises(HolidayAPIError) as ctx:
            get_public_holidays({2026})
        self.assertEqual(str(ctx.exception), HOLIDAY_API_ERROR_MESSAGE)

    @patch("leaves.services.requests.get")
    def test_get_public_holidays_raises_on_non_200_status(self, mock_get):
        resp = MagicMock()
        resp.status_code = 503
        mock_get.return_value = resp

        with self.assertRaises(HolidayAPIError) as ctx:
            get_public_holidays({2026})
        self.assertEqual(str(ctx.exception), HOLIDAY_API_ERROR_MESSAGE)

    @patch("leaves.services.requests.get")
    def test_get_public_holidays_raises_on_invalid_json(self, mock_get):
        resp = MagicMock()
        resp.status_code = 200
        resp.json.side_effect = ValueError("Invalid JSON")
        mock_get.return_value = resp

        with self.assertRaises(HolidayAPIError):
            get_public_holidays({2026})


class LeaveValidationRuleTests(TestCase):
    def setUp(self):
        self.engineering = Department.objects.create(name="Engineering", min_staff_present=2)
        self.emp_a = Employee.objects.create(
            name="Alice",
            department=self.engineering,
            annual_leave_quota=20,
            joining_date=date(2025, 1, 10),
        )
        self.emp_b = Employee.objects.create(
            name="Bob",
            department=self.engineering,
            annual_leave_quota=20,
            joining_date=date(2025, 2, 1),
        )
        self.emp_c = Employee.objects.create(
            name="Charlie",
            department=self.engineering,
            annual_leave_quota=20,
            joining_date=date(2025, 3, 1),
        )

    # --- 1. Working-day calculation (including cross-year spans) ---

    @patch("leaves.services.date", make_fake_date(date(2026, 3, 1)))
    @patch("leaves.services.requests.get")
    def test_working_days_excludes_weekends_and_public_holidays(self, mock_get):
        mock_get.side_effect = make_mock_nager_get()

        # Wed Apr 1 to Tue Apr 7, 2026:
        # Apr 1 (Wed, work), Apr 2 (Thu, work), Apr 3 (Good Friday, holiday),
        # Apr 4 (Sat), Apr 5 (Sun), Apr 6 (Easter Monday, holiday), Apr 7 (Tue, work) -> 3 working days
        working_days = validate_leave_request(
            self.emp_a,
            LeaveRequest.LeaveType.ANNUAL,
            date(2026, 4, 1),
            date(2026, 4, 7),
        )
        self.assertEqual(working_days, 3)

    @patch("leaves.services.date", make_fake_date(date(2026, 12, 1)))
    @patch("leaves.services.requests.get")
    def test_working_days_spanning_two_calendar_years_fetches_both_years(self, mock_get):
        mock_get.side_effect = make_mock_nager_get()

        # Wed Dec 30, 2026 to Tue Jan 5, 2027:
        # Dec 30 (work), Dec 31 (work), Jan 1 (New Year's Day, holiday),
        # Jan 2 (Sat), Jan 3 (Sun), Jan 4 (work), Jan 5 (work) -> 4 working days
        working_days = validate_leave_request(
            self.emp_a,
            LeaveRequest.LeaveType.ANNUAL,
            date(2026, 12, 30),
            date(2027, 1, 5),
        )
        self.assertEqual(working_days, 4)

        called_urls = [call.args[0] for call in mock_get.call_args_list]
        self.assertIn("https://date.nager.at/api/v3/PublicHolidays/2026/GB", called_urls)
        self.assertIn("https://date.nager.at/api/v3/PublicHolidays/2027/GB", called_urls)

    # --- 2. Date sanity checks ---

    def test_rejects_start_date_after_end_date(self):
        with self.assertRaises(LeaveValidationError) as ctx:
            validate_leave_request(
                self.emp_a,
                LeaveRequest.LeaveType.ANNUAL,
                date(2026, 6, 12),
                date(2026, 6, 10),
            )
        self.assertTrue(any("on or before" in msg.lower() for msg in ctx.exception.errors))

    def test_rejects_start_date_before_joining_date(self):
        new_hire = Employee.objects.create(
            name="Dana",
            department=self.engineering,
            annual_leave_quota=20,
            joining_date=date(2026, 7, 1),
        )
        with self.assertRaises(LeaveValidationError) as ctx:
            validate_leave_request(
                new_hire,
                LeaveRequest.LeaveType.SICK,
                date(2026, 6, 29),
                date(2026, 6, 30),
            )
        self.assertTrue(any("joining date" in msg.lower() for msg in ctx.exception.errors))

    # --- 3. Start/End weekend & public holiday restrictions ---

    @patch("leaves.services.date", make_fake_date(date(2026, 5, 1)))
    @patch("leaves.services.requests.get")
    def test_rejects_starting_or_ending_on_weekend(self, mock_get):
        mock_get.side_effect = make_mock_nager_get()

        # Start on Saturday 2026-05-09
        with self.assertRaises(LeaveValidationError) as ctx_start:
            validate_leave_request(
                self.emp_a,
                LeaveRequest.LeaveType.ANNUAL,
                date(2026, 5, 9),
                date(2026, 5, 12),
            )
        self.assertTrue(any("start on a weekend" in msg.lower() for msg in ctx_start.exception.errors))

        # End on Sunday 2026-05-10
        with self.assertRaises(LeaveValidationError) as ctx_end:
            validate_leave_request(
                self.emp_a,
                LeaveRequest.LeaveType.ANNUAL,
                date(2026, 5, 7),
                date(2026, 5, 10),
            )
        self.assertTrue(any("end on a weekend" in msg.lower() for msg in ctx_end.exception.errors))

    @patch("leaves.services.date", make_fake_date(date(2026, 4, 1)))
    @patch("leaves.services.requests.get")
    def test_rejects_starting_or_ending_on_public_holiday(self, mock_get):
        mock_get.side_effect = make_mock_nager_get()

        # Start on Early May Bank Holiday (Mon 2026-05-04)
        with self.assertRaises(LeaveValidationError) as ctx_start:
            validate_leave_request(
                self.emp_a,
                LeaveRequest.LeaveType.ANNUAL,
                date(2026, 5, 4),
                date(2026, 5, 6),
            )
        self.assertTrue(
            any("start on a public holiday" in msg.lower() for msg in ctx_start.exception.errors)
        )

        # End on Early May Bank Holiday (Mon 2026-05-04)
        with self.assertRaises(LeaveValidationError) as ctx_end:
            validate_leave_request(
                self.emp_a,
                LeaveRequest.LeaveType.ANNUAL,
                date(2026, 5, 1),
                date(2026, 5, 4),
            )
        self.assertTrue(
            any("end on a public holiday" in msg.lower() for msg in ctx_end.exception.errors)
        )

    # --- 4. Long-weekend rule (max 3 working days adjacent to a public holiday) ---

    @patch("leaves.services.date", make_fake_date(date(2026, 4, 1)))
    @patch("leaves.services.requests.get")
    def test_long_weekend_after_holiday_allows_3_and_rejects_4_working_days(self, mock_get):
        mock_get.side_effect = make_mock_nager_get()

        # Mon May 4 is Early May Bank Holiday -> Tue May 5 is first working day after it
        # 3 working days (Tue May 5 - Thu May 7): ALLOWED
        wd = validate_leave_request(
            self.emp_a,
            LeaveRequest.LeaveType.ANNUAL,
            date(2026, 5, 5),
            date(2026, 5, 7),
        )
        self.assertEqual(wd, 3)

        # 4 working days (Tue May 5 - Fri May 8): REJECTED
        with self.assertRaises(LeaveValidationError) as ctx:
            validate_leave_request(
                self.emp_a,
                LeaveRequest.LeaveType.ANNUAL,
                date(2026, 5, 5),
                date(2026, 5, 8),
            )
        self.assertTrue(any("long-weekend" in msg.lower() for msg in ctx.exception.errors))

    @patch("leaves.services.date", make_fake_date(date(2026, 4, 1)))
    @patch("leaves.services.requests.get")
    def test_long_weekend_before_holiday_allows_3_and_rejects_4_working_days(self, mock_get):
        mock_get.side_effect = make_mock_nager_get()

        # Fri May 1 is last working day before Mon May 4 holiday (Sat/Sun in between)
        # 3 working days (Wed Apr 29 - Fri May 1): ALLOWED
        wd = validate_leave_request(
            self.emp_a,
            LeaveRequest.LeaveType.ANNUAL,
            date(2026, 4, 29),
            date(2026, 5, 1),
        )
        self.assertEqual(wd, 3)

        # 4 working days (Tue Apr 28 - Fri May 1): REJECTED
        with self.assertRaises(LeaveValidationError) as ctx:
            validate_leave_request(
                self.emp_a,
                LeaveRequest.LeaveType.ANNUAL,
                date(2026, 4, 28),
                date(2026, 5, 1),
            )
        self.assertTrue(any("long-weekend" in msg.lower() for msg in ctx.exception.errors))

    @patch("leaves.services.date", make_fake_date(date(2026, 12, 1)))
    @patch("leaves.services.requests.get")
    def test_long_weekend_year_boundary_ending_dec31_checks_next_year_jan1(self, mock_get):
        mock_get.side_effect = make_mock_nager_get()

        # Dec 29, 30, 31 are only 3 working days (since Dec 28 is St Stephen's Day).
        # To test > 3 working days ending Dec 31, span Dec 24 to Dec 31:
        # Dec 24 (work), Dec 25 (holiday), Dec 26-27 (wknd), Dec 28 (holiday), Dec 29-31 (work) -> 4 working days
        with self.assertRaises(LeaveValidationError) as ctx:
            validate_leave_request(
                self.emp_a,
                LeaveRequest.LeaveType.ANNUAL,
                date(2026, 12, 24),
                date(2026, 12, 31),
            )
        self.assertTrue(any("New Year's Day" in msg for msg in ctx.exception.errors))

    @patch("leaves.services.date", make_fake_date(date(2026, 4, 1)))
    @patch("leaves.services.requests.get")
    def test_non_adjacent_to_holiday_allows_more_than_3_working_days(self, mock_get):
        mock_get.side_effect = make_mock_nager_get()

        # Mon May 4 is a holiday; Tue May 5 is a working day.
        # Starting Wed May 6 to Mon May 11 (4 working days) is NOT adjacent to May 4 -> ALLOWED.
        wd = validate_leave_request(
            self.emp_a,
            LeaveRequest.LeaveType.ANNUAL,
            date(2026, 5, 6),
            date(2026, 5, 11),
        )
        self.assertEqual(wd, 4)

    # --- 5. Notice period rules ---

    @patch("leaves.services.date", make_fake_date(date(2026, 6, 1)))
    @patch("leaves.services.requests.get")
    def test_notice_rule_annual_over_5_days_requires_14_days_notice(self, mock_get):
        mock_get.side_effect = make_mock_nager_get()

        # 6 working days with only 13 days notice (Jun 1 -> Jun 14 is Sunday, use Jun 12 = 11 days)
        with self.assertRaises(LeaveValidationError) as ctx:
            validate_leave_request(
                self.emp_a,
                LeaveRequest.LeaveType.ANNUAL,
                date(2026, 6, 12),
                date(2026, 6, 19),
            )
        self.assertTrue(any("14 days' notice" in msg for msg in ctx.exception.errors))

        # 6 working days with exactly 14 days notice (Jun 1 -> Mon Jun 15 = 14 days): ALLOWED
        wd = validate_leave_request(
            self.emp_a,
            LeaveRequest.LeaveType.ANNUAL,
            date(2026, 6, 15),
            date(2026, 6, 22),
        )
        self.assertEqual(wd, 6)

    @patch("leaves.services.date", make_fake_date(date(2026, 6, 1)))
    @patch("leaves.services.requests.get")
    def test_notice_rule_annual_5_or_fewer_days_requires_2_days_notice(self, mock_get):
        mock_get.side_effect = make_mock_nager_get()

        # 1 day notice (Jun 1 -> Tue Jun 2): REJECTED
        with self.assertRaises(LeaveValidationError) as ctx:
            validate_leave_request(
                self.emp_a,
                LeaveRequest.LeaveType.ANNUAL,
                date(2026, 6, 2),
                date(2026, 6, 4),
            )
        self.assertTrue(any("2 days' notice" in msg for msg in ctx.exception.errors))

        # Exactly 2 days notice (Jun 1 -> Wed Jun 3): ALLOWED
        wd = validate_leave_request(
            self.emp_a,
            LeaveRequest.LeaveType.ANNUAL,
            date(2026, 6, 3),
            date(2026, 6, 5),
        )
        self.assertEqual(wd, 3)

    @patch("leaves.services.date", make_fake_date(date(2026, 6, 1)))
    @patch("leaves.services.requests.get")
    def test_sick_leave_has_no_notice_rule(self, mock_get):
        mock_get.side_effect = make_mock_nager_get()

        # 0 days notice (same day Mon Jun 1) and even > 5 working days (6 days): ALLOWED
        wd = validate_leave_request(
            self.emp_a,
            LeaveRequest.LeaveType.SICK,
            date(2026, 6, 1),
            date(2026, 6, 8),
        )
        self.assertEqual(wd, 6)

    # --- 6. Annual quota rule ---

    @patch("leaves.services.date", make_fake_date(date(2026, 6, 1)))
    @patch("leaves.services.requests.get")
    def test_annual_quota_rejects_when_exceeding_remaining_balance(self, mock_get):
        mock_get.side_effect = make_mock_nager_get()

        # Use 18 of 20 annual leave days in 2026
        LeaveRequest.objects.create(
            employee=self.emp_a,
            leave_type=LeaveRequest.LeaveType.ANNUAL,
            start_date=date(2026, 2, 2),
            end_date=date(2026, 2, 25),
            working_days=18,
            status=LeaveRequest.Status.APPROVED,
        )
        # Non-approved or sick leaves must NOT reduce annual quota
        LeaveRequest.objects.create(
            employee=self.emp_a,
            leave_type=LeaveRequest.LeaveType.ANNUAL,
            start_date=date(2026, 3, 2),
            end_date=date(2026, 3, 6),
            working_days=5,
            status=LeaveRequest.Status.REJECTED,
        )
        LeaveRequest.objects.create(
            employee=self.emp_a,
            leave_type=LeaveRequest.LeaveType.SICK,
            start_date=date(2026, 3, 9),
            end_date=date(2026, 3, 11),
            working_days=3,
            status=LeaveRequest.Status.APPROVED,
        )

        self.assertEqual(get_remaining_annual_quota(self.emp_a, 2026), 2)

        # Requesting 3 working days > 2 remaining -> REJECTED
        with self.assertRaises(LeaveValidationError) as ctx:
            validate_leave_request(
                self.emp_a,
                LeaveRequest.LeaveType.ANNUAL,
                date(2026, 6, 15),
                date(2026, 6, 17),
            )
        self.assertTrue(any("insufficient annual leave quota" in msg.lower() for msg in ctx.exception.errors))

        # Requesting 2 working days == 2 remaining -> ALLOWED
        wd = validate_leave_request(
            self.emp_a,
            LeaveRequest.LeaveType.ANNUAL,
            date(2026, 6, 15),
            date(2026, 6, 16),
        )
        self.assertEqual(wd, 2)

    # --- 7. Overlap rule (inclusive dates) ---

    @patch("leaves.services.date", make_fake_date(date(2026, 6, 1)))
    @patch("leaves.services.requests.get")
    def test_overlap_rule_rejects_inclusive_and_boundary_overlaps_but_allows_non_overlapping(
        self, mock_get
    ):
        mock_get.side_effect = make_mock_nager_get()

        # Verify pure inclusive overlap formula directly
        self.assertTrue(
            ranges_overlap(date(2026, 6, 10), date(2026, 6, 12), date(2026, 6, 12), date(2026, 6, 15))
        )
        self.assertFalse(
            ranges_overlap(date(2026, 6, 10), date(2026, 6, 12), date(2026, 6, 15), date(2026, 6, 16))
        )

        # Existing approved leave: Wed Jun 10 to Fri Jun 12
        LeaveRequest.objects.create(
            employee=self.emp_a,
            leave_type=LeaveRequest.LeaveType.ANNUAL,
            start_date=date(2026, 6, 10),
            end_date=date(2026, 6, 12),
            working_days=3,
            status=LeaveRequest.Status.APPROVED,
        )

        # Single-day boundary overlap at end (Fri Jun 12 to Mon Jun 15): REJECTED
        with self.assertRaises(LeaveValidationError) as ctx_end_touch:
            validate_leave_request(
                self.emp_a,
                LeaveRequest.LeaveType.ANNUAL,
                date(2026, 6, 12),
                date(2026, 6, 15),
            )
        self.assertTrue(any("overlaps" in msg.lower() for msg in ctx_end_touch.exception.errors))

        # Single-day boundary overlap at start (Mon Jun 8 to Wed Jun 10): REJECTED
        with self.assertRaises(LeaveValidationError) as ctx_start_touch:
            validate_leave_request(
                self.emp_a,
                LeaveRequest.LeaveType.ANNUAL,
                date(2026, 6, 8),
                date(2026, 6, 10),
            )
        self.assertTrue(any("overlaps" in msg.lower() for msg in ctx_start_touch.exception.errors))

        # Non-overlapping immediately following (Mon Jun 15 to Tue Jun 16): ALLOWED
        wd = validate_leave_request(
            self.emp_a,
            LeaveRequest.LeaveType.ANNUAL,
            date(2026, 6, 15),
            date(2026, 6, 16),
        )
        self.assertEqual(wd, 2)

    # --- 8. Department coverage rule ---

    @patch("leaves.services.date", make_fake_date(date(2026, 6, 1)))
    @patch("leaves.services.requests.get")
    def test_department_coverage_rejects_if_any_day_drops_below_minimum(self, mock_get):
        mock_get.side_effect = make_mock_nager_get()

        # Engineering has 3 staff, min_staff_present = 2.
        # Bob already has approved leave on Tue Jun 16 - Wed Jun 17.
        LeaveRequest.objects.create(
            employee=self.emp_b,
            leave_type=LeaveRequest.LeaveType.ANNUAL,
            start_date=date(2026, 6, 16),
            end_date=date(2026, 6, 17),
            working_days=2,
            status=LeaveRequest.Status.APPROVED,
        )

        # Alice requests Mon Jun 15 - Thu Jun 18:
        # On Jun 16 & Jun 17: 3 total - 1 (Bob) - 1 (Alice) = 1 < 2 -> REJECTED
        with self.assertRaises(LeaveValidationError) as ctx:
            validate_leave_request(
                self.emp_a,
                LeaveRequest.LeaveType.ANNUAL,
                date(2026, 6, 15),
                date(2026, 6, 18),
            )
        combined = " ".join(ctx.exception.errors)
        self.assertIn("2026-06-16", combined)
        self.assertIn("2026-06-17", combined)
        self.assertIn("1 of 3", combined)

        # Alice requests Thu Jun 18 - Fri Jun 19 (no colleague off): 3 - 0 - 1 = 2 >= 2 -> ALLOWED
        wd = validate_leave_request(
            self.emp_a,
            LeaveRequest.LeaveType.ANNUAL,
            date(2026, 6, 18),
            date(2026, 6, 19),
        )
        self.assertEqual(wd, 2)

    # --- 9. API failure rule ---

    @patch("leaves.services.requests.get", side_effect=requests.RequestException("Network error"))
    def test_api_failure_rejects_via_service_and_form(self, mock_get):
        with self.assertRaises(HolidayAPIError) as ctx:
            validate_leave_request(
                self.emp_a,
                LeaveRequest.LeaveType.SICK,
                date(2026, 6, 15),
                date(2026, 6, 16),
            )
        self.assertEqual(str(ctx.exception), HOLIDAY_API_ERROR_MESSAGE)

        form = LeaveRequestForm(
            data={
                "employee": self.emp_a.pk,
                "leave_type": LeaveRequest.LeaveType.SICK,
                "start_date": "2026-06-15",
                "end_date": "2026-06-16",
            }
        )
        self.assertFalse(form.is_valid())
        self.assertIn(HOLIDAY_API_ERROR_MESSAGE, form.non_field_errors())


class DashboardServiceTests(TestCase):
    def setUp(self):
        self.hr = Department.objects.create(name="HR", min_staff_present=2)
        self.emp1 = Employee.objects.create(
            name="Fiona",
            department=self.hr,
            annual_leave_quota=20,
            joining_date=date(2024, 1, 1),
        )
        self.emp2 = Employee.objects.create(
            name="George",
            department=self.hr,
            annual_leave_quota=20,
            joining_date=date(2024, 1, 1),
        )
        self.emp3 = Employee.objects.create(
            name="Hannah",
            department=self.hr,
            annual_leave_quota=20,
            joining_date=date(2024, 1, 1),
        )

    @patch("leaves.services.date", make_fake_date(date(2026, 12, 18)))
    @patch("leaves.services.requests.get")
    def test_holiday_dashboard_info_fetches_next_year_when_fewer_than_3_remain(self, mock_get):
        mock_get.side_effect = make_mock_nager_get()

        info = get_holiday_dashboard_info()
        self.assertFalse(info["api_error"])
        self.assertFalse(info["is_today_holiday"])
        self.assertEqual(len(info["upcoming_holidays"]), 3)
        self.assertEqual(info["upcoming_holidays"][0]["date"], date(2026, 12, 25))
        self.assertEqual(info["upcoming_holidays"][0]["days_remaining"], 7)
        self.assertEqual(info["upcoming_holidays"][2]["date"], date(2027, 1, 1))
        self.assertEqual(info["upcoming_holidays"][2]["days_remaining"], 14)

    @patch("leaves.services.requests.get", side_effect=requests.Timeout("Timed out"))
    def test_holiday_dashboard_info_returns_api_error_flag_without_crashing(self, mock_get):
        info = get_holiday_dashboard_info()
        self.assertTrue(info["api_error"])
        self.assertEqual(info["upcoming_holidays"], [])
        self.assertEqual(info["api_error_message"], HOLIDAY_API_ERROR_MESSAGE)

    @patch("leaves.services.date", make_fake_date(date(2026, 6, 1)))
    def test_department_coverage_warnings_flags_shortfall_within_7_days(self):
        LeaveRequest.objects.create(
            employee=self.emp1,
            leave_type=LeaveRequest.LeaveType.ANNUAL,
            start_date=date(2026, 6, 3),
            end_date=date(2026, 6, 4),
            working_days=2,
            status=LeaveRequest.Status.APPROVED,
        )
        LeaveRequest.objects.create(
            employee=self.emp2,
            leave_type=LeaveRequest.LeaveType.ANNUAL,
            start_date=date(2026, 6, 4),
            end_date=date(2026, 6, 5),
            working_days=2,
            status=LeaveRequest.Status.APPROVED,
        )

        warnings = get_department_coverage_warnings(days_ahead=7)
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["department"], self.hr)
        self.assertEqual(warnings[0]["date"], date(2026, 6, 4))
        self.assertEqual(warnings[0]["present_staff"], 1)
        self.assertEqual(warnings[0]["min_staff_present"], 2)


class ViewsAndWorkflowTests(TestCase):
    def setUp(self):
        hr_group, _ = Group.objects.get_or_create(name="HR Managers")
        self.manager_user = User.objects.create_user(
            username="hr_manager",
            password="Password123!",
            is_staff=False,
        )
        self.manager_user.groups.add(hr_group)
        self.client.force_login(self.manager_user)

        self.dept = Department.objects.create(name="Operations", min_staff_present=2)
        self.emp1 = Employee.objects.create(
            name="Ian",
            department=self.dept,
            annual_leave_quota=20,
            joining_date=date(2024, 1, 1),
        )
        self.emp2 = Employee.objects.create(
            name="Jasmine",
            department=self.dept,
            annual_leave_quota=20,
            joining_date=date(2024, 1, 1),
        )
        self.emp3 = Employee.objects.create(
            name="Kevin",
            department=self.dept,
            annual_leave_quota=20,
            joining_date=date(2024, 1, 1),
        )

    @patch("leaves.services.requests.get")
    def test_all_get_views_return_http_200(self, mock_get):
        mock_get.side_effect = make_mock_nager_get()

        for url_name in ("dashboard", "leave_list", "leave_create", "employee_list", "department_list"):
            response = self.client.get(reverse(url_name))
            self.assertEqual(response.status_code, 200, f"{url_name} did not return 200")

    @patch("leaves.services.date", make_fake_date(date(2026, 6, 1)))
    @patch("leaves.services.requests.get")
    def test_submit_valid_leave_via_view_creates_pending_request(self, mock_get):
        mock_get.side_effect = make_mock_nager_get()

        response = self.client.post(
            reverse("leave_create"),
            data={
                "employee": self.emp1.pk,
                "leave_type": LeaveRequest.LeaveType.ANNUAL,
                "start_date": "2026-06-15",
                "end_date": "2026-06-17",
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertRedirects(response, reverse("leave_list"))

        created = LeaveRequest.objects.get(employee=self.emp1)
        self.assertEqual(created.working_days, 3)
        self.assertEqual(created.status, LeaveRequest.Status.PENDING)

    @patch("leaves.services.date", make_fake_date(date(2026, 6, 1)))
    @patch("leaves.services.requests.get")
    def test_submit_invalid_leave_via_view_displays_errors(self, mock_get):
        mock_get.side_effect = make_mock_nager_get()

        response = self.client.post(
            reverse("leave_create"),
            data={
                "employee": self.emp1.pk,
                "leave_type": LeaveRequest.LeaveType.ANNUAL,
                "start_date": "2026-06-06",  # Saturday
                "end_date": "2026-06-08",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Leave cannot start on a weekend")
        self.assertEqual(LeaveRequest.objects.count(), 0)

    @patch("leaves.services.date", make_fake_date(date(2026, 6, 1)))
    @patch("leaves.services.requests.get")
    def test_approve_reject_and_concurrent_coverage_revalidation(self, mock_get):
        mock_get.side_effect = make_mock_nager_get()

        # Two concurrent pending requests in a 3-staff / min-2 department on the same dates
        req1 = LeaveRequest.objects.create(
            employee=self.emp1,
            leave_type=LeaveRequest.LeaveType.ANNUAL,
            start_date=date(2026, 6, 15),
            end_date=date(2026, 6, 16),
            working_days=2,
            status=LeaveRequest.Status.PENDING,
        )
        req2 = LeaveRequest.objects.create(
            employee=self.emp2,
            leave_type=LeaveRequest.LeaveType.ANNUAL,
            start_date=date(2026, 6, 15),
            end_date=date(2026, 6, 16),
            working_days=2,
            status=LeaveRequest.Status.PENDING,
        )
        req3 = LeaveRequest.objects.create(
            employee=self.emp3,
            leave_type=LeaveRequest.LeaveType.UNPAID,
            start_date=date(2026, 6, 22),
            end_date=date(2026, 6, 23),
            working_days=2,
            status=LeaveRequest.Status.PENDING,
        )

        # GET on status endpoint is disallowed (405)
        get_resp = self.client.get(reverse("leave_update_status", args=[req1.pk]))
        self.assertEqual(get_resp.status_code, 405)

        # Approving first request succeeds (3 - 1 = 2 >= 2)
        resp1 = self.client.post(
            reverse("leave_update_status", args=[req1.pk]),
            data={"action": "approve"},
        )
        self.assertRedirects(resp1, reverse("leave_list"))
        req1.refresh_from_db()
        self.assertEqual(req1.status, LeaveRequest.Status.APPROVED)

        # Approving second overlapping request fails coverage re-check (3 - 1 - 1 = 1 < 2)
        resp2 = self.client.post(
            reverse("leave_update_status", args=[req2.pk]),
            data={"action": "approve"},
            follow=True,
        )
        self.assertRedirects(resp2, reverse("leave_list"))
        req2.refresh_from_db()
        self.assertEqual(req2.status, LeaveRequest.Status.PENDING)
        messages_text = " ".join(str(m) for m in resp2.context["messages"])
        self.assertIn("Department coverage rule violated", messages_text)

        # Rejecting third request succeeds
        resp3 = self.client.post(
            reverse("leave_update_status", args=[req3.pk]),
            data={"action": "reject"},
        )
        self.assertRedirects(resp3, reverse("leave_list"))
        req3.refresh_from_db()
        self.assertEqual(req3.status, LeaveRequest.Status.REJECTED)


class RoleAccessAndPortalTests(TestCase):
    def setUp(self):
        self.dept = Department.objects.create(name="Engineering", min_staff_present=1)
        hr_group, _ = Group.objects.get_or_create(name="HR Managers")
        self.superadmin_user = User.objects.create_superuser(
            username="sa_user",
            email="sa@example.com",
            password="Password123!",
        )
        self.manager_user = User.objects.create_user(
            username="mgr",
            password="Password123!",
            is_staff=False,
        )
        self.manager_user.groups.add(hr_group)
        self.emp1_user = User.objects.create_user(
            username="alice_u",
            password="Password123!",
            is_staff=False,
        )
        self.emp2_user = User.objects.create_user(
            username="bob_u",
            password="Password123!",
            is_staff=False,
        )
        self.emp1 = Employee.objects.create(
            user=self.emp1_user,
            name="Alice Morgan",
            department=self.dept,
            annual_leave_quota=20,
            joining_date=date(2024, 1, 1),
        )
        self.emp2 = Employee.objects.create(
            user=self.emp2_user,
            name="Bob Carter",
            department=self.dept,
            annual_leave_quota=20,
            joining_date=date(2024, 1, 1),
        )

    def test_anonymous_users_are_redirected_to_login(self):
        for url_name in (
            "dashboard",
            "employee_portal",
            "leave_list",
            "leave_create",
            "employee_list",
            "department_list",
        ):
            resp = self.client.get(reverse(url_name))
            self.assertEqual(resp.status_code, 302)
            self.assertIn(reverse("login"), resp.url)

    @patch("leaves.services.requests.get")
    def test_login_redirects_by_role_and_logout_clears_session(self, mock_get):
        mock_get.side_effect = make_mock_nager_get()

        # Employee login -> employee_portal
        emp_login = self.client.post(
            reverse("login"),
            data={"username": "alice_u", "password": "Password123!"},
        )
        self.assertRedirects(emp_login, reverse("employee_portal"))

        # Logout -> login
        logout_resp = self.client.post(reverse("logout"))
        self.assertRedirects(logout_resp, reverse("login"))

        # Manager login -> dashboard
        mgr_login = self.client.post(
            reverse("login"),
            data={"username": "mgr", "password": "Password123!"},
        )
        self.assertRedirects(mgr_login, reverse("dashboard"))

    @patch("leaves.services.requests.get")
    def test_employee_portal_shows_only_own_leaves_and_blocks_manager_routes(self, mock_get):
        mock_get.side_effect = make_mock_nager_get()

        own_leave = LeaveRequest.objects.create(
            employee=self.emp1,
            leave_type=LeaveRequest.LeaveType.ANNUAL,
            start_date=date(2026, 6, 15),
            end_date=date(2026, 6, 16),
            working_days=2,
            status=LeaveRequest.Status.PENDING,
        )
        other_leave = LeaveRequest.objects.create(
            employee=self.emp2,
            leave_type=LeaveRequest.LeaveType.SICK,
            start_date=date(2026, 7, 1),
            end_date=date(2026, 7, 2),
            working_days=2,
            status=LeaveRequest.Status.PENDING,
        )

        self.client.force_login(self.emp1_user)

        # Employee portal loads and contains only own leave
        portal_resp = self.client.get(reverse("employee_portal"))
        self.assertEqual(portal_resp.status_code, 200)
        self.assertContains(portal_resp, "15 Jun 2026")
        self.assertNotContains(portal_resp, "1 Jul 2026")

        # Manager-only routes redirect employee to employee_portal
        for url_name in ("dashboard", "leave_list", "employee_list", "department_list"):
            r = self.client.get(reverse(url_name))
            self.assertRedirects(r, reverse("employee_portal"))

        # Employee cannot approve/reject leaves (HTTP 403 Forbidden)
        forbid_resp = self.client.post(
            reverse("leave_update_status", args=[other_leave.pk]),
            data={"action": "approve"},
        )
        self.assertEqual(forbid_resp.status_code, 403)
        other_leave.refresh_from_db()
        self.assertEqual(other_leave.status, LeaveRequest.Status.PENDING)
        self.assertEqual(own_leave.status, LeaveRequest.Status.PENDING)

    @patch("leaves.services.date", make_fake_date(date(2026, 6, 1)))
    @patch("leaves.services.requests.get")
    def test_employee_leave_submission_is_locked_to_self(self, mock_get):
        mock_get.side_effect = make_mock_nager_get()

        self.client.force_login(self.emp1_user)
        # Attempt to tamper employee field with emp2.pk -> must still save for emp1!
        resp = self.client.post(
            reverse("leave_create"),
            data={
                "employee": self.emp2.pk,
                "leave_type": LeaveRequest.LeaveType.ANNUAL,
                "start_date": "2026-06-15",
                "end_date": "2026-06-16",
            },
        )
        self.assertRedirects(resp, reverse("employee_portal"))
        created = LeaveRequest.objects.get()
        self.assertEqual(created.employee, self.emp1)
        self.assertEqual(created.working_days, 2)
        self.assertEqual(created.status, LeaveRequest.Status.PENDING)

    @patch("leaves.services.requests.get")
    def test_superadmin_vs_manager_admin_panel_separation(self, mock_get):
        mock_get.side_effect = make_mock_nager_get()

        # Manager sees Manager Dashboard without Admin Panel link and cannot access /admin/
        self.client.force_login(self.manager_user)
        mgr_dash = self.client.get(reverse("dashboard"))
        self.assertEqual(mgr_dash.status_code, 200)
        self.assertNotContains(mgr_dash, "Admin Panel")
        mgr_admin = self.client.get("/admin/")
        self.assertEqual(mgr_admin.status_code, 302)
        self.assertIn("/admin/login/", mgr_admin.url)

        # Superadmin sees Admin Panel link and accesses /admin/ with HTTP 200
        self.client.force_login(self.superadmin_user)
        sa_dash = self.client.get(reverse("dashboard"))
        self.assertEqual(sa_dash.status_code, 200)
        self.assertContains(sa_dash, "Admin Panel")
        sa_admin = self.client.get("/admin/")
        self.assertEqual(sa_admin.status_code, 200)
