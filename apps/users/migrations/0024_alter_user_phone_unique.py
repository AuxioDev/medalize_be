# Step 3 of 3 of the phone+OTP auth migration. Data is normalized/deduped by
# 0023 at this point, so the unique constraint is now safe to add. phone
# stays nullable — see the field docstring in apps/users/models.py.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('users', '0023_normalize_user_phone_data'),
    ]

    operations = [
        migrations.AlterField(
            model_name='user',
            name='phone',
            field=models.CharField(blank=True, max_length=20, null=True, unique=True),
        ),
    ]
