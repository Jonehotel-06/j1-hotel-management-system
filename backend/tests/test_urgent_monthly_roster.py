from datetime import time
from django.utils import timezone
from apps.accounts.models import User
from apps.staff_operations.models import MonthlySchedule, MonthlyScheduleEntry, MonthlyScheduleStaff, ShiftPattern, ShiftTemplate, StaffProfile
from tests.base import BaseAPITestCase
from tests.factories import make_staff

BASE = '/api/admin/staff-operations/monthly-schedules/'

class MonthlyRosterTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.manager = make_staff('roster-manager@example.test', User.Role.GENERAL_MANAGER)
        self.first = make_staff('roster-first@example.test', User.Role.HOUSEKEEPING)
        self.second = make_staff('roster-second@example.test', User.Role.LAUNDRY)
        self.other = make_staff('roster-third@example.test', User.Role.SUPERVISOR)
        self.auth(self.manager)
        today = timezone.localdate()
        response = self.client.post(BASE, {'year':today.year, 'month':today.month, 'explicit_staff':True}, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        self.reference = response.data['data']['reference']
        self.url = BASE + self.reference + '/'
        self.tpl = ShiftTemplate.objects.create(code='URG-DAY',name='Urgent Day',start_time=time(8),end_time=time(16))
        self.p21 = ShiftPattern.objects.create(code='URG21',name='Urgent 2/1',work_days=2,rest_days=1,default_template=self.tpl)
        self.p42 = ShiftPattern.objects.create(code='URG42',name='Urgent 4/2',work_days=4,rest_days=2,default_template=self.tpl)

    def change(self, action, ids, **extra):
        return self.client.post(self.url+'staff/', {'action':action,'staff_ids':ids,**extra}, format='json')

    def test_selection_overrides_generate_and_publish(self):
        self.assertEqual(self.client.post(self.url+'generate/', {}, format='json').status_code, 400)
        self.assertEqual(self.change('add',[self.first.pk, self.second.pk],pattern_id=self.p21.pk).status_code,200)
        self.assertEqual(self.change('add',[self.second.pk],pattern_id=self.p42.pk).status_code,200)
        schedule = MonthlySchedule.objects.get(reference=self.reference)
        self.assertEqual(schedule.staff_roster.count(),2)
        response=self.client.post(self.url+'generate/',{},format='json')
        self.assertEqual(response.status_code,200,response.content)
        self.assertFalse(schedule.entries.filter(staff=self.other).exists())
        first=list(schedule.entries.filter(staff=self.first).order_by('date').values_list('day_type',flat=True)[:4])
        second=list(schedule.entries.filter(staff=self.second).order_by('date').values_list('day_type',flat=True)[:4])
        self.assertEqual(first,['WORK','WORK','OFF','WORK'])
        self.assertEqual(second,['WORK','WORK','WORK','WORK'])
        entry=schedule.entries.filter(staff=self.first).first();entry.is_manual_override=True;entry.day_type='OFF';entry.save()
        self.assertEqual(self.client.post(self.url+'generate/',{},format='json').status_code,200)
        entry.refresh_from_db();self.assertEqual(entry.day_type,'OFF')
        response=self.client.post(self.url+'publish/',{},format='json')
        self.assertEqual(response.status_code,200,response.content)
        self.auth(self.first)
        response=self.client.get('/api/admin/staff-operations/my-schedule/',{'year':schedule.year,'month':schedule.month})
        self.assertEqual(response.status_code,200,response.content)
        self.assertTrue(response.data['data'])
        self.assertTrue(all(row['staff'] == self.first.pk for row in response.data['data']))
        self.assertTrue(schedule.entries.filter(staff=self.first, shift_assignment__isnull=False).exists())
        self.assertEqual(self.client.post(self.url+'staff/',{'action':'add','staff_ids':[self.other.pk]},format='json').status_code,403)

    def test_duplicate_inactive_removal_and_scope(self):
        self.assertEqual(self.change('add',[self.first.pk,self.first.pk]).status_code,400)
        self.first.is_active=False;self.first.save(update_fields=['is_active'])
        self.assertEqual(self.change('add',[self.first.pk]).status_code,400)
        self.first.is_active=True;self.first.save(update_fields=['is_active'])
        StaffProfile.objects.create(user=self.first,employee_code='URG123',employment_status=StaffProfile.EmploymentStatus.INACTIVE)
        self.assertEqual(self.change('add',[self.first.pk]).status_code,400)
        self.assertEqual(self.change('add',[self.second.pk]).status_code,200)
        self.assertEqual(self.client.post(self.url+'generate/',{},format='json').status_code,200)
        self.assertEqual(self.change('remove',[self.second.pk]).status_code,200)
        self.assertFalse(MonthlyScheduleEntry.objects.filter(schedule__reference=self.reference,staff=self.second).exists())
        self.assertFalse(MonthlyScheduleStaff.objects.filter(schedule__reference=self.reference,staff=self.second).exists())

    def test_conflict_keeps_draft_and_rolls_back_planned_shifts_then_retries(self):
        from apps.staff_operations.models import ShiftAssignment
        from apps.staff_operations.services.monthly_schedule_service import _entry_datetimes
        from apps.staff_operations.services.staff_operations_service import create_shift_assignment
        self.assertEqual(self.change('add',[self.first.pk],pattern_id=self.p21.pk).status_code,200)
        self.assertEqual(self.client.post(self.url+'generate/',{},format='json').status_code,200)
        schedule=MonthlySchedule.objects.get(reference=self.reference)
        entry=schedule.entries.filter(staff=self.first,day_type='WORK').order_by('date')[2]
        start,end=_entry_datetimes(entry)
        daily,_=create_shift_assignment(staff=self.first,actor=self.manager,planned_start_at=start,planned_end_at=end,idempotency_key='daily-conflict')
        res=self.client.post(self.url+'publish/',{},format='json')
        self.assertEqual(res.status_code,200,res.content)
        self.assertFalse(res.data['data']['published'])
        self.assertTrue(res.data['data']['conflicts'])
        schedule.refresh_from_db();self.assertEqual(schedule.status,'DRAFT')
        self.assertFalse(ShiftAssignment.objects.filter(monthly_schedule=schedule).exists())
        self.assertFalse(schedule.entries.filter(shift_assignment__isnull=False).exists())
        daily.refresh_from_db();self.assertEqual(daily.status,'SCHEDULED')
        update=self.client.patch(f'/api/admin/staff-operations/monthly-schedule-entries/{entry.pk}/',{'day_type':'OFF'},format='json')
        self.assertEqual(update.status_code,200,update.content)
        res=self.client.post(self.url+'publish/',{},format='json')
        self.assertTrue(res.data['data']['published'],res.content)
        schedule.refresh_from_db();self.assertEqual(schedule.status,'PUBLISHED')
        daily.refresh_from_db();self.assertEqual(daily.status,'SCHEDULED')

    def test_published_day_changes_create_new_valid_shift(self):
        from apps.staff_operations.models import ShiftAssignment
        self.assertEqual(self.change('add',[self.first.pk],pattern_id=self.p21.pk).status_code,200)
        self.assertEqual(self.client.post(self.url+'generate/',{},format='json').status_code,200)
        self.assertEqual(self.client.post(self.url+'publish/',{},format='json').status_code,200)
        schedule=MonthlySchedule.objects.get(reference=self.reference)
        entry=schedule.entries.filter(staff=self.first,day_type='WORK').order_by('date').first()
        previous=entry.shift_assignment
        path=f'/api/admin/staff-operations/monthly-schedule-entries/{entry.pk}/'
        res=self.client.patch(path,{'start_time':'09:00','end_time':'17:00'},format='json')
        self.assertEqual(res.status_code,200,res.content)
        entry.refresh_from_db();previous.refresh_from_db()
        self.assertEqual(previous.status,ShiftAssignment.Status.CANCELLED)
        self.assertNotEqual(entry.shift_assignment_id,previous.pk)
        self.assertEqual(entry.shift_assignment.status,ShiftAssignment.Status.SCHEDULED)
        res=self.client.patch(path,{'day_type':'OFF'},format='json');self.assertEqual(res.status_code,200,res.content)
        entry.refresh_from_db();self.assertIsNone(entry.shift_assignment_id)
        res=self.client.patch(path,{'day_type':'WORK','start_time':'10:00','end_time':'18:00'},format='json')
        self.assertEqual(res.status_code,200,res.content)
        entry.refresh_from_db();self.assertEqual(entry.shift_assignment.status,ShiftAssignment.Status.SCHEDULED)
        self.assertEqual(entry.shift_assignment.planned_start_at.astimezone(timezone.get_current_timezone()).hour,10)

    def test_department_registry_scope_and_unauthorized_roles(self):
        today=timezone.localdate()
        response=self.client.post(BASE,{'year':today.year,'month':today.month,'department':'LAUNDRY','explicit_staff':True},format='json')
        self.assertEqual(response.status_code,201,response.content)
        path=BASE+response.data['data']['reference']+'/staff/'
        response=self.client.get(path);self.assertEqual(response.status_code,200,response.content)
        rows=response.data['data']['staff']
        self.assertIn(self.second.pk,[row['id'] for row in rows])
        self.assertNotIn(self.first.pk,[row['id'] for row in rows])
        self.assertTrue(any(row['id']==self.second.pk and row['department']=='LAUNDRY' for row in rows))
        invalid=self.client.post(path,{'action':'add','staff_ids':[self.other.pk]},format='json')
        self.assertEqual(invalid.status_code,400,invalid.content)
        self.auth(self.other)
        self.assertEqual(self.client.get(path).status_code,403)
        self.assertEqual(self.client.post(path,{'action':'add','staff_ids':[self.second.pk]},format='json').status_code,403)
        self.auth(self.first)
        self.assertEqual(self.client.get(path).status_code,403)
        self.auth(make_staff('roster-admin@example.test',User.Role.ADMIN))
        self.assertEqual(self.client.post(path,{'action':'add','staff_ids':[self.second.pk]},format='json').status_code,200)

    def test_completed_published_shift_cannot_be_silently_rewritten(self):
        from apps.staff_operations.models import ShiftAssignment
        self.assertEqual(self.change('add',[self.first.pk],pattern_id=self.p21.pk).status_code,200)
        self.assertEqual(self.client.post(self.url+'generate/',{},format='json').status_code,200)
        self.assertEqual(self.client.post(self.url+'publish/',{},format='json').status_code,200)
        schedule=MonthlySchedule.objects.get(reference=self.reference)
        entry=schedule.entries.filter(staff=self.first,day_type='WORK').first()
        shift=entry.shift_assignment;shift.status=ShiftAssignment.Status.COMPLETED;shift.save(update_fields=['status'])
        res=self.client.patch(f'/api/admin/staff-operations/monthly-schedule-entries/{entry.pk}/',{'day_type':'OFF'},format='json')
        self.assertEqual(res.status_code,400,res.content)
        entry.refresh_from_db();self.assertEqual(entry.day_type,'WORK');self.assertEqual(entry.shift_assignment_id,shift.pk)
