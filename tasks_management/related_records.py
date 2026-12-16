"""Task record snapshots and authorized navigation; optional apps are loaded lazily.

The index freezes which records an approval affects. It never grants access and
never stores display names. Payload identifiers must be raw UUIDs, not labels or
database-specific ContentType integers.
"""
import json
import logging
from dataclasses import dataclass
from importlib import import_module
from itertools import islice
from uuid import UUID

from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import CharField, Q
from django.db.models.functions import Cast
from graphene_django.registry import get_global_registry

from tasks_management.models import Task, TaskRecordLink

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RecordAdapter:
    app: str
    model: str
    permission: str


ADAPTERS = {
    'INDIVIDUAL': RecordAdapter('individual', 'Individual', 'gql_individual_search_perms'),
    'HOUSEHOLD': RecordAdapter('individual', 'Group', 'gql_group_search_perms'),
    'BENEFICIARY': RecordAdapter('social_protection', 'Beneficiary', 'gql_beneficiary_search_perms'),
    'GROUP_BENEFICIARY': RecordAdapter('social_protection', 'GroupBeneficiary', 'gql_beneficiary_search_perms'),
    'BENEFIT_PLAN': RecordAdapter('social_protection', 'BenefitPlan', 'gql_benefit_plan_search_perms'),
    'PAYROLL': RecordAdapter('payroll', 'Payroll', 'gql_payroll_search_perms'),
    'PAYMENT_CYCLE': RecordAdapter('payment_cycle', 'PaymentCycle', 'gql_query_payment_cycle_perms'),
}

# Internal source-row IDs preserve upload membership before final records exist.
SOURCE_KINDS = {
    'INDIVIDUAL_DATA_SOURCE': ('IndividualDataSource', 'individual_id', 'INDIVIDUAL'),
    'GROUP_DATA_SOURCE': ('GroupDataSource', 'group_id', 'HOUSEHOLD'),
}


def register_record_adapter(kind, adapter):
    """Optional modules may register an additional semantic record type in ready()."""
    ADAPTERS[kind] = adapter


def _model(app, name):
    try:
        return apps.get_model(app, name)
    except LookupError:
        return None


def _uuid(value):
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        return None


def _object(app, model, value):
    cls, key = _model(app, model), _uuid(value)
    return cls.objects.filter(pk=key, is_deleted=False).first() if cls and key else None


def json_object(value):
    # Support JSONString and double-encoded legacy JSON. Never evaluate Python.
    for _ in range(2):
        if not isinstance(value, str):
            break
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return {}
    return value if isinstance(value, dict) else {}


def _list(value):
    return value if isinstance(value, list) else []


