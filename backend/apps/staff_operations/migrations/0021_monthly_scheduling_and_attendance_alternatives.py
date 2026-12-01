"""Monthly scheduling + alternative attendance (additive only).

* New tables: ShiftPattern, MonthlySchedule, MonthlyScheduleEntry,
  PublicHoliday, AttendanceSettings, AttendanceCorrection.
* Additive nullable fields on AttendanceRecord + ShiftAssignment.
* Seeds the Supervisor + Laundry Department registry rows (idempotent)
  and the AttendanceSettings singleton. No existing row is modified.
"""

import django.core.validators
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


def seed_departments_and_settings(apps, schema_editor):
    Department = apps.get_model("staff_operations", "Department")
    AttendanceSettings = apps.get_model("staff_operations", "AttendanceSettings")
    Department.objects.get_or_create(
        code="SUPERVISOR",
        defaults={
            "name": "Supervisor", "slug": "supervisor", "subdomains": ["supervisor"],
            "dashboard_path": "/dashboard/index.html", "supported_roles": ["SUPERVISOR"],
            "job_positions": ["Supervisor"],
            "description": "Departmental supervision and attendance oversight. No administrator privileges.",
            "is_active": True,
        },
    )
    Department.objects.get_or_create(
        code="LAUNDRY",
        defaults={
            "name": "Laundry", "slug": "laundry", "subdomains": ["laundry"],
            "dashboard_path": "/dashboard/index.html", "supported_roles": ["LAUNDRY"],
            "job_positions": ["Laundry Attendant"],
            "description": "Laundry operations and guest linen services.",
            "is_active": True,
        },
    )
    AttendanceSettings.objects.get_or_create(pk=1)


