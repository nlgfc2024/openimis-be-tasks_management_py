import logging

from django.db.models.signals import post_save

logger = logging.getLogger(__name__)


def _snapshot_task(sender, instance, created, raw=False, **kwargs):
    if created and not raw:
        try:
            # index_task_records owns a savepoint, so a database error here
            # cannot leave the enclosing approval transaction unusable.
            from tasks_management.related_records import index_task_records
            index_task_records(instance)
        except Exception:
            logger.exception('Unable to snapshot record links for task %s; backfill can retry.', instance.pk)


def connect_record_signals():
    from tasks_management.models import Task
    post_save.connect(_snapshot_task, sender=Task, dispatch_uid='tasks_management.record_snapshot')