def extract_records(task):
    """Resolve IDs once at submission/backfill, retaining original batch membership."""
    records = {}
    data = json_object(task.data)
    incoming = json_object(data.get('incoming_data'))
    extra = json_object(task.json_ext)
    plan = _uuid(task.benefit_plan_id or data.get('benefit_plan_id') or extra.get('benefit_plan_id'))

    def add(kind, value, plan_id=plan, relationship='affected'):
        key = _uuid(value)
        if key and (kind in ADAPTERS or kind in SOURCE_KINDS):
            ref = (kind, key, _uuid(plan_id) or '')
            records.setdefault(ref, {'kind': kind, 'record_id': key,
                                    'benefit_plan_id': ref[2], 'relationship': relationship})

    def beneficiary(obj, kind):
        add(kind, obj.pk, obj.benefit_plan_id)
        if kind == 'BENEFICIARY':
            add('INDIVIDUAL', obj.individual_id, obj.benefit_plan_id)
        else:
            add('HOUSEHOLD', obj.group_id, obj.benefit_plan_id)

    def worker_households(people, plan_id):
        # Group-programme payments identify the worker; freeze the household
        # at submission so later membership transfers cannot move the task.
        memberships = _model('individual', 'GroupIndividual')
        owner = _object('social_protection', 'BenefitPlan', plan_id)
        if memberships and people and owner and owner.type == 'GROUP':
            from individual.primary_recipients import authoritative_primary_worker_memberships

            for group_id in authoritative_primary_worker_memberships().filter(
                individual_id__in=people,
            ).order_by('pk').values_list('group_id', flat=True):
                add('HOUSEHOLD', group_id, plan_id)

    entity = None
    if task.entity_type_id and task.entity_id:
        try:
            cls = task.entity_type.model_class()
            supported = {(a.app, a.model.lower()) for a in ADAPTERS.values()} | {
                ('individual', 'groupindividual'), ('appraisal', 'appraisalapproval'),
                ('individual', 'individualdatauploadrecords'),
                ('social_protection', 'benefitplandatauploadrecords'),
            }
            if cls and (cls._meta.app_label, cls._meta.model_name) in supported and _uuid(task.entity_id):
                entity = cls.objects.filter(pk=task.entity_id, is_deleted=False).first()
        except (AttributeError, LookupError, ValidationError, ValueError):
            entity = None
    if entity:
        identity = (entity._meta.app_label, entity._meta.model_name)
        for kind, adapter in ADAPTERS.items():
            if identity == (adapter.app, adapter.model.lower()):
                if kind in ('BENEFICIARY', 'GROUP_BENEFICIARY'):
                    beneficiary(entity, kind)
                else:
                    add(kind, entity.pk)
                break
        if identity == ('individual', 'groupindividual'):
            add('HOUSEHOLD', entity.group_id)
            add('INDIVIDUAL', entity.individual_id)
            add('HOUSEHOLD', incoming.get('group_id'), relationship='proposed')
        if identity == ('appraisal', 'appraisalapproval'):
            appraisal = getattr(entity, 'appraisal', None)
            if appraisal:
                add('INDIVIDUAL', appraisal.individual_id)
            # Shortlist proposals hold the exact submitted appraisal IDs.
            proposal = json_object(entity.proposal)
            appraisal_model = _model('appraisal', 'Appraisal')
            ids = [_uuid(row.get('id')) for row in _list(proposal.get('ranking')) if isinstance(row, dict)]
            if appraisal_model and ids:
                for person_id in appraisal_model.objects.filter(pk__in=[x for x in ids if x]).values_list('individual_id', flat=True):
                    add('INDIVIDUAL', person_id)

    if task.source == 'CreateGroupAndMoveIndividualService':
        membership = _object('individual', 'GroupIndividual', incoming.get('group_individual_id'))
        if membership:
            add('INDIVIDUAL', membership.individual_id)
            add('HOUSEHOLD', membership.group_id)

    if task.source == 'calcrule_attendance_grant.plan_approval':
        kind = 'GROUP_BENEFICIARY' if data.get('beneficiary_type') == 'GroupBeneficiary' else 'BENEFICIARY'
        adapter = ADAPTERS[kind]
        cls = _model(adapter.app, adapter.model)
        ids = [_uuid(row.get('id')) for row in _list(data.get('rows')) if isinstance(row, dict)]
        if cls:
            query = cls.objects.filter(pk__in=[x for x in ids if x], is_deleted=False)
            if plan:
                query = query.filter(benefit_plan_id=plan)
            for obj in query.iterator():
                beneficiary(obj, kind)

    if task.source == 'CreateDeduplicationReviewTasksService':
        cls = _model('social_protection', 'Beneficiary')
        ids = [_uuid(x) for x in _list(data.get('ids'))]
        if cls:
            for obj in cls.objects.filter(pk__in=[x for x in ids if x], is_deleted=False).iterator():
                beneficiary(obj, 'BENEFICIARY')

    upload_id = extra.get('data_upload_id')
    if entity and entity._meta.model_name in ('individualdatauploadrecords', 'benefitplandatauploadrecords'):
        upload_id = entity.data_upload_id
        plan = _uuid(getattr(entity, 'benefit_plan_id', None)) or plan
    if upload_id and task.source in ('import_valid_items', 'import_group_valid_items'):
        upload_id = _uuid(upload_id)
        people = []
        for source_kind, (model_name, field, kind) in SOURCE_KINDS.items():
            cls = _model('individual', model_name)
            if cls and upload_id:
                for source_id, value, validations in cls.objects.filter(
                    upload_id=upload_id, is_deleted=False,
                ).values_list('id', field, 'validations'):
                    if json_object(validations).get('validation_errors'):
                        continue
                    add(source_kind, source_id, plan)
                    add(kind, value, plan)
                    if kind == 'INDIVIDUAL' and value:
                        people.append(value)
        worker_households(people, plan)

    # A payroll's payment-plan owner supplies programme context even on legacy
    # tasks without explicit ownership. Never use a person's first enrolment.
    payroll = entity if entity and entity._meta.label_lower == 'payroll.payroll' else None
    if payroll:
        payment_plan = payroll.payment_plan
        content_type = getattr(payment_plan, 'benefit_plan_type', None)
        if content_type and (content_type.app_label, content_type.model) == ('social_protection', 'benefitplan'):
            plan = _uuid(payment_plan.benefit_plan_id)
        links = _model('payroll', 'PayrollBenefitConsumption')
        if links and task.source in ('payroll', 'payroll_reconciliation', 'payroll_reject', 'payroll_delete'):
            people = []
            for person_id in links.objects.filter(
                payroll_id=payroll.pk, is_deleted=False, benefit__is_deleted=False,
            ).values_list('benefit__individual_id', flat=True):
                add('INDIVIDUAL', person_id, plan)
                people.append(person_id)
            worker_households(people, plan)
    if task.source == 'CreateDeduplicationPaymentReviewTasksService':
        cls = _model('payroll', 'BenefitConsumption')
        ids = [_uuid(x) for x in _list(data.get('ids'))]
        if cls:
            for person_id in cls.objects.filter(pk__in=[x for x in ids if x], is_deleted=False).values_list('individual_id', flat=True):
                add('INDIVIDUAL', person_id, plan)
        links = _model('payroll', 'PayrollBenefitConsumption')
        if links:
            query = links.objects.filter(benefit_id__in=[x for x in ids if x], is_deleted=False,
                                         benefit__is_deleted=False, payroll__is_deleted=False)
            if entity and entity._meta.label_lower == 'payment_cycle.paymentcycle':
                query = query.filter(payroll__payment_cycle_id=entity.pk)
            owners = {}
            for person_id, owner, app, model in query.values_list(
                'benefit__individual_id', 'payroll__payment_plan__benefit_plan_id',
                'payroll__payment_plan__benefit_plan_type__app_label',
                'payroll__payment_plan__benefit_plan_type__model',
            ):
                if (app, model) == ('social_protection', 'benefitplan') and _uuid(owner):
                    add('INDIVIDUAL', person_id, owner)
                    owners.setdefault(owner, set()).add(person_id)
            for owner, people in owners.items():
                worker_households(people, owner)

    # Above-limit proposals can precede creation of the payment itself.
    if task.source == 'calcrule_social_protection':
        benefit = json_object(data.get('benefit'))
        add('INDIVIDUAL', benefit.get('individual_id') or benefit.get('individual'), plan)
    if plan:
        add('BENEFIT_PLAN', plan, plan)
    return list(records.values())


