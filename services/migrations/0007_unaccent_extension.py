from django.contrib.postgres.operations import UnaccentExtension
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('services', '0006_appointment_supplier_reschedule_count'),
    ]

    operations = [
        UnaccentExtension(),
    ]
