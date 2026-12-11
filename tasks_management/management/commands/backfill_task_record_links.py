from django.core.management.base import BaseCommand
from tasks_management.models import Task
from tasks_management.related_records import index_task_records


class Command(BaseCommand):
    help = 'Snapshot record relationships for existing tasks; idempotent and safe to resume.'

    def add_arguments(self, parser):
        parser.add_argument('--batch-size', type=int, default=200)
        parser.add_argument('--task-id', help='Backfill only one task UUID')

    def handle(self, *args, **options):
        query = Task.objects.filter(is_deleted=False, record_links__isnull=True).order_by('pk')
        if options['task_id']:
            query = query.filter(pk=options['task_id'])
        count = 0
        for task in query.iterator(chunk_size=max(1, options['batch_size'])):
            count += index_task_records(task)
        self.stdout.write(self.style.SUCCESS(f'Indexed {count} record relationships.'))