def reverse_seed_departments_and_settings(apps, schema_editor):
    Department = apps.get_model("staff_operations", "Department")
    AttendanceSettings = apps.get_model("staff_operations", "AttendanceSettings")
    Department.objects.filter(code__in=["SUPERVISOR", "LAUNDRY"]).delete()
    AttendanceSettings.objects.filter(pk=1).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('staff_operations', '0020_payroll_salary_adjustment'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='PublicHoliday',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('date', models.DateField(db_index=True, unique=True)),
                ('name', models.CharField(max_length=160)),
                ('is_active', models.BooleanField(db_index=True, default=True)),
            ],
            options={
                'ordering': ['date'],
            },
        ),
        migrations.AddField(
            model_name='attendancerecord',
            name='gps_accuracy_meters',
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='attendancerecord',
            name='gps_latitude',
            field=models.DecimalField(blank=True, decimal_places=7, max_digits=10, null=True),
        ),
        migrations.AddField(
            model_name='attendancerecord',
            name='gps_longitude',
            field=models.DecimalField(blank=True, decimal_places=7, max_digits=10, null=True),
        ),
        migrations.AddField(
            model_name='attendancerecord',
            name='is_manual',
            field=models.BooleanField(db_index=True, default=False, help_text='True when a manager/supervisor recorded this attendance by hand.'),
        ),
        migrations.AddField(
            model_name='attendancerecord',
            name='location_within_radius',
            field=models.BooleanField(blank=True, help_text='GPS result at clock-in. Null = GPS not used. GPS is supporting evidence, never proof of presence.', null=True),
        ),
        migrations.AddField(
            model_name='attendancerecord',
            name='recorded_by',
            field=models.ForeignKey(blank=True, help_text='Who recorded this record when it was not the staff member themselves (manager-recorded).', null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='attendance_recorded_for_others', to=settings.AUTH_USER_MODEL),
        ),
        migrations.AddField(
            model_name='attendancerecord',
            name='verification_method',
            field=models.CharField(blank=True, db_index=True, default='', help_text='SELF / GPS / FACE / FINGERPRINT / MANUAL / CORRECTION. Blank = legacy terminal record.', max_length=20),
        ),
        migrations.CreateModel(
            name='AttendanceSettings',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('enable_fingerprint', models.BooleanField(default=True, help_text='Fingerprint terminal attendance (existing reader).')),
                ('enable_face', models.BooleanField(default=False, help_text='Facial verification (descriptor matching; see README limitation).')),
                ('enable_self_attendance', models.BooleanField(default=False, help_text='Authenticated staff may clock in/out from their own device (bypasses the Receptionist Desktop rule).')),
                ('enable_gps', models.BooleanField(default=False, help_text='GPS location check on self-attendance.')),
                ('enforce_gps_radius', models.BooleanField(default=False, help_text='When on, self-attendance outside the radius is refused. When off, the distance is recorded but not enforced.')),
                ('enable_manager_record', models.BooleanField(default=True, help_text='Managers/supervisors may record attendance on behalf of staff.')),
                ('hotel_latitude', models.DecimalField(blank=True, decimal_places=7, max_digits=10, null=True)),
                ('hotel_longitude', models.DecimalField(blank=True, decimal_places=7, max_digits=10, null=True)),
                ('gps_radius_meters', models.PositiveIntegerField(default=500, validators=[django.core.validators.MinValueValidator(10), django.core.validators.MaxValueValidator(100000)])),
                ('grace_period_minutes', models.PositiveSmallIntegerField(default=10, help_text='Clock-ins within this many minutes of the scheduled start count as on time (classification only; payroll deductions stay governed by the lateness policy).', validators=[django.core.validators.MinValueValidator(0), django.core.validators.MaxValueValidator(720)])),
                ('updated_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='attendance_settings_updates', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'verbose_name': 'Attendance settings',
                'verbose_name_plural': 'Attendance settings',
            },
        ),
        migrations.CreateModel(
            name='MonthlySchedule',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('reference', models.CharField(db_index=True, max_length=64, unique=True)),
                ('title', models.CharField(blank=True, default='', max_length=160)),
                ('year', models.PositiveSmallIntegerField(db_index=True, validators=[django.core.validators.MinValueValidator(2000), django.core.validators.MaxValueValidator(2100)])),
                ('month', models.PositiveSmallIntegerField(db_index=True, validators=[django.core.validators.MinValueValidator(1), django.core.validators.MaxValueValidator(12)])),
                ('department', models.CharField(blank=True, db_index=True, default='', help_text="Blank = whole hotel. Otherwise only this department's staff.", max_length=120)),
                ('status', models.CharField(choices=[('DRAFT', 'Draft'), ('PUBLISHED', 'Published'), ('ARCHIVED', 'Archived')], db_index=True, default='DRAFT', max_length=12)),
                ('published_at', models.DateTimeField(blank=True, null=True)),
                ('notes', models.TextField(blank=True, default='')),
                ('created_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='monthly_schedules_created', to=settings.AUTH_USER_MODEL)),
                ('published_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='monthly_schedules_published', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'ordering': ['-year', '-month', '-created_at'],
            },
        ),
        migrations.AddField(
            model_name='shiftassignment',
            name='monthly_schedule',
            field=models.ForeignKey(blank=True, help_text='Set when this shift was materialised from a published monthly schedule.', null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='shift_assignments', to='staff_operations.monthlyschedule'),
        ),
        migrations.CreateModel(
            name='ShiftPattern',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('code', models.CharField(db_index=True, max_length=40, unique=True)),
                ('name', models.CharField(max_length=120)),
                ('department', models.CharField(blank=True, db_index=True, default='', help_text='Blank = available to every department.', max_length=120)),
                ('mode', models.CharField(choices=[('SIMPLE', 'Simple (N days on, M days off)'), ('CUSTOM', 'Custom WORK/OFF sequence')], db_index=True, default='SIMPLE', max_length=10)),
                ('work_days', models.PositiveSmallIntegerField(default=5, validators=[django.core.validators.MinValueValidator(1), django.core.validators.MaxValueValidator(31)])),
                ('rest_days', models.PositiveSmallIntegerField(default=2, validators=[django.core.validators.MinValueValidator(0), django.core.validators.MaxValueValidator(31)])),
                ('custom_sequence', models.JSONField(blank=True, default=list)),
                ('start_offset', models.PositiveSmallIntegerField(default=0, help_text='Days into the cycle the pattern starts on (0 = first day is a work day).', validators=[django.core.validators.MinValueValidator(0), django.core.validators.MaxValueValidator(31)])),
                ('is_active', models.BooleanField(db_index=True, default=True)),
                ('notes', models.TextField(blank=True, default='')),
                ('default_template', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='shift_patterns', to='staff_operations.shifttemplate')),
            ],
            options={
                'ordering': ['department', 'name'],
            },
        ),
        migrations.CreateModel(
            name='MonthlyScheduleEntry',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('date', models.DateField(db_index=True)),
                ('day_type', models.CharField(choices=[('WORK', 'Working day'), ('OFF', 'Off day'), ('LEAVE', 'Leave day'), ('HOLIDAY', 'Public holiday')], db_index=True, default='WORK', max_length=10)),
                ('start_time', models.TimeField(blank=True, null=True)),
                ('end_time', models.TimeField(blank=True, null=True)),
                ('department', models.CharField(blank=True, db_index=True, default='', max_length=120)),
                ('is_manual_override', models.BooleanField(db_index=True, default=False, help_text='True when a manager edited this day by hand; auto-generation preserves it.')),
                ('notes', models.TextField(blank=True, default='')),
                ('schedule', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='entries', to='staff_operations.monthlyschedule')),
                ('shift_assignment', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='schedule_entries', to='staff_operations.shiftassignment')),
                ('staff', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='schedule_entries', to=settings.AUTH_USER_MODEL)),
                ('template', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='schedule_entries', to='staff_operations.shifttemplate')),
                ('pattern', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='schedule_entries', to='staff_operations.shiftpattern')),
            ],
            options={
                'ordering': ['date', 'staff__last_name', 'staff__first_name'],
            },
        ),
        migrations.CreateModel(
            name='AttendanceCorrection',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('reference', models.CharField(db_index=True, max_length=64, unique=True)),
                ('reason', models.TextField()),
                ('before', models.JSONField(blank=True, default=dict)),
                ('after', models.JSONField(blank=True, default=dict)),
                ('status', models.CharField(choices=[('APPLIED', 'Applied'), ('REJECTED', 'Rejected')], db_index=True, default='APPLIED', max_length=12)),
                ('corrected_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='attendance_corrections_made', to=settings.AUTH_USER_MODEL)),
                ('record', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='corrections', to='staff_operations.attendancerecord')),
                ('staff', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='attendance_corrections', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'ordering': ['-created_at', '-pk'],
                'indexes': [models.Index(fields=['record', 'created_at'], name='staff_opera_record__b0508b_idx')],
            },
        ),
        migrations.AddIndex(
            model_name='monthlyschedule',
            index=models.Index(fields=['year', 'month', 'department'], name='staff_opera_year_0d7e4a_idx'),
        ),
        migrations.AddConstraint(
            model_name='monthlyschedule',
            constraint=models.UniqueConstraint(fields=('year', 'month', 'department'), name='unique_monthly_schedule_per_dept'),
        ),
        migrations.AddIndex(
            model_name='shiftpattern',
            index=models.Index(fields=['is_active', 'department'], name='staff_opera_is_acti_c17964_idx'),
        ),
        migrations.AddIndex(
            model_name='monthlyscheduleentry',
            index=models.Index(fields=['schedule', 'date'], name='staff_opera_schedul_c2df96_idx'),
        ),
        migrations.AddIndex(
            model_name='monthlyscheduleentry',
            index=models.Index(fields=['staff', 'date'], name='staff_opera_staff_i_3ae642_idx'),
        ),
        migrations.AddConstraint(
            model_name='monthlyscheduleentry',
            constraint=models.UniqueConstraint(fields=('schedule', 'staff', 'date'), name='unique_schedule_entry_per_staff_day'),
        ),

        migrations.RunPython(seed_departments_and_settings, reverse_seed_departments_and_settings),
    ]


