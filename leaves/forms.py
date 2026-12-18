from django import forms

from .models import Employee, LeaveRequest
from .services import HolidayAPIError, LeaveValidationError, validate_leave_request


class LeaveRequestForm(forms.ModelForm):
    class Meta:
        model = LeaveRequest
        fields = ["employee", "leave_type", "start_date", "end_date"]
        widgets = {
            "employee": forms.Select(attrs={"class": "form-select"}),
            "leave_type": forms.Select(attrs={"class": "form-select"}),
            "start_date": forms.DateInput(
                attrs={"type": "date", "class": "form-control"},
                format="%Y-%m-%d",
            ),
            "end_date": forms.DateInput(
                attrs={"type": "date", "class": "form-control"},
                format="%Y-%m-%d",
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.calculated_working_days = None
        self.fields["employee"].queryset = Employee.objects.select_related("department").order_by(
            "name"
        )
        self.fields["employee"].empty_label = "Select an employee..."

    def clean(self):
        cleaned_data = super().clean()
        employee = cleaned_data.get("employee")
        leave_type = cleaned_data.get("leave_type")
        start_date = cleaned_data.get("start_date")
        end_date = cleaned_data.get("end_date")

        if employee and leave_type and start_date and end_date:
            try:
                working_days = validate_leave_request(
                    employee=employee,
                    leave_type=leave_type,
                    start_date=start_date,
                    end_date=end_date,
                    exclude_request_id=self.instance.pk,
                )
            except HolidayAPIError as exc:
                self.add_error(None, str(exc))
            except LeaveValidationError as exc:
                for error_message in exc.errors:
                    self.add_error(None, error_message)
            else:
                self.calculated_working_days = working_days
                self.instance.working_days = working_days

        return cleaned_data

    def save(self, commit: bool = True) -> LeaveRequest:
        instance = super().save(commit=False)
        if self.calculated_working_days is not None:
            instance.working_days = self.calculated_working_days
        if not instance.pk:
            instance.status = LeaveRequest.Status.PENDING
        if commit:
            instance.save()
        return instance
