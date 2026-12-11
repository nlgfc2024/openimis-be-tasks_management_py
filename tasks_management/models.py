from django.db import models

from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.utils.translation import gettext_lazy as _

from core.models import HistoryModel, User, UUIDModel, ObjectMutation, MutationLog


class TaskGroup(HistoryModel):
    class TaskGroupCompletionPolicy(models.TextChoices):
        ALL = 'ALL', _('ALL')
        ANY = 'ANY', _('ANY')
        N = 'N', _('N')

    code = models.CharField(max_length=255, null=False, blank=False)
    completion_policy = models.CharField(
        max_length=50, choices=TaskGroupCompletionPolicy.choices, null=False, blank=False
    )


class TaskExecutor(HistoryModel):
    user = models.ForeignKey(User, on_delete=models.DO_NOTHING, null=False)
    task_group = models.ForeignKey(TaskGroup, on_delete=models.DO_NOTHING, null=False)


class Task(HistoryModel):
    class Status(models.TextChoices):
        RECEIVED = 'RECEIVED', _('Received')
        ACCEPTED = 'ACCEPTED', _('Accepted')
        COMPLETED = 'COMPLETED', _('Completed')
        FAILED = 'FAILED', _('Failed')

    source = models.CharField(max_length=255,  blank=True, null=True)
    entity_type = models.ForeignKey(ContentType, models.DO_NOTHING, blank=True, null=True, unique=False)
    entity_id = models.CharField(max_length=255,  blank=True, null=True)
    entity = GenericForeignKey('entity_type', 'entity_id')
    # Kept as a generic identifier so this module does not depend on Social
    # Protection being installed.  ``benefit_plan_is_shared`` distinguishes a
    # deliberately shared task from one whose programme ownership is unknown.
    benefit_plan_id = models.CharField(max_length=255, blank=True, null=True, db_index=True)
    benefit_plan_is_shared = models.BooleanField(default=False)
    status = models.CharField(max_length=255, choices=Status.choices, default=Status.RECEIVED)
    executor_action_event = models.CharField(max_length=255, blank=True, null=True)
    business_status = models.JSONField( blank=True,default=dict)
    business_event = models.CharField(max_length=255, blank=True, null=True)
    task_group = models.ForeignKey(TaskGroup, on_delete=models.DO_NOTHING,  blank=True, null=True)
    data = models.JSONField(blank=True, default=dict)
    business_data_serializer = models.CharField(max_length=255, blank=True, null=True)


class TaskMutation(UUIDModel, ObjectMutation):
    task = models.ForeignKey(Task, models.DO_NOTHING, related_name='mutations')
    mutation = models.ForeignKey(MutationLog, models.DO_NOTHING, related_name='task')


class TaskRecordLink(models.Model):
    """Identifiers only: labels and access are resolved for the current reader."""

    task = models.ForeignKey(Task, models.CASCADE, related_name='record_links')
    kind = models.CharField(max_length=40)
    record_id = models.CharField(max_length=255)
    benefit_plan_id = models.CharField(max_length=255, blank=True, default='')
    relationship = models.CharField(max_length=20, default='affected')

    class Meta:
        ordering = ('id',)
        constraints = [models.UniqueConstraint(
            fields=('task', 'kind', 'record_id', 'benefit_plan_id'),
            name='task_record_link_unique',
        )]
        indexes = [models.Index(
            fields=('kind', 'record_id', 'benefit_plan_id'),
            name='task_record_reverse_idx',
        )]