@transaction.atomic
def index_task_records(task):
    """Idempotent, append-only snapshot. Do not recompute existing batch members."""
    task = Task.objects.select_for_update().get(pk=task.pk)
    if task.record_links.exists():
        return 0
    rows = [TaskRecordLink(task=task, **row) for row in extract_records(task)]
    TaskRecordLink.objects.bulk_create(rows, ignore_conflicts=True, batch_size=500)
    return len(rows)


def index_created_record(task_id, model, record_id):
    obj = model.objects.filter(pk=record_id, is_deleted=False).first()
    if obj is None:
        return
    task = Task.objects.get(pk=task_id)
    # A synthetic probe avoids changing the task's original approval entity.
    from django.contrib.contenttypes.models import ContentType
    probe = Task(source=task.source, entity_id=str(obj.pk),
                 entity_type=ContentType.objects.get_for_model(obj),
                 benefit_plan_id=task.benefit_plan_id)
    for row in extract_records(probe):
        row['relationship'] = 'result'
        TaskRecordLink.objects.get_or_create(task=task, **{k: v for k, v in row.items() if k != 'relationship'},
                                             defaults={'relationship': 'result'})


def accessible_queryset(kind, user):
    adapter = ADAPTERS.get(kind)
    if not adapter or not user or getattr(user, 'is_anonymous', True):
        return None
    model = _model(adapter.app, adapter.model)
    if model is None:
        return None
    perms = getattr(apps.get_app_config(adapter.app), adapter.permission, None)
    if not perms or not user.has_perms(perms):
        return model.objects.none()
    query = model.objects.filter(is_deleted=False)
    if kind in ('INDIVIDUAL', 'HOUSEHOLD', 'BENEFICIARY', 'GROUP_BENEFICIARY'):
        query = model.get_queryset(query, user)
    elif kind == 'BENEFIT_PLAN':
        access = import_module('social_protection.benefit_plan_access')
        query = access.filter_queryset_by_benefit_plan(query, user, 'id')
    elif kind == 'PAYROLL':
        access = import_module('payroll.benefit_plan_access')
        query = access.filter_payroll_queryset(query, user)
    if kind == 'BENEFICIARY':
        query = query.filter(individual__is_deleted=False, benefit_plan__is_deleted=False).select_related('individual', 'benefit_plan')
    elif kind == 'GROUP_BENEFICIARY':
        query = query.filter(group__is_deleted=False, benefit_plan__is_deleted=False).select_related('group', 'benefit_plan')
    elif kind not in ('INDIVIDUAL', 'HOUSEHOLD', 'BENEFIT_PLAN', 'PAYROLL', 'PAYMENT_CYCLE'):
        # Contributed record kinds must implement their own row-access scope.
        query = model.get_queryset(query, user) if hasattr(model, 'get_queryset') else query.none()
    return query


