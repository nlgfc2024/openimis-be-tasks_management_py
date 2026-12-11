from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [('tasks_management', '0011_task_benefit_plan_ownership')]

    operations = [
        migrations.CreateModel(
            name='TaskRecordLink',
            fields=[
                ('id', models.BigAutoField(primary_key=True, serialize=False, auto_created=True, verbose_name='ID')),
                ('kind', models.CharField(max_length=40)),
                ('record_id', models.CharField(max_length=255)),
                ('benefit_plan_id', models.CharField(max_length=255, blank=True, default='')),
                ('relationship', models.CharField(max_length=20, default='affected')),
                ('task', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                                          related_name='record_links', to='tasks_management.task')),
            ],
            options={'ordering': ('id',)},
        ),
        migrations.AddConstraint(
            model_name='taskrecordlink',
            constraint=models.UniqueConstraint(
                fields=('task', 'kind', 'record_id', 'benefit_plan_id'), name='task_record_link_unique',
            ),
        ),
        migrations.AddIndex(
            model_name='taskrecordlink',
            index=models.Index(fields=('kind', 'record_id', 'benefit_plan_id'), name='task_record_reverse_idx'),
        ),
    ]
