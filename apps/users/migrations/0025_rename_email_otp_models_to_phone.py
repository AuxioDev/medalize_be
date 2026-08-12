# Hand-written (not autodetected — Django's rename heuristic didn't offer
# it here, likely because new_email's type also changes to CharField in the
# same pass, and would otherwise have generated a drop-and-recreate that
# throws away any outstanding OTP/change-request rows). True renames instead,
# so existing rows survive.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('users', '0024_alter_user_phone_unique'),
    ]

    operations = [
        migrations.RenameModel('EmailVerificationOTP', 'PhoneVerificationOTP'),
        migrations.RenameModel('EmailChangeRequest', 'PhoneChangeRequest'),
        migrations.RenameField('PhoneChangeRequest', 'new_email', 'new_phone'),
        migrations.AlterField(
            model_name='phonechangerequest',
            name='new_phone',
            field=models.CharField(max_length=20),
        ),
        migrations.AlterField(
            model_name='phoneverificationotp',
            name='user',
            field=models.ForeignKey(
                on_delete=models.deletion.CASCADE,
                related_name='phone_verification_otps',
                to='users.user',
            ),
        ),
        migrations.AlterField(
            model_name='phonechangerequest',
            name='user',
            field=models.ForeignKey(
                on_delete=models.deletion.CASCADE,
                related_name='phone_change_requests',
                to='users.user',
            ),
        ),
    ]