def _label(kind, obj):
    if kind == 'BENEFICIARY':
        return f'{obj.individual} ({obj.benefit_plan.code})'
    if kind == 'GROUP_BENEFICIARY':
        return f'{obj.group.code} ({obj.benefit_plan.code})'
    return getattr(obj, 'name', None) or getattr(obj, 'code', None) or str(obj)


def _navigation_id(model, record_id):
    # The record's own UUID: the pages these links open read a plain UUID from the
    # route and filter on it, so a relay global ID fails with "Enter a valid UUID".
    # A record without a registered GraphQL type has no page to open.
    gql_type = get_global_registry().get_type_for_model(model) if model else None
    return str(record_id) if gql_type and record_id else None


def related_records_page(task, user, offset=0, limit=20):
    from tasks_management.benefit_plan_access import require_task_plan_access, user_has_task_group_scope
    require_task_plan_access(user, task)
    if not user_has_task_group_scope(user, task):
        raise PermissionDenied('Task group access is required.')
    offset, limit = max(0, offset), min(50, max(1, limit))
    rows = task.record_links.all().iterator(chunk_size=200)
    # Old tasks work before the optional backfill, without writes on a GET.
    if not task.record_links.exists():
        try:
            with transaction.atomic():
                rows = iter(extract_records(task))
        except Exception:
            logger.exception('Unable to resolve legacy record links for task %s.', task.pk)
            rows = iter(())
    result, seen, skipped = [], set(), 0
    while True:
        chunk = list(islice(rows, 200))
        if not chunk:
            break
        references = [r if isinstance(r, dict) else {
            'kind': r.kind, 'record_id': r.record_id, 'benefit_plan_id': r.benefit_plan_id,
        } for r in chunk]
        for source_kind, (model_name, field, kind) in SOURCE_KINDS.items():
            source_rows = [r for r in references if r['kind'] == source_kind]
            cls = _model('individual', model_name)
            if cls and source_rows:
                plans = {r['record_id']: r['benefit_plan_id'] for r in source_rows}
                references.extend({'kind': kind, 'record_id': str(value),
                                   'benefit_plan_id': plans[str(source_id)]}
                                  for source_id, value in cls.objects.filter(
                                      pk__in=list(plans), is_deleted=False,
                                  ).exclude(**{field: None}).order_by('pk').values_list('id', field))
        # Resolve submitted person+programme references to real enrolments once
        # they exist; the frozen people/households are not recalculated.
        expanded = list(references)
        for parent_kind, child_kind, field in [('INDIVIDUAL', 'BENEFICIARY', 'individual_id'),
                                               ('HOUSEHOLD', 'GROUP_BENEFICIARY', 'group_id')]:
            query = accessible_queryset(child_kind, user)
            parents = [r for r in references if r['kind'] == parent_kind and r['benefit_plan_id']]
            if query is not None and parents:
                criteria = Q(pk__in=[])
                for row in parents:
                    criteria |= Q(**{field: row['record_id'], 'benefit_plan_id': row['benefit_plan_id']})
                expanded.extend({'kind': child_kind, 'record_id': str(obj.pk),
                                 'benefit_plan_id': str(obj.benefit_plan_id)} for obj in query.filter(criteria).order_by('pk'))
        objects = {}
        for kind in {r['kind'] for r in expanded}:
            query = accessible_queryset(kind, user)
            if query is not None:
                ids = [r['record_id'] for r in expanded if r['kind'] == kind]
                objects[kind] = {str(obj.pk): obj for obj in query.filter(pk__in=ids)}
        plan_ids = {
            str(obj.benefit_plan_id)
            for kind in ('BENEFICIARY', 'GROUP_BENEFICIARY')
            for obj in objects.get(kind, {}).values()
        }
        plans = accessible_queryset('BENEFIT_PLAN', user) if plan_ids else None
        navigable_plans = set(str(pk) for pk in plans.filter(pk__in=plan_ids).values_list('pk', flat=True)) if plans is not None else set()
        for row in expanded:
            key = (row['kind'], row['record_id'])
            obj = objects.get(key[0], {}).get(key[1])
            if key in seen or obj is None:
                continue
            seen.add(key)
            if skipped < offset:
                skipped += 1
                continue
            plan_id = str(getattr(obj, 'benefit_plan_id', '') or '') or None
            can_navigate = not plan_id or plan_id in navigable_plans
            result.append({'kind': key[0], 'id': key[1], 'label': _label(key[0], obj),
                           'navigation_id': _navigation_id(type(obj), obj.pk) if can_navigate else None,
                           'benefit_plan_id': plan_id,
                           'benefit_plan_navigation_id': _navigation_id(_model('social_protection', 'BenefitPlan'), plan_id) if can_navigate else None})
            if len(result) > limit:
                return {'records': result[:limit], 'has_next_page': True}
    return {'records': result, 'has_next_page': False}


