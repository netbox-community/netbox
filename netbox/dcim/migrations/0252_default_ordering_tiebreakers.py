from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('dcim', '0251_fix_ltree_cascade_triggers'),
        ('extras', '0145_taggeditem_object_id_bigint'),
        ('ipam', '0097_merge_ipaddress_host_index_and_multi_protocol_services'),
        ('tenancy', '0027_fix_ltree_cascade_triggers'),
        ('users', '0016_default_ordering_indexes'),
    ]

    operations = [
        migrations.AlterModelOptions(
            name='inventoryitemtemplate',
            options={'ordering': ('device_type__id', 'parent__id', 'name', 'pk')},
        ),
        migrations.AlterModelOptions(
            name='platform',
            options={'ordering': ('sort_path', 'pk')},
        ),
        migrations.AlterModelOptions(
            name='virtualchassis',
            options={'ordering': ('name', 'pk')},
        ),
        migrations.AlterModelOptions(
            name='virtualdevicecontext',
            options={'ordering': ('name', 'pk')},
        ),
        migrations.RemoveIndex(
            model_name='platform',
            name='dcim_platform_sort_path_idx',
        ),
        migrations.RemoveIndex(
            model_name='virtualchassis',
            name='dcim_virtua_name_2dc5cd_idx',
        ),
        migrations.RemoveIndex(
            model_name='virtualdevicecontext',
            name='dcim_virtua_name_079d4d_idx',
        ),
        migrations.AddIndex(
            model_name='platform',
            index=models.Index(fields=['sort_path', 'id'], name='dcim_platform_sort_path_idx'),
        ),
        migrations.AddIndex(
            model_name='virtualchassis',
            index=models.Index(fields=['name', 'id'], name='dcim_virtua_name_02e36c_idx'),
        ),
        migrations.AddIndex(
            model_name='virtualdevicecontext',
            index=models.Index(fields=['name', 'id'], name='dcim_virtua_name_332875_idx'),
        ),
    ]
