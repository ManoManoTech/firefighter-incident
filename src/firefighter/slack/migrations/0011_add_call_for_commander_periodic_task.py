from django.db import migrations

TASK_NAME = "slack.call_for_commander"


def create_call_for_commander_task(apps, schema_editor):
    """Create the periodic task that repeats, then escalates, the call for a Commander.

    Runs every 5 minutes, at any hour: an incident declared by a machine has no Commander until
    a responder takes the role, and should not wait for the office to open. The delays between
    two calls and before the escalation are settings (`FF_COMMANDER_CALL_*`), this is only how
    often they are checked.
    """
    IntervalSchedule = apps.get_model("django_celery_beat", "IntervalSchedule")
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")

    schedule, _ = IntervalSchedule.objects.get_or_create(every=5, period="minutes")
    PeriodicTask.objects.get_or_create(
        name="Call for a Commander on incidents that have none",
        defaults={
            "task": TASK_NAME,
            "interval": schedule,
            "enabled": True,
            # A run that waited longer than the interval is dropped: the next one does its work
            "expire_seconds": 300,
            "description": "Repeat the call for a Commander in the channel of an open incident that has none, then escalate it (checked every 5 minutes)",
        },
    )


def remove_call_for_commander_task(apps, schema_editor):
    """Remove the periodic task on migration rollback."""
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")

    PeriodicTask.objects.filter(task=TASK_NAME).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("slack", "0010_postmortem_reminders_on_working_days"),
        ("django_celery_beat", "0019_alter_periodictasks_options"),
    ]

    operations = [
        migrations.RunPython(
            create_call_for_commander_task,
            reverse_code=remove_call_for_commander_task,
        ),
    ]
