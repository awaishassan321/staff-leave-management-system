from .models import Employee


def is_superadmin_user(user) -> bool:
    return bool(user and user.is_authenticated and user.is_superuser)


def is_manager_user(user) -> bool:
    if not user or not user.is_authenticated:
        return False
    return user.is_superuser or user.groups.filter(name="HR Managers").exists()


def get_employee_profile(user):
    if not user or not user.is_authenticated:
        return None
    try:
        return user.employee_profile
    except Employee.DoesNotExist:
        return None


def role_context(request):
    user = getattr(request, "user", None)
    superadmin = is_superadmin_user(user)
    manager = is_manager_user(user)
    employee_profile = get_employee_profile(user)

    if not user or not user.is_authenticated:
        role_label = ""
    elif superadmin:
        role_label = "Superadmin"
    elif manager:
        role_label = "Manager"
    else:
        role_label = "Employee"

    return {
        "is_superadmin": superadmin,
        "is_manager": manager,
        "user_role_label": role_label,
        "employee_profile": employee_profile,
    }
