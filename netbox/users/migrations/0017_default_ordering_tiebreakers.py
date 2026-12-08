from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('contenttypes', '0002_remove_content_type_name'),
        ('users', '0016_default_ordering_indexes'),
    ]

    operations = [
        migrations.AlterModelOptions(
            name='objectpermission',
            options={'ordering': ('name', 'pk')},
        ),
        migrations.RemoveIndex(
            model_name='objectpermission',
            name='users_objec_name_ca707b_idx',
        ),
        migrations.AddIndex(
            model_name='objectpermission',
            index=models.Index(fields=['name', 'id'], name='users_objec_name_0248fc_idx'),
        ),
    ]
