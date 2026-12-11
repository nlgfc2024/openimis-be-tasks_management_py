from django.db.models.signals import post_save


def _snapshot_task(sender, instance, created, raw=False, **kwargs):
    if created and not raw:
        from tasks_management.related_records import index_task_records
        index_task_records(instance)


def connect_record_signals():
    from tasks_management.models import Task
    post_save.connect(_snapshot_task, sender=Task, dispatch_uid='tasks_management.record_snapshot')
