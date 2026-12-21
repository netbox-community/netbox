from django.db import transaction
from django.db.models.signals import post_delete, post_save, pre_delete
from django.dispatch import receiver

from dcim.models import Device
from netbox.models.deletion import model_is_managed
from virtualization.models import VirtualMachine

from .models import IPAddress, Prefix


def update_parents_children(prefix, using=None):
    """
    Update depth on prefix & containing prefixes
    """
    parents = prefix.get_parents(include_self=True).using(using).annotate_hierarchy()
    for parent in parents:
        parent._children = parent.hierarchy_children
    Prefix.objects.using(using).bulk_update(parents, ['_children'], batch_size=100)


def update_children_depth(prefix, using=None):
    """
    Update children count on prefix & contained prefixes
    """
    children = prefix.get_children(include_self=True).using(using).annotate_hierarchy()
    for child in children:
        child._depth = child.hierarchy_depth
    Prefix.objects.using(using).bulk_update(children, ['_depth'], batch_size=100)


@receiver(post_save, sender=Prefix)
def handle_prefix_saved(instance, created, using=None, **kwargs):
    """
    Recompute the cached hierarchy counters for the prefixes surrounding this one.
    """
    # Prefix has changed (or new instance has been created)
    if created or instance.vrf_id != instance._vrf_id or instance.prefix != instance._prefix:

        update_parents_children(instance, using)
        update_children_depth(instance, using)

        # If this is not a new prefix, clean up parent/children of previous prefix
        if not created:
            old_prefix = Prefix(vrf_id=instance._vrf_id, prefix=instance._prefix)
            update_parents_children(old_prefix, using)
            update_children_depth(old_prefix, using)


@receiver(post_delete, sender=Prefix)
def handle_prefix_deleted(instance, using=None, **kwargs):

    update_parents_children(instance, using)
    update_children_depth(instance, using)


@receiver(pre_delete, sender=IPAddress)
def clear_primary_ip(instance, using=None, **kwargs):
    """
    When an IPAddress is deleted, trigger save() on any Devices/VirtualMachines for which it was a primary IP.
    IPAddress.clear_cached_references() has already done so unless the deletion was made through a queryset.
    """
    field_name = f'primary_ip{instance.family}'
    for model in (Device, VirtualMachine):
        if not model_is_managed(model, using):
            continue
        if obj := model.objects.using(using).filter(**{field_name: instance}).first():
            obj.snapshot()
            setattr(obj, field_name, None)
            # Prevent recreation of concurrently deleted objects without aborting the deletion transaction
            try:
                with transaction.atomic(using=using):
                    obj.save(using=using, force_update=True)
            except model.NotUpdated:
                continue


@receiver(pre_delete, sender=IPAddress)
def clear_oob_ip(instance, using=None, **kwargs):
    """
    When an IPAddress is deleted, trigger save() on any Devices for which it was a OOB IP.
    IPAddress.clear_cached_references() has already done so unless the deletion was made through a queryset.
    """
    if not model_is_managed(Device, using):
        return
    if device := Device.objects.using(using).filter(oob_ip=instance).first():
        device.snapshot()
        device.oob_ip = None
        # Prevent recreation of a concurrently deleted device without aborting the deletion transaction
        try:
            with transaction.atomic(using=using):
                device.save(using=using, force_update=True)
        except Device.NotUpdated:
            pass
