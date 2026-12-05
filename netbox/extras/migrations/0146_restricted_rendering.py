from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('extras', '0145_taggeditem_object_id_bigint'),
    ]

    operations = [
        migrations.AddField(
            model_name='configtemplate',
            name='restricted',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='customlink',
            name='restricted',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='exporttemplate',
            name='restricted',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='webhook',
            name='restricted',
            field=models.BooleanField(default=False),
        ),
    ]
