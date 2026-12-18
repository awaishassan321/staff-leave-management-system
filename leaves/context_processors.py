from .models import Employee


def is_manager_user(user) -> bool:
    if not user or not user.is_authenticated:
        return False
    return (
        user.is_superuser
        or user.is_staff
        or user.groups.filter(name="HR Managers").exists()
    )


def get_employee_profile(user):
    if not user or not user.is_authenticated:
        return None
    try:
        return user.employee_profile
    except Employee.DoesNotExist:
        return None


def role_context(request):
    user = getattr(request, "user", None)
    manager = is_manager_user(user)
    employee_profile = get_employee_profile(user)

    if not user or not user.is_authenticated:
        role_label = ""
    elif user.is_superuser:
        role_label = "Admin"
    elif manager:
        role_label = "HR Manager"
    else:
        role_label = "Employee"

    return {
        "is_manager": manager,
        "user_role_label": role_label,
        "employee_profile": employee_profile,
    }
