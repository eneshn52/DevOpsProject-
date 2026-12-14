import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('django_modules', '0016_fr29_fr30_docs_and_project_control'),
    ]

    operations = [
        migrations.AddField(
            model_name='task',
            name='manual_agent',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name='pinned_tasks',
                to='django_modules.agent',
            ),
        ),
        migrations.CreateModel(
            name='TaskAssignmentEvent',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('actor', models.CharField(max_length=150)),
                ('previous_status', models.CharField(max_length=50)),
                ('new_status', models.CharField(max_length=50)),
                ('reason', models.CharField(blank=True, max_length=500)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('new_agent', models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name='new_assignment_events',
                    to='django_modules.agent',
                )),
                ('previous_agent', models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name='previous_assignment_events',
                    to='django_modules.agent',
                )),
                ('task', models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name='assignment_events',
                    to='django_modules.task',
                )),
            ],
            options={
                'ordering': ['-created_at', '-id'],
            },
        ),
    ]
