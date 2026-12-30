from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("users", "0002_user_fecha_nacimiento"),
    ]

    operations = [
        migrations.AddField(
            model_name="user",
            name="activation_token_created_at",
            field=models.DateTimeField(
                null=True, blank=True
            ),
        ),
        migrations.AddField(
            model_name="user",
            name="reset_token_created_at",
            field=models.DateTimeField(
                null=True, blank=True
            ),
        ),
    ]
