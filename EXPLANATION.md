# LeaveDesk — Staff Leave Management System (`EXPLANATION.md`)

## 1. Project Overview & Setup

**LeaveDesk** is a Django-based Staff Leave Management System with live UK public-holiday-aware validation, department staffing protection, and a clean matte SaaS dashboard built with Bootstrap 5.

### Architecture & Separation of Concerns

The codebase enforces strict separation between HTTP routing/presentation and business logic:

- **`config/settings.py` & `config/urls.py`**: Project configuration (`INSTALLED_APPS`, root `STATICFILES_DIRS`, configurable `HOLIDAY_COUNTRY_CODE = "GB"`) and root URL mounting.
- **`leaves/models.py`**: Core relational schema:
  - `Department` (`name`, `min_staff_present`)
  - `Employee` (`name`, `department`, `annual_leave_quota` default `20`, `joining_date`)
  - `LeaveRequest` (`employee`, `leave_type` [`annual`/`sick`/`unpaid`], `start_date`, `end_date`, `working_days`, `status` [`pending`/`approved`/`rejected`])
- **`leaves/services.py`**: Single source of truth for all external Nager.Date HTTP calls, working-day calculations, business validation rules (`validate_leave_request`), and dashboard/directory analytics.
- **`leaves/forms.py`**: `LeaveRequestForm` wraps `validate_leave_request`, surfaces `HolidayAPIError` and `LeaveValidationError` messages directly to the UI, and persists computed `working_days` with `status="pending"`.
- **`leaves/views.py` & `leaves/urls.py`**: Thin views delegating validation and aggregation to `leaves/services.py`.
- **`static/css/styles.css` & `leaves/templates/leaves/`**: Matte slate/white SaaS layout (`base.html`, `dashboard.html`, `leave_form.html`, `leave_list.html`, `employee_list.html`, `department_list.html`).
- **`leaves/management/commands/seed_data.py`**: Idempotent command populating 3 departments, 12 employees, and realistic active/upcoming/pending/rejected leave requests.

### Installation & Local Setup

```bash
# 1. Install dependencies (Django & requests)
pip install -r requirements.txt

# 2. Apply database migrations (SQLite)
python manage.py migrate

# 3. Populate sample departments, employees, and leave requests
python manage.py seed_data
# (Optional: use `python manage.py seed_data --clear` to reset and re-seed)

# 4. Run the automated unit test suite
python manage.py test

# 5. Start the development server
python manage.py runserver
```

Visit `http://127.0.0.1:8000/` to open the login screen (`http://127.0.0.1:8000/login/`).

### Role-Based Portals & Demo Credentials

`python manage.py seed_data` provisions accounts across three distinct portals while keeping all leave validation centralized in `leaves/services.py`:

| Role | Login (`username / password`) | Portal & Permissions |
|---|---|---|
| **Superadmin** | `superadmin` *(fresh seed: `admin123`)* | Full Executive Dashboard (`/`) + **Django Unfold Admin (`/admin/`)** for Departments, Employees, Quotas, Users & Groups |
| **Manager** | `manager` / `manager123` | Executive Dashboard (`/`), All Leave Requests with Approve/Reject (`/leaves/`), Employee Directory (`/employees/`), Department Coverage (`/departments/`) — `/admin/` access is blocked |
| **Employee** | `alice` / `employee123` *(all 12 employees: `<firstname>` / `employee123`)* | Personal Employee Portal (`/my-portal/`) showing only own leave balance, own request history, team status, and UK holidays; `/leaves/new/` is locked to their own profile; Approve/Reject actions return HTTP `403 Forbidden` |

---

## 2. Public Holiday API Usage

### Live Integration (`get_public_holidays` in `leaves/services.py`)

Public holidays are retrieved live using the free, keyless **Nager.Date API**:

```text
GET https://date.nager.at/api/v3/PublicHolidays/{year}/{country_code}
```

