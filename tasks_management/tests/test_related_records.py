import json
from unittest.mock import patch
from uuid import uuid4

import graphene
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.db import connection
from django.test import RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from core.test_helpers import create_test_interactive_user, create_test_language, create_test_role
from individual.models import Individual, Group, GroupIndividual, IndividualDataSource, IndividualDataSourceUpload
from social_protection.apps import SocialProtectionConfig
from social_protection.models import BenefitPlan, Beneficiary, BenefitPlanDataUploadRecords, GroupBeneficiary, UserBenefitPlanAccess
from tasks_management.models import Task, TaskRecordLink
from tasks_management.related_records import (
    extract_records, filter_tasks_for_record, index_task_records, index_created_record, json_object,
    related_records_page,
)
from tasks_management.schema import Query
from tasks_management.services import TaskService


@override_settings(ROW_SECURITY=False, MODE='dev')
class TaskRelatedRecordsTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        create_test_language()
        cls.user = create_test_interactive_user(username='uat042-record-admin')
        cls.person = Individual(first_name='Alice', last_name='Banda', dob='1990-01-01')
        cls.person.save(username=cls.user.username)
        cls.plan = BenefitPlan(code='UAT042-A', name='Programme A', type='INDIVIDUAL')
        cls.plan.save(username=cls.user.username)
        cls.other_plan = BenefitPlan(code='UAT042-B', name='Programme B', type='INDIVIDUAL')
        cls.other_plan.save(username=cls.user.username)
        cls.enrolment = Beneficiary(individual=cls.person, benefit_plan=cls.plan, status='ACTIVE')
        cls.enrolment.save(username=cls.user.username)
        cls.other_enrolment = Beneficiary(individual=cls.person, benefit_plan=cls.other_plan, status='ACTIVE')
        cls.other_enrolment.save(username=cls.user.username)

    def setUp(self):
        self.config = patch.object(SocialProtectionConfig, 'enable_benefit_plan_access_control', False)
        self.config.start()
        self.addCleanup(self.config.stop)

    def task(self, source='BeneficiaryService', entity=None, **kwargs):
        if entity is not None:
            kwargs['entity'] = entity
        task = Task(source=source, benefit_plan_is_shared=True, **kwargs)
        task.save(username=self.user.username)
        return task

    def test_beneficiary_preserves_its_programme_and_distinguishes_person(self):
        task = self.task(entity=self.enrolment)
        page = related_records_page(task, self.user)
        enrolments = [r for r in page['records'] if r['kind'] == 'BENEFICIARY']
        self.assertEqual([r['id'] for r in enrolments], [str(self.enrolment.id)])
        self.assertEqual(enrolments[0]['benefit_plan_id'], str(self.plan.id))
        self.assertIn('UAT042-A', enrolments[0]['label'])
        self.assertTrue(any(r['kind'] == 'INDIVIDUAL' and r['id'] == str(self.person.id) for r in page['records']))

    def test_membership_id_is_never_used_as_person_or_household_id(self):
        household = Group(code='UAT042-H')
        household.save(username=self.user.username)
        member = GroupIndividual(group=household, individual=self.person, role='HEAD')
        member.save(username=self.user.username)
        task = self.task('GroupIndividualService', member)
        identities = {(r['kind'], r['id']) for r in related_records_page(task, self.user)['records']}
        self.assertEqual(identities, {('HOUSEHOLD', str(household.id)), ('INDIVIDUAL', str(self.person.id))})

    def test_new_household_proposal_links_existing_member_without_inventing_group(self):
        household = Group(code='UAT042-OLD')
        household.save(username=self.user.username)
        member = GroupIndividual(group=household, individual=self.person, role='HEAD')
        member.save(username=self.user.username)
        task = self.task('CreateGroupAndMoveIndividualService', data={'incoming_data': {
            'group_individual_id': str(member.id), 'code': 'proposed household',
        }})
        refs = {(r['kind'], r['record_id']) for r in extract_records(task)}
        self.assertIn(('INDIVIDUAL', str(self.person.id)), refs)
        self.assertIn(('HOUSEHOLD', str(household.id)), refs)

    def test_upload_business_plan_has_all_submitted_rows_and_excludes_other_programme(self):
        task = self.task('calcrule_attendance_grant.plan_approval', data={
            'beneficiary_type': 'Beneficiary', 'benefit_plan_id': str(self.plan.id),
            'rows': [{'id': str(self.enrolment.id)}, {'id': str(self.other_enrolment.id)}],
        })
        ids = {r['id'] for r in related_records_page(task, self.user)['records'] if r['kind'] == 'BENEFICIARY'}
        self.assertEqual(ids, {str(self.enrolment.id)})

    def test_duplicate_review_includes_every_candidate_and_paginates(self):
        task = self.task('CreateDeduplicationReviewTasksService', data={
            'ids': [str(self.enrolment.id), str(self.other_enrolment.id)],
        })
        first = related_records_page(task, self.user, limit=1)
        self.assertTrue(first['has_next_page'])
        all_records = related_records_page(task, self.user)['records']
        self.assertEqual({r['id'] for r in all_records if r['kind'] == 'BENEFICIARY'},
                         {str(self.enrolment.id), str(self.other_enrolment.id)})
        self.assertEqual(related_records_page(task, self.user, offset=1, limit=1)['records'], all_records[1:2])

    def test_record_permissions_filter_names_and_pagination_before_returning(self):
        task = self.task(entity=self.enrolment)
        with patch.object(type(self.user), 'has_perms', return_value=False):
            with patch('tasks_management.benefit_plan_access.user_has_task_group_scope', return_value=True):
                self.assertEqual(related_records_page(task, self.user), {'records': [], 'has_next_page': False})

    def test_record_row_scope_is_applied_even_when_task_is_visible(self):
        task = self.task(entity=self.enrolment)
        with patch.object(Beneficiary, 'get_queryset', side_effect=lambda query, user: query.none()):
            page = related_records_page(task, self.user)
        self.assertFalse(any(r['kind'] == 'BENEFICIARY' for r in page['records']))

    def test_task_scope_is_checked_separately_from_record_permissions(self):
        task = self.task(entity=self.enrolment)
        with patch('tasks_management.benefit_plan_access.user_has_task_group_scope', return_value=False):
            with self.assertRaises(PermissionDenied):
                related_records_page(task, self.user)

    def test_reverse_lookup_matches_exact_enrolment_and_staged_person_with_same_plan(self):
        direct = self.task(entity=self.enrolment)
        staged = self.task('import_valid_items')
        TaskRecordLink.objects.create(task=staged, kind='INDIVIDUAL', record_id=str(self.person.id),
                                      benefit_plan_id=str(self.plan.id))
        self.task(entity=self.other_enrolment)
        ids = set(filter_tasks_for_record(Task.objects.all(), self.user, 'BENEFICIARY', self.enrolment.id).values_list('id', flat=True))
        self.assertEqual(ids, {direct.id, staged.id})

    def test_snapshot_is_idempotent_and_does_not_follow_later_membership_changes(self):
        task = self.task('CreateDeduplicationReviewTasksService', data={'ids': [str(self.enrolment.id)]})
        before = list(task.record_links.values_list('kind', 'record_id', 'benefit_plan_id'))
        task.data = {'ids': [str(self.other_enrolment.id)]}
        task.save(username=self.user.username)
        index_task_records(task)
        self.assertEqual(list(task.record_links.values_list('kind', 'record_id', 'benefit_plan_id')), before)

    def test_missing_modules_stale_entities_deleted_records_and_malformed_json(self):
        task = self.task(entity=self.enrolment)
        Beneficiary.objects.filter(pk=self.enrolment.pk).update(is_deleted=True)
        self.assertFalse(any(r['kind'] == 'BENEFICIARY' for r in related_records_page(task, self.user)['records']))
        with patch('tasks_management.related_records.apps.get_model', side_effect=LookupError):
            self.assertEqual(related_records_page(task, self.user)['records'], [])
        stale = ContentType.objects.create(app_label='removed_optional_app', model='oldrecord')
        invalid = self.task('unknown', entity_type=stale, entity_id=str(uuid4()), data='not JSON')
        self.assertEqual(related_records_page(invalid, self.user)['records'], [])
        for data in ['not JSON', "{'python': 'repr'}", [], None]:
            self.assertEqual(json_object(data), {})
        self.assertEqual(json_object(json.dumps(json.dumps({'ids': []}))), {'ids': []})

    def test_backfill_is_resumable_and_does_not_write_during_read(self):
        task = self.task(entity=self.enrolment)
        task.record_links.all().delete()
        self.assertTrue(related_records_page(task, self.user)['records'])
        self.assertFalse(task.record_links.exists())
        call_command('backfill_task_record_links', task_id=str(task.pk))
        count = task.record_links.count()
        call_command('backfill_task_record_links', task_id=str(task.pk))
        self.assertEqual(task.record_links.count(), count)

    def test_graphql_contract_and_reverse_filter_preserve_task_visibility(self):
        self.task(entity=self.enrolment)
        schema = graphene.Schema(query=Query)
        request = RequestFactory().get('/graphql')
        request.user = self.user
        result = schema.execute('''query($kind: String!, $record: UUID!) {
          task(relatedRecordKind: $kind, relatedRecordId: $record) {
            edges { node { source relatedRecords(limit: 1) {
              records { kind id label benefitPlanId } hasNextPage
            } } }
          }
        }''', variable_values={'kind': 'BENEFICIARY', 'record': str(self.enrolment.pk)},
                                context_value=request)
        self.assertIsNone(result.errors)
        nodes = result.data['task']['edges']
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0]['node']['relatedRecords']['records'][0]['id'], str(self.enrolment.pk))

    def test_invalid_reverse_kind_and_uuid_are_rejected(self):
        with self.assertRaises(ValidationError):
            filter_tasks_for_record(Task.objects.all(), self.user, 'BENEFICIARY', 'not-a-uuid')
        with self.assertRaises(ValidationError):
            filter_tasks_for_record(Task.objects.all(), self.user, 'UNKNOWN', self.enrolment.id)

    def test_upload_source_snapshot_resolves_records_created_after_approval(self):
        upload = IndividualDataSourceUpload(source_name='UAT042 upload', source_type='beneficiary import')
        upload.save(username=self.user.username)
        source = IndividualDataSource(upload=upload, validations={})
        source.save(username=self.user.username)
        invalid = IndividualDataSource(upload=upload, individual=self.person,
                                       validations={'validation_errors': ['invalid row']})
        invalid.save(username=self.user.username)
        approval = BenefitPlanDataUploadRecords(data_upload=upload, benefit_plan=self.plan, workflow='import')
        approval.save(username=self.user.username)
        task = self.task('import_valid_items', approval)
        self.assertTrue(task.record_links.filter(kind='INDIVIDUAL_DATA_SOURCE', record_id=str(source.pk)).exists())
        self.assertFalse(task.record_links.filter(kind='INDIVIDUAL_DATA_SOURCE', record_id=str(invalid.pk)).exists())
        source.individual = self.person
        source.save(username=self.user.username)
        page = related_records_page(task, self.user)
        self.assertTrue(any(r['kind'] == 'BENEFICIARY' and r['id'] == str(self.enrolment.pk) for r in page['records']))
        self.assertTrue(filter_tasks_for_record(Task.objects.all(), self.user, 'BENEFICIARY', self.enrolment.pk).filter(pk=task.pk).exists())

    def test_group_enrolment_batch_freezes_household_before_worker_transfer(self):
        self.person.json_ext = {'validation_status': 'VERIFIED'}
        self.person.save(username=self.user.username)
        self.plan.type = 'GROUP'
        self.plan.save(username=self.user.username)
        household = Group(code='UAT042-G1', json_ext={'validation_status': 'VERIFIED'})
        household.save(username=self.user.username)
        other = Group(code='UAT042-G2')
        other.save(username=self.user.username)
        membership = GroupIndividual(group=household, individual=self.person, role='HEAD',
                                     recipient_type='SECONDARY', json_ext={'primary_worker': True})
        membership.save(username=self.user.username)
        # The editable recipient flag points elsewhere; it is not the worker selector.
        GroupIndividual(group=other, individual=self.person, role='HEAD',
                        recipient_type='PRIMARY').save(username=self.user.username)
        enrolment = GroupBeneficiary(group=household, benefit_plan=self.plan, status='ACTIVE')
        enrolment.save(username=self.user.username)
        upload = IndividualDataSourceUpload(source_name='Group stage', source_type='beneficiary group import')
        upload.save(username=self.user.username)
        IndividualDataSource(upload=upload, individual=self.person).save(username=self.user.username)
        approval = BenefitPlanDataUploadRecords(data_upload=upload, benefit_plan=self.plan, workflow='group import')
        approval.save(username=self.user.username)
        task = self.task('import_valid_items', approval)
        membership.group = other
        membership.save(username=self.user.username)
        self.assertTrue(filter_tasks_for_record(Task.objects.all(), self.user, 'GROUP_BENEFICIARY', enrolment.pk).filter(pk=task.pk).exists())
        groups = {r['id'] for r in related_records_page(task, self.user)['records'] if r['kind'] == 'HOUSEHOLD'}
        self.assertIn(str(household.pk), groups)
        self.assertNotIn(str(other.pk), groups)

    def test_newly_created_record_is_added_without_replacing_approval_entity(self):
        task = self.task('CreateGroupAndMoveIndividualService', data={'incoming_data': {'code': 'new household'}})
        household = Group(code='UAT042-NEW')
        household.save(username=self.user.username)
        index_created_record(task.pk, Group, household.pk)
        task.refresh_from_db()
        self.assertIsNone(task.entity_id)
        self.assertTrue(task.record_links.filter(kind='HOUSEHOLD', record_id=str(household.pk), relationship='result').exists())

    def test_navigation_ids_match_the_registered_graphql_types(self):
        # The assembly imports owning modules' GraphQL types when building its schema.
        from social_protection import gql_queries  # noqa: F401
        from graphql_relay import from_global_id
        task = self.task(entity=self.enrolment)
        record = next(r for r in related_records_page(task, self.user)['records'] if r['kind'] == 'BENEFICIARY')
        self.assertEqual(from_global_id(record['navigation_id']), ('BeneficiaryGQLType', str(self.enrolment.pk)))
        self.assertEqual(from_global_id(record['benefit_plan_navigation_id']), ('BenefitPlanGQLType', str(self.plan.pk)))

    def test_empty_entity_selection_never_expands_to_all_tasks(self):
        self.task(entity=self.enrolment)
        request = RequestFactory().get('/graphql')
        request.user = self.user
        result = graphene.Schema(query=Query).execute('{ task(entityIds: []) { totalCount } }', context_value=request)
        self.assertIsNone(result.errors)
        self.assertEqual(result.data['task']['totalCount'], 0)

    def test_above_limit_legacy_payload_keeps_parent_payroll_link(self):
        from payroll.models import Payroll, BenefitConsumption, PayrollBenefitConsumption
        payroll = Payroll(name='UAT042 payment batch')
        payroll.save(username=self.user.username)
        benefit = BenefitConsumption(individual=self.person, code='UAT042-EXISTING', amount=100)
        benefit.save(username=self.user.username)
        PayrollBenefitConsumption(payroll=payroll, benefit=benefit).save(username=self.user.username)
        task = self.task('calcrule_social_protection', payroll, data="{'benefit': 'legacy representation'}")
        records = related_records_page(task, self.user)['records']
        record = records[0]
        self.assertEqual((record['kind'], record['id']), ('PAYROLL', str(payroll.pk)))
        self.assertFalse(any(r['kind'] == 'INDIVIDUAL' for r in records))

    def test_shared_task_cannot_bypass_real_programme_restrictions(self):
        role = create_test_role(name='UAT042 scoped reader', perm_names=[
            'gql_beneficiary_search_perms', 'gql_individual_search_perms', 'gql_benefit_plan_search_perms',
        ])
        reader = create_test_interactive_user(username='uat042-scoped-reader', roles=[role.pk])
        UserBenefitPlanAccess(user=reader, benefit_plan=self.plan).save(username=self.user.username)
        task = self.task(entity=self.other_enrolment)
        with patch.object(SocialProtectionConfig, 'enable_benefit_plan_access_control', True), \
                patch('tasks_management.benefit_plan_access.user_has_task_group_scope', return_value=True):
            records = related_records_page(task, reader)['records']
            self.assertFalse(any(r['kind'] in ('BENEFICIARY', 'BENEFIT_PLAN') for r in records))
            self.assertFalse(filter_tasks_for_record(Task.objects.all(), reader, 'BENEFICIARY', self.other_enrolment.pk).exists())

    def test_payment_batch_membership_does_not_change_when_payments_are_attached_later(self):
        from contribution_plan.models import PaymentPlan
        from payroll.models import Payroll, BenefitConsumption, PayrollBenefitConsumption
        payment_plan = PaymentPlan(code='UAT042-PP', name='Payment plan', calculation=uuid4(), periodicity=1,
                                   benefit_plan_type=ContentType.objects.get_for_model(self.plan),
                                   benefit_plan_id=str(self.plan.pk))
        payment_plan.save(username=self.user.username)
        payroll = Payroll(name='UAT042 batch', payment_plan=payment_plan)
        payroll.save(username=self.user.username)
        benefit = BenefitConsumption(individual=self.person, code='UAT042-PAY', amount=100)
        benefit.save(username=self.user.username)
        PayrollBenefitConsumption(payroll=payroll, benefit=benefit).save(username=self.user.username)
        task = self.task('payroll', payroll)
        other = Individual(first_name='Another', last_name='Person', dob='1988-01-01')
        other.save(username=self.user.username)
        later = BenefitConsumption(individual=other, code='UAT042-LATE', amount=100)
        later.save(username=self.user.username)
        PayrollBenefitConsumption(payroll=payroll, benefit=later).save(username=self.user.username)
        records = related_records_page(task, self.user)['records']
        self.assertEqual(records[0]['kind'], 'PAYROLL')
        people = {r['id'] for r in records if r['kind'] == 'INDIVIDUAL'}
        self.assertEqual(people, {str(self.person.pk)})
        self.assertTrue(filter_tasks_for_record(Task.objects.all(), self.user, 'BENEFICIARY', self.enrolment.pk).filter(pk=task.pk).exists())

    def test_group_programme_payroll_links_household_enrolment(self):
        self.person.json_ext = {'validation_status': 'VERIFIED'}
        self.person.save(username=self.user.username)
        from contribution_plan.models import PaymentPlan
        from payroll.models import Payroll, BenefitConsumption, PayrollBenefitConsumption
        self.plan.type = 'GROUP'
        self.plan.save(username=self.user.username)
        household = Group(code='UAT042-PG', json_ext={'validation_status': 'VERIFIED'})
        household.save(username=self.user.username)
        GroupIndividual(group=household, individual=self.person, role='HEAD', recipient_type='SECONDARY',
                        json_ext={'primary_worker': True}).save(username=self.user.username)
        wrong_household = Group(code='UAT042-WRONG', json_ext={'validation_status': 'VERIFIED'})
        wrong_household.save(username=self.user.username)
        GroupIndividual(group=wrong_household, individual=self.person, role='HEAD',
                        recipient_type='PRIMARY').save(username=self.user.username)
        enrolment = GroupBeneficiary(group=household, benefit_plan=self.plan, status='ACTIVE')
        enrolment.save(username=self.user.username)
        payment_plan = PaymentPlan(code='UAT042-GPP', name='Group payment', calculation=uuid4(), periodicity=1,
                                   benefit_plan_type=ContentType.objects.get_for_model(self.plan),
                                   benefit_plan_id=str(self.plan.pk))
        payment_plan.save(username=self.user.username)
        payroll = Payroll(name='Household payroll', payment_plan=payment_plan)
        payroll.save(username=self.user.username)
        benefit = BenefitConsumption(individual=self.person, code='UAT042-GPAY', amount=100)
        benefit.save(username=self.user.username)
        PayrollBenefitConsumption(payroll=payroll, benefit=benefit).save(username=self.user.username)
        task = self.task('payroll', payroll)
        records = related_records_page(task, self.user)['records']
        self.assertTrue(any(r['kind'] == 'GROUP_BENEFICIARY' and r['id'] == str(enrolment.pk) for r in records))
        self.assertFalse(any(r['kind'] == 'HOUSEHOLD' and r['id'] == str(wrong_household.pk) for r in records))
        self.assertTrue(filter_tasks_for_record(Task.objects.all(), self.user, 'GROUP_BENEFICIARY', enrolment.pk).filter(pk=task.pk).exists())

    def test_unverified_primary_worker_is_not_used_for_a_household_snapshot(self):
        self.plan.type = 'GROUP'
        self.plan.save(username=self.user.username)
        household = Group(code='UAT042-NV', json_ext={'validation_status': 'PENDING'})
        household.save(username=self.user.username)
        GroupIndividual(group=household, individual=self.person, role='HEAD', recipient_type='PRIMARY',
                        json_ext={'primary_worker': True}).save(username=self.user.username)
        upload = IndividualDataSourceUpload(source_name='Unverified household', source_type='beneficiary group import')
        upload.save(username=self.user.username)
        IndividualDataSource(upload=upload, individual=self.person).save(username=self.user.username)
        approval = BenefitPlanDataUploadRecords(data_upload=upload, benefit_plan=self.plan, workflow='group import')
        approval.save(username=self.user.username)
        task = self.task('import_valid_items', approval)
        self.assertFalse(task.record_links.filter(kind='HOUSEHOLD').exists())

    def test_snapshot_extractor_failure_preserves_the_submitted_approval_and_can_be_backfilled(self):
        with patch('tasks_management.related_records.extract_records', side_effect=AttributeError('optional payload changed')):
            with self.assertLogs('tasks_management.record_signals', level='ERROR') as logs:
                result = TaskService(self.user).create({
                    'source': 'BeneficiaryService', 'entity': self.enrolment,
                })
        self.assertTrue(result['success'])
        task = Task.objects.get(pk=result['data']['id'])
        self.assertFalse(task.record_links.exists())
        self.assertIn(str(task.pk), '\n'.join(logs.output))
        call_command('backfill_task_record_links', task_id=str(task.pk))
        self.assertTrue(task.record_links.exists())

    def test_snapshot_database_error_rolls_back_only_its_savepoint(self):
        def invalid_index_write(task):
            TaskRecordLink.objects.create(task=task, kind='INDIVIDUAL', record_id=str(self.person.pk))
            # Exercise a real PostgreSQL error, not just a mocked exception.
            TaskRecordLink.objects.create(task=task, kind=None, record_id=str(self.person.pk))

        with patch('tasks_management.related_records.extract_records', side_effect=invalid_index_write):
            with self.assertLogs('tasks_management.record_signals', level='ERROR'):
                result = TaskService(self.user).create({
                    'source': 'BeneficiaryService', 'entity': self.enrolment,
                })
        self.assertTrue(result['success'])
        task = Task.objects.get(pk=result['data']['id'])
        self.assertFalse(task.record_links.exists())
        # The enclosing transaction still accepts writes after the failure.
        follow_up = self.task(entity=self.enrolment)
        self.assertTrue(follow_up.record_links.exists())

    def test_failed_legacy_extraction_does_not_break_the_task_list(self):
        task = self.task(entity=self.enrolment)
        task.record_links.all().delete()
        with patch('tasks_management.related_records.extract_records', side_effect=AttributeError('optional payload changed')):
            with self.assertLogs('tasks_management.related_records', level='ERROR'):
                page = related_records_page(task, self.user)
        self.assertEqual(page, {'records': [], 'has_next_page': False})

    def test_multiple_source_filter_is_applied(self):
        self.task('IndividualService')
        self.task('payroll')
        self.task('BenefitPlanService')
        request = RequestFactory().get('/graphql')
        request.user = self.user
        result = graphene.Schema(query=Query).execute('''{
          task(sources: ["IndividualService", "payroll"]) { totalCount }
        }''', context_value=request)
        self.assertIsNone(result.errors)
        self.assertEqual(result.data['task']['totalCount'], 2)

    def test_partial_reverse_filter_is_rejected_instead_of_returning_all_tasks(self):
        self.task(entity=self.enrolment)
        request = RequestFactory().get('/graphql')
        request.user = self.user
        result = graphene.Schema(query=Query).execute('''{
          task(relatedRecordKind: "BENEFICIARY") { totalCount }
        }''', context_value=request)
        self.assertTrue(result.errors)

    def test_record_reads_are_batched_instead_of_one_query_per_person(self):
        people = [Individual(id=uuid4(), first_name=f'Person {n}', last_name='Batch', dob='1990-01-01',
                             user_created=self.user, user_updated=self.user) for n in range(40)]
        Individual.objects.bulk_create(people)
        task = self.task('IndividualService')
        TaskRecordLink.objects.bulk_create([TaskRecordLink(task=task, kind='INDIVIDUAL', record_id=str(p.pk)) for p in people])
        with CaptureQueriesContext(connection) as queries:
            page = related_records_page(task, self.user, limit=50)
        self.assertEqual(len(page['records']), 40)
        self.assertLess(len(queries), 15)

    def test_enrolment_link_does_not_target_a_programme_page_without_read_permission(self):
        role = create_test_role(name='UAT042 beneficiary-only', perm_names=['gql_beneficiary_search_perms'])
        reader = create_test_interactive_user(username='uat042-beneficiary-only', roles=[role.pk])
        task = self.task(entity=self.enrolment)
        with patch('tasks_management.benefit_plan_access.user_has_task_group_scope', return_value=True):
            record = next(r for r in related_records_page(task, reader)['records'] if r['kind'] == 'BENEFICIARY')
        self.assertIsNone(record['navigation_id'])
        self.assertIsNone(record['benefit_plan_navigation_id'])
