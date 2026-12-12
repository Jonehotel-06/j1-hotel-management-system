from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion
import django.utils.timezone


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0041_rooms_inspection_capabilities"),
        ("rooms", "0002_roomimage"),
    ]
    operations = [
        migrations.CreateModel(
            name="RoomInspectionReport",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("inspected_at", models.DateTimeField(db_index=True, default=django.utils.timezone.now)),
                ("inspection_status", models.CharField(choices=[("CLEAR", "No issue observed"), ("ISSUE", "Issue observed"), ("UNABLE", "Unable to inspect")], db_index=True, default="CLEAR", max_length=12)),
                ("observations", models.TextField(blank=True, default="")),
                ("suspected_occupancy_discrepancy", models.BooleanField(db_index=True, default=False)),
                ("follow_up_status", models.CharField(choices=[("OPEN", "Open"), ("INVESTIGATING", "Investigating"), ("RESOLVED", "Resolved"), ("DISMISSED", "Dismissed")], db_index=True, default="OPEN", max_length=16)),
                ("idempotency_key", models.CharField(max_length=80)),
                ("reporter", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="room_inspection_reports", to=settings.AUTH_USER_MODEL)),
                ("room", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="inspection_reports", to="rooms.room")),
            ],
            options={"ordering": ["-inspected_at", "-pk"], "indexes": [models.Index(fields=["room", "follow_up_status", "-inspected_at"], name="rooms_inspect_follow_idx")],
                     "constraints": [models.UniqueConstraint(fields=("reporter", "idempotency_key"), name="unique_inspection_report_idempotency")]},
        ),
    ]