- `country_code` defaults to `settings.HOLIDAY_COUNTRY_CODE` (`"GB"`).
- Requests are made via `requests.get(url, timeout=5)`.
- From every JSON entry in the returned list, the service extracts three fields:
  - `date` — parsed into a Python `datetime.date` via `date.fromisoformat(item["date"])`.
  - `name` — official public holiday name.
  - `global` — boolean indicating whether the holiday applies nationwide (`True`) or to specific UK regions/counties (`False`). All parsed UK holiday entries are retained (because Nager.Date marks major UK bank holidays such as New Year's Day and Easter Monday with `global: false` alongside county codes), while preserving the `global` flag for dashboard presentation.

### Handling Multi-Year Spans & Year Boundaries

`get_public_holidays(years)` accepts any collection of calendar years and merges their results into a single `dict[date, dict]`:

- **Cross-year leave requests** (e.g., `2026-12-30` to `2027-01-05`) pass `set(range(start_date.year, end_date.year + 1))`, calling Nager.Date for both `2026` and `2027`.
- **Year-boundary long-weekend checks**: If `start_date` falls in early January (`Jan 1–7`), `start_date.year - 1` is also fetched; if `end_date` falls in late December (`Dec 24–31`), `end_date.year + 1` is also fetched so adjacent holidays like January 1 are accurately detected.
- **Dashboard upcoming holidays (`get_holiday_dashboard_info`)**: Fetches `today.year` first; if fewer than 3 upcoming holidays remain in the current year, it automatically fetches `today.year + 1` so the dashboard always displays the next 3 upcoming holidays with exact `days_remaining`.

### Fail-Closed Behavior on API Failure

If `requests.get` raises any `requests.RequestException` (timeout, DNS failure, connection error), returns a non-200 HTTP status, or yields invalid JSON, `get_public_holidays` raises:

```python
HolidayAPIError(
    "Public holiday API is unavailable; working days cannot be calculated "
    "and the leave request is rejected."
)
```

- **Leave Submission & Approval**: Both `LeaveRequestForm.clean()` and `leave_update_status_view` catch `HolidayAPIError` and **reject** the submission/approval—no leave is ever created or approved without verified holiday data.
- **Dashboard Resilience**: `get_holiday_dashboard_info()` catches `HolidayAPIError` and returns `api_error=True` with an explanatory message, displaying a matte warning banner instead of crashing the page.

---

## 3. Working-Day Calculation & Policy Rules

All validation lives inside `validate_leave_request(employee, leave_type, start_date, end_date, exclude_request_id=None)` in `leaves/services.py`:

### Step 1 — Date Sanity
- `start_date <= end_date` is strictly required.
- `start_date >= employee.joining_date` prevents booking leave prior to employment.

### Step 2 — Boundary Day Restrictions
- `is_weekend(d)` checks `d.weekday() >= 5` (Saturday = `5`, Sunday = `6`).
- Neither `start_date` nor `end_date` may fall on a weekend or on any date present in the fetched public holiday dictionary.

### Step 3 — Inclusive Working-Day Calculation (`calculate_working_days`)
- Iterates day-by-day from `start_date` through `end_date` inclusive.
- Increments `working_days` only when `not is_weekend(current) and current not in holiday_dates`.
- **Example (Cross-Year):** A leave from **Wed 30 Dec 2026** to **Tue 5 Jan 2027** covers 7 calendar days:
  - Dec 30 (Wed) — Working day (**1**)
  - Dec 31 (Thu) — Working day (**2**)
  - Jan 1 (Fri) — *New Year's Day (Public Holiday — excluded)*
  - Jan 2–3 (Sat–Sun) — *Weekend (excluded)*
  - Jan 4 (Mon) — Working day (**3**)
  - Jan 5 (Tue) — Working day (**4**)
  - Result: **`4` working days**.

### Step 4 — Long-Weekend Cap (Maximum 3 Working Days)
- `get_previous_working_day(start_date, holidays)` walks backward from `start_date - 1 day` until it finds a working day. If any public holiday occurs strictly between `prev_working_day` and `start_date`, then `start_date` is the **first working day after a public holiday**.
- `get_next_working_day(end_date, holidays)` walks forward from `end_date + 1 day` until it finds a working day. If any public holiday occurs strictly between `end_date` and `next_working_day`, then `end_date` is the **last working day before a public holiday**.
- When either condition holds, the request is capped at **`working_days <= 3`** (e.g., if Monday May 4 is a bank holiday, starting Tuesday May 5 or ending Friday May 1 allows at most 3 working days).

### Step 5 — Advance Notice Rules
Measured against `date.today()` via `days_notice = (start_date - today).days`:

| Leave Type | Duration | Minimum Notice Required |
|---|---|---|
| `annual` | `working_days > 5` | `14` calendar days |
| `annual` | `working_days <= 5` | `2` calendar days |
| `sick` | Any duration | No notice required |
| `unpaid` | Any duration | No notice required |

### Step 6 — Annual Quota Check
For `leave_type == "annual"`, `get_remaining_annual_quota(employee, year=start_date.year)` calculates:

$$\text{remaining\_quota} = \text{employee.annual\_leave\_quota} - \sum_{\substack{\text{approved annual} \\ \text{in } \text{start\_date.year}}} \text{working\_days}$$

If `working_days > remaining_quota`, the request is rejected. Pending, rejected, sick, and unpaid leaves do not consume annual quota.

---

## 4. Overlap Logic (Inclusive Dates)

An employee cannot have overlapping approved leaves. Two inclusive date intervals $[start_A, end_A]$ and $[start_B, end_B]$ overlap if and only if:

```python
(startA <= endB) and (startB <= endA)
```

This exact condition is implemented in `ranges_overlap(start_a, end_a, start_b, end_b)` and translated directly into the Django ORM filter:

```python
LeaveRequest.objects.filter(
    employee=employee,
    status=LeaveRequest.Status.APPROVED,
    start_date__lte=end_date,   # existing.start_date <= requested.end_date
    end_date__gte=start_date,   # requested.start_date <= existing.end_date
)
```

When re-validating an existing request (e.g., on approval), `.exclude(pk=exclude_request_id)` prevents the request from colliding with itself.

### Worked Example

Assume an employee already has an approved leave **A = Jun 10 to Jun 12**:

1. **Partial overlap — B = Jun 11 to Jun 15:**
   `Jun 10 <= Jun 15` (`True`) and `Jun 11 <= Jun 12` (`True`) → **Overlap detected (Rejected)**.
2. **Single-day boundary touch — B = Jun 12 to Jun 15:**
   `Jun 10 <= Jun 15` (`True`) and `Jun 12 <= Jun 12` (`True`) → **Overlap detected (Rejected)** because both ranges include June 12.
3. **Non-overlapping adjacent leave — B = Jun 15 to Jun 16:**
   `Jun 10 <= Jun 16` (`True`) and `Jun 15 <= Jun 12` (`False`) → **No overlap (Allowed)**.

---

## 5. Department Coverage Logic

### Day-by-Day Validation Rule

Every department defines a minimum staffing floor (`min_staff_present`). During `validate_leave_request`, the system evaluates **every single calendar day** $d \in [\text{start\_date}, \text{end\_date}]$:

1. Compute `total_staff = department.employees.count()`.
2. Fetch all `approved` leaves belonging to **other** employees in the same department that intersect `[start_date, end_date]`.
3. For each day $d$, count distinct colleagues whose approved leave covers $d$ (`approved_on_leave_that_day`).
4. Subtract both those colleagues and `1` for the requesting employee:

$$\text{present\_staff}(d) = \text{total\_staff} - \text{approved\_on\_leave\_that\_day}(d) - 1$$

5. Require $\text{present\_staff}(d) \ge \text{department.min\_staff\_present}$ on **every day**. If any day violates the floor, the error reports the exact date and staff ratio (e.g., *"Department coverage rule violated in Engineering on 2026-06-16: only 1 of 3 staff would be present (minimum required: 2)"*).

### Concurrent Pending Approval Protection

Two employees in the same department can legitimately submit pending requests for overlapping dates while neither has been approved yet. To prevent both from being approved and breaching the staffing floor, `leave_update_status_view` wraps every approval in `transaction.atomic()` and re-executes `validate_leave_request(..., exclude_request_id=leave.pk)` before setting `status = "approved"`. If approving the first request consumes the remaining coverage buffer, attempting to approve the second request fails cleanly with an error alert and keeps it `pending`.

### 7-Day Dashboard Coverage Warnings (`get_department_coverage_warnings`)

To surface upcoming staffing risks proactively on the dashboard and department directory, `get_department_coverage_warnings(days_ahead=7)` scans every calendar date from `today` through `today + 7 days` across all departments:

$$\text{present\_staff}(d) = \text{total\_staff} - \text{approved\_on\_leave\_that\_day}(d) < \text{min\_staff\_present}$$

Every shortfall day is returned with the department, exact date, employees on approved leave, present count, and required minimum so managers see alerts immediately on the dashboard.
