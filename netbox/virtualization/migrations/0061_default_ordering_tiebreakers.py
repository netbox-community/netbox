from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('contenttypes', '0002_remove_content_type_name'),
        ('dcim', '0252_default_ordering_tiebreakers'),
        ('extras', '0146_default_ordering_tiebreakers'),
        ('tenancy', '0028_default_ordering_tiebreakers'),
        ('users', '0017_default_ordering_tiebreakers'),
        ('virtualization', '0060_consolidate_unique_constraints'),
    ]

    operations = [
        migrations.AlterModelOptions(
            name='cluster',
            options={'ordering': ('name', 'pk')},
        ),
        migrations.AddIndex(
            model_name='cluster',
            index=models.Index(fields=['name', 'id'], name='virtualizat_name_32a74d_idx'),
        ),
    ]
