"""Add Supervisor + Laundry departments/roles (13 total). Additive only.

* No existing User, Department, Workstation or capability row is changed.
* Seeds RoleCapability grants for the two new roles from the least-privilege
  matrix in apps.accounts.capabilities (SUPERVISOR: staff.view, attendance.clock,
  attendance.manage, leave.request — never admin; LAUNDRY: guest_request.manage,
  attendance.clock, leave.request).
* Reversible: reverse removes only the rows this migration created.
"""

from django.db import migrations, models


def seed_new_role_capabilities(apps, schema_editor):
    Capability = apps.get_model("accounts", "Capability")
    RoleCapability = apps.get_model("accounts", "RoleCapability")
    grants = {
        "SUPERVISOR": ("staff.view", "attendance.clock", "attendance.manage", "leave.request"),
        "LAUNDRY": ("guest_request.manage", "attendance.clock", "leave.request"),
    }
    for role, codes in grants.items():
        for code in codes:
            capability, _ = Capability.objects.get_or_create(code=code, defaults={"name": code, "is_active": True})
            RoleCapability.objects.get_or_create(role=role, capability=capability)


def reverse_seed_new_role_capabilities(apps, schema_editor):
    RoleCapability = apps.get_model("accounts", "RoleCapability")
    RoleCapability.objects.filter(role__in=["SUPERVISOR", "LAUNDRY"]).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0038_management_tier_guest_amenity_breakfast'),
    ]

    operations = [
        migrations.AlterField(
            model_name='rolecapability',
            name='role',
            field=models.CharField(choices=[('ADMIN', 'Hotel Owner / Administrator'), ('MANAGER', 'Manager'), ('RECEPTIONIST', 'Receptionist'), ('CASHIER', 'Cashier'), ('HOUSEKEEPING', 'Housekeepers'), ('MAINTENANCE', 'Maintenance'), ('INVENTORY_CLERK', 'Inventory Clerk'), ('FRONT_DESK_SUPERVISOR', 'Front Desk Supervisor'), ('GENERAL_MANAGER', 'General Manager'), ('RESTAURANT_MANAGER', 'Restaurant Manager'), ('WAITER', 'Waiters/Waitresses'), ('BAR_MANAGER', 'Bar Manager'), ('BARTENDER', 'Bartender'), ('KITCHEN_MANAGER', 'Kitchen Manager'), ('CHEF', 'Chefs'), ('HOUSEKEEPING_MANAGER', 'Housekeeping Manager'), ('HOUSEKEEPER', 'Housekeeper'), ('MAINTENANCE_TECHNICIAN', 'Maintenance Technician'), ('ACCOUNTS_MANAGER', 'Accounts Manager'), ('ACCOUNTANT', 'Accountant'), ('HR_MANAGER', 'HR Manager'), ('HR_OFFICER', 'HR Officer'), ('SECURITY', 'Security'), ('PROCUREMENT_OFFICER', 'Admin Manager/Procurement'), ('STOREKEEPER', 'Store Keeper'), ('PORTER', 'Porters'), ('KITCHEN_ASSISTANT', 'Kitchen Assistant'), ('SUPERVISOR', 'Supervisor'), ('LAUNDRY', 'Laundry'), ('GUEST', 'Guest')], db_index=True, max_length=32),
        ),
        migrations.AlterField(
            model_name='user',
            name='role',
            field=models.CharField(choices=[('ADMIN', 'Hotel Owner / Administrator'), ('MANAGER', 'Manager'), ('RECEPTIONIST', 'Receptionist'), ('CASHIER', 'Cashier'), ('HOUSEKEEPING', 'Housekeepers'), ('MAINTENANCE', 'Maintenance'), ('INVENTORY_CLERK', 'Inventory Clerk'), ('FRONT_DESK_SUPERVISOR', 'Front Desk Supervisor'), ('GENERAL_MANAGER', 'General Manager'), ('RESTAURANT_MANAGER', 'Restaurant Manager'), ('WAITER', 'Waiters/Waitresses'), ('BAR_MANAGER', 'Bar Manager'), ('BARTENDER', 'Bartender'), ('KITCHEN_MANAGER', 'Kitchen Manager'), ('CHEF', 'Chefs'), ('HOUSEKEEPING_MANAGER', 'Housekeeping Manager'), ('HOUSEKEEPER', 'Housekeeper'), ('MAINTENANCE_TECHNICIAN', 'Maintenance Technician'), ('ACCOUNTS_MANAGER', 'Accounts Manager'), ('ACCOUNTANT', 'Accountant'), ('HR_MANAGER', 'HR Manager'), ('HR_OFFICER', 'HR Officer'), ('SECURITY', 'Security'), ('PROCUREMENT_OFFICER', 'Admin Manager/Procurement'), ('STOREKEEPER', 'Store Keeper'), ('PORTER', 'Porters'), ('KITCHEN_ASSISTANT', 'Kitchen Assistant'), ('SUPERVISOR', 'Supervisor'), ('LAUNDRY', 'Laundry'), ('GUEST', 'Guest')], db_index=True, default='RECEPTIONIST', max_length=32),
        ),
        migrations.AlterField(
            model_name='workstation',
            name='department',
            field=models.CharField(choices=[('SHARED', 'Shared'), ('MANAGEMENT', 'General Manager'), ('ACCOUNTS', 'Accountant'), ('PROCUREMENT', 'Admin Manager/Procurement'), ('KITCHEN', 'Chefs'), ('KITCHEN_ASSISTANT', 'Kitchen Assistant'), ('RESTAURANT', 'Waiters/Waitresses'), ('PORTER', 'Porters'), ('FRONT_DESK', 'Receptionist'), ('HOUSEKEEPING', 'Housekeepers'), ('INVENTORY', 'Store Keeper'), ('SECURITY', 'Security'), ('SUPERVISOR', 'Supervisor'), ('LAUNDRY', 'Laundry')], db_index=True, default='SHARED', max_length=24),
        ),

        migrations.RunPython(seed_new_role_capabilities, reverse_seed_new_role_capabilities),
    ]


