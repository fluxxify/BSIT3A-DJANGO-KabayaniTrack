from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('users', '0002_add_two_factor'),
    ]

    operations = [
        migrations.AddField(
            model_name='usertwofactor',
            name='last_totp_step',
            field=models.BigIntegerField(
                blank=True,
                help_text='Last accepted TOTP time step (replay protection).',
                null=True,
            ),
        ),
    ]
