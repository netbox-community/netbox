from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('vpn', '0013_consolidate_unique_constraints'),
    ]

    operations = [
        migrations.AlterModelOptions(
            name='l2vpntermination',
            options={'ordering': ('l2vpn', 'pk')},
        ),
    ]