def filter_tasks_for_record(queryset, user, kind, record_id):
    key = _uuid(record_id)
    if kind not in ADAPTERS or not key:
        raise ValidationError('A supported record kind and raw UUID are required.')
    query = accessible_queryset(kind, user)
    obj = query.filter(pk=key).first() if query is not None else None
    if obj is None:
        return queryset.none()
    criteria = Q(record_links__kind=kind, record_links__record_id=key)
    parent_kind, parent_id, plan_id = kind, key, None
    if kind in ('BENEFICIARY', 'GROUP_BENEFICIARY'):
        parent_kind = 'INDIVIDUAL' if kind == 'BENEFICIARY' else 'HOUSEHOLD'
        parent_id = obj.individual_id if kind == 'BENEFICIARY' else obj.group_id
        plan_id = str(obj.benefit_plan_id)
        criteria |= Q(record_links__kind=parent_kind, record_links__record_id=str(parent_id),
                      record_links__benefit_plan_id=plan_id)
    for source_kind, (model_name, field, resolved_kind) in SOURCE_KINDS.items():
        cls = _model('individual', model_name)
        if cls and parent_kind == resolved_kind:
            source_ids = cls.objects.filter(**{field: parent_id, 'is_deleted': False}).annotate(
                record_key=Cast('pk', output_field=CharField()),
            ).values('record_key')
            source_filter = Q(record_links__kind=source_kind, record_links__record_id__in=source_ids)
            if plan_id:
                source_filter &= Q(record_links__benefit_plan_id=plan_id)
            criteria |= source_filter
    return queryset.filter(criteria).distinct()
