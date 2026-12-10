from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('contenttypes', '0002_remove_content_type_name'),
        ('core', '0026_populate_job_execution_time'),
        ('extras', '0145_taggeditem_object_id_bigint'),
        ('users', '0016_default_ordering_indexes'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AlterModelOptions(
            name='configtemplate',
            options={'ordering': ('name', 'pk')},
        ),
        migrations.AlterModelOptions(
            name='exporttemplate',
            options={'ordering': ('name', 'pk')},
        ),
        migrations.AlterModelOptions(
            name='tableconfig',
            options={'ordering': ('weight', 'name', 'pk')},
        ),
        migrations.RemoveIndex(
            model_name='configtemplate',
            name='extras_conf_name_e276bf_idx',
        ),
        migrations.RemoveIndex(
            model_name='exporttemplate',
            name='extras_expo_name_55a9af_idx',
        ),
        migrations.RemoveIndex(
            model_name='tableconfig',
            name='extras_tabl_weight_7c4bb6_idx',
        ),
        migrations.AddIndex(
            model_name='configtemplate',
            index=models.Index(fields=['name', 'id'], name='extras_conf_name_ede402_idx'),
        ),
        migrations.AddIndex(
            model_name='exporttemplate',
            index=models.Index(fields=['name', 'id'], name='extras_expo_name_1ffcf7_idx'),
        ),
        migrations.AddIndex(
            model_name='tableconfig',
            index=models.Index(fields=['weight', 'name', 'id'], name='extras_tabl_weight_530e33_idx'),
        ),
    ]
