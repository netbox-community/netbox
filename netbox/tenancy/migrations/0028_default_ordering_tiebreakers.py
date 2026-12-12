from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('extras', '0146_default_ordering_tiebreakers'),
        ('tenancy', '0027_fix_ltree_cascade_triggers'),
        ('users', '0016_default_ordering_indexes'),
    ]

    operations = [
        migrations.AlterModelOptions(
            name='contact',
            options={'ordering': ('name', 'pk')},
        ),
        migrations.AlterModelOptions(
            name='contactgroup',
            options={'ordering': ('sort_path', 'pk')},
        ),
        migrations.AlterModelOptions(
            name='tenant',
            options={'ordering': ('name', 'pk')},
        ),
        migrations.RemoveIndex(
            model_name='contact',
            name='tenancy_con_name_c26153_idx',
        ),
        migrations.RemoveIndex(
            model_name='contactgroup',
            name='tenancy_cg_sort_path_idx',
        ),
        migrations.AddIndex(
            model_name='contact',
            index=models.Index(fields=['name', 'id'], name='tenancy_con_name_4deb93_idx'),
        ),
        migrations.AddIndex(
            model_name='contactgroup',
            index=models.Index(fields=['sort_path', 'id'], name='tenancy_cg_sort_path_idx'),
        ),
    ]
