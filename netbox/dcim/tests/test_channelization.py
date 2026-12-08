import json
from unittest import mock

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import connection, router, transaction
from django.test import Client, TestCase, TransactionTestCase, tag
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework.test import APIClient

from core.choices import ObjectChangeActionChoices
from core.models import ObjectChange
from dcim.choices import CableProfileChoices, InterfaceTypeChoices
from dcim.exceptions import UnsupportedCablePath
from dcim.filtersets import InterfaceFilterSet
from dcim.models import (
    Cable,
    CablePath,
    Device,
    DeviceRole,
    DeviceType,
    FrontPort,
    Interface,
    InterfaceTemplate,
    Manufacturer,
    PortMapping,
    RearPort,
    Site,
)
from dcim.svg import CableTraceSVG
from dcim.svg.cables import Connector
from dcim.tests.utils import BaseCablePathTestCase
from dcim.utils import create_cablepaths, object_to_path_node
from users.constants import TOKEN_PREFIX
from users.models import ObjectPermission, Token, User
from utilities.ordering import naturalize_interface
from utilities.testing import TestCase as ViewTestCase


class ChannelizedCablePathTestCase(BaseCablePathTestCase):
    """
    Test cable path tracing for channelized interfaces. A single physical cable terminates to a channelized (parent)
    interface, and each of the parent's channel subinterfaces traces an independent path from the connector position
    identified by its channel_id.
    """

    def _create_channelized_interface(self, name, channels, device=None):
        """Create a channelized parent interface and its channel subinterfaces."""
        device = device or self.device
        parent = Interface.objects.create(
            device=device, name=name, type=InterfaceTypeChoices.TYPE_40GE_QSFP_PLUS, channels=channels
        )
        children = [
            Interface.objects.create(
                device=device,
                name=f'{name}:{i}',
                type=InterfaceTypeChoices.TYPE_CHANNEL,
                parent=parent,
                channel_id=i,
            )
            for i in range(1, channels + 1)
        ]
        return parent, children

    def test_101_channelized_breakout_to_discrete_interfaces(self):
        """
        A 4-channel parent broken out to four discrete far-end interfaces via a 1C4P:4C1P breakout cable. Each channel
        subinterface traces to its corresponding far-end interface (and vice versa); the parent itself has no path.
        """
        parent, channels = self._create_channelized_interface('et0', 4)
        far = [
            Interface.objects.create(device=self.device, name=f'xe{i}', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS)
            for i in range(4)
        ]

        cable = Cable(
            profile=CableProfileChoices.BREAKOUT_1C4P_4C1P,
            a_terminations=[parent],
            b_terminations=far,
        )
        cable.clean()
        cable.save()

        # One forward and one reverse path per channel; the parent originates no path
        self.assertEqual(CablePath.objects.count(), 8)
        parent.refresh_from_db()
        self.assertPathIsNotSet(parent)

        for i, (channel, far_iface) in enumerate(zip(channels, far), start=1):
            channel.refresh_from_db()
            far_iface.refresh_from_db()

            # The parent's cable is mirrored onto the channel, restricted to its single connector position
            self.assertEqual(channel.cable_id, cable.pk)
            self.assertEqual(channel.cable_connector, 1)
            self.assertEqual(channel.cable_positions, [i])

            forward = self.assertPathExists((channel, cable, far_iface), is_complete=True, is_active=True)
            reverse = self.assertPathExists((far_iface, cable, channel), is_complete=True, is_active=True)
            self.assertPathIsSet(channel, forward)
            self.assertPathIsSet(far_iface, reverse)

        # The trace SVG must render from both a channel subinterface and a discrete far-end interface
        CableTraceSVG(channels[0]).render()
        CableTraceSVG(far[0]).render()

    def test_102_channelized_to_channelized(self):
        """
        Two channelized interfaces connected by a single 1C4P cable (both ends channelized on one connector). Each
        near-end channel traces to the far-end channel bound to the same position.
        """
        near_parent, near_channels = self._create_channelized_interface('et0', 4)
        far_device = Device.objects.create(
            site=self.site, device_type=self.device.device_type, role=self.device.role, name='Device 2'
        )
        far_parent, far_channels = self._create_channelized_interface('et0', 4, device=far_device)

        cable = Cable(
            profile=CableProfileChoices.SINGLE_1C4P,
            a_terminations=[near_parent],
            b_terminations=[far_parent],
        )
        cable.clean()
        cable.save()

        self.assertEqual(CablePath.objects.count(), 8)
        for near, far in zip(near_channels, far_channels):
            near.refresh_from_db()
            far.refresh_from_db()
            self.assertPathExists((near, cable, far), is_complete=True, is_active=True)
            self.assertPathExists((far, cable, near), is_complete=True, is_active=True)

        # The trace SVG for a channel subinterface must render, drawing the cable between the two channels. The cable
        # terminates on the parent interfaces, so the connector is matched to the channels via their parents.
        svg = CableTraceSVG(near_channels[0])
        svg.render()
        self.assertTrue(
            any(isinstance(c, Connector) for c in svg.connectors),
            msg="Trace SVG did not render a cable connector for the channelized path"
        )

    def test_103_add_channel_after_cabling(self):
        """
        On an already-cabled parent, deleting a channel subinterface tears down its path, and adding a channel
        subinterface (re-adding one on the freed position) builds a fresh path for it in both directions.
        """
        parent, channels = self._create_channelized_interface('et0', 4)
        far = [
            Interface.objects.create(device=self.device, name=f'xe{i}', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS)
            for i in range(4)
        ]
        cable = Cable(
            profile=CableProfileChoices.BREAKOUT_1C4P_4C1P,
            a_terminations=[parent],
            b_terminations=far,
        )
        cable.clean()
        cable.save()

        # Removing the fourth channel tears down its complete path in both directions
        channels[3].delete()
        self.assertPathDoesNotExist((channels[3], cable, far[3]))
        self.assertPathDoesNotExist((far[3], cable, channels[3]))

        # Re-adding a channel on position 4 restores the complete path in both directions
        new_channel = Interface.objects.create(
            device=self.device, name='et0:4', type=InterfaceTypeChoices.TYPE_CHANNEL, parent=parent, channel_id=4
        )
        new_channel.refresh_from_db()
        self.assertEqual(new_channel.cable_positions, [4])
        self.assertPathExists((new_channel, cable, far[3]), is_complete=True, is_active=True)
        self.assertPathExists((far[3], cable, new_channel), is_complete=True, is_active=True)

    def test_104_change_channel_id(self):
        """
        Changing a channel's channel_id re-binds it to a different connector position, in both directions.
        """
        parent, channels = self._create_channelized_interface('et0', 4)
        far = [
            Interface.objects.create(device=self.device, name=f'xe{i}', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS)
            for i in range(4)
        ]
        # Delete channels 3 and 4 so their positions are free to reassign to
        channels[2].delete()
        channels[3].delete()
        cable = Cable(
            profile=CableProfileChoices.BREAKOUT_1C4P_4C1P,
            a_terminations=[parent],
            b_terminations=far,
        )
        cable.clean()
        cable.save()

        # Channel 1 initially traces to far[0]
        self.assertPathExists((channels[0], cable, far[0]), is_complete=True, is_active=True)

        # Move channel 1 to position 3
        channels[0].channel_id = 3
        channels[0].save()
        channels[0].refresh_from_db()

        self.assertEqual(channels[0].cable_positions, [3])
        self.assertPathDoesNotExist((channels[0], cable, far[0]))
        self.assertPathExists((channels[0], cable, far[2]), is_complete=True, is_active=True)
        self.assertPathExists((far[2], cable, channels[0]), is_complete=True, is_active=True)

    def test_105_incomplete_channel(self):
        """
        A channel whose position has no far-end termination yields an incomplete path (rather than an error).
        """
        parent, channels = self._create_channelized_interface('et0', 4)
        # Only two far-end interfaces exist, on connectors 1 and 2
        far = [
            Interface.objects.create(device=self.device, name=f'xe{i}', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS)
            for i in range(2)
        ]
        cable = Cable(
            profile=CableProfileChoices.BREAKOUT_1C4P_4C1P,
            a_terminations=[parent],
            b_terminations=far,
        )
        cable.clean()
        cable.save()

        # Channels 1 & 2 are complete; channels 3 & 4 have no far-end termination and trace an incomplete path
        channels[0].refresh_from_db()
        channels[2].refresh_from_db()
        self.assertPathExists((channels[0], cable, far[0]), is_complete=True)
        self.assertIsNotNone(channels[2]._path_id)
        self.assertFalse(channels[2].path.is_complete)

    def test_106_cable_removal_teardown(self):
        """
        Removing the cable from a channelized parent tears down every channel's path and clears the mirrored cable
        attributes from the channels.
        """
        parent, channels = self._create_channelized_interface('et0', 4)
        far = [
            Interface.objects.create(device=self.device, name=f'xe{i}', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS)
            for i in range(4)
        ]
        cable = Cable(
            profile=CableProfileChoices.BREAKOUT_1C4P_4C1P,
            a_terminations=[parent],
            b_terminations=far,
        )
        cable.clean()
        cable.save()
        self.assertEqual(CablePath.objects.count(), 8)

        cable.delete()

        self.assertEqual(CablePath.objects.count(), 0)
        for channel in channels:
            channel.refresh_from_db()
            self.assertIsNone(channel.cable_id)
            self.assertIsNone(channel.cable_connector)
            self.assertIsNone(channel.cable_positions)
            self.assertPathIsNotSet(channel)

    def test_107_direct_cabling_of_channel_rejected(self):
        """
        A cable cannot be terminated directly to a channel subinterface.
        """
        parent, channels = self._create_channelized_interface('et0', 4)
        far = Interface.objects.create(
            device=self.device, name='xe0', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS
        )
        cable = Cable(a_terminations=[channels[0]], b_terminations=[far])
        with self.assertRaises(ValidationError):
            cable.clean()

    def test_108_unprofiled_cable_not_propagated(self):
        """
        An unprofiled cable carries no per-channel positions, so its attributes are not mirrored onto the parent's
        channel subinterfaces.
        """
        parent, channels = self._create_channelized_interface('et0', 4)
        far = Interface.objects.create(
            device=self.device, name='xe0', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS
        )
        cable = Cable(a_terminations=[parent], b_terminations=[far])
        cable.clean()
        cable.save()

        # The parent itself is cabled, but no cable attributes are mirrored onto the channels
        parent.refresh_from_db()
        self.assertEqual(parent.cable_id, cable.pk)
        for channel in channels:
            channel.refresh_from_db()
            self.assertIsNone(channel.cable_id)
            self.assertIsNone(channel.cable_positions)

    def test_109_change_channel_count_after_cabling(self):
        """
        Increasing the channel count on an already-cabled parent re-propagates the cable to its existing channel
        subinterfaces and rebuilds their paths (the Cable itself is unchanged, so only the post_save signal fires).
        """
        parent, channels = self._create_channelized_interface('et0', 4)
        far = [
            Interface.objects.create(device=self.device, name=f'xe{i}', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS)
            for i in range(4)
        ]
        cable = Cable(
            profile=CableProfileChoices.BREAKOUT_1C4P_4C1P,
            a_terminations=[parent],
            b_terminations=far,
        )
        cable.clean()
        cable.save()
        self.assertEqual(CablePath.objects.count(), 8)

        # Increase the channel count; the existing channels' paths must survive
        parent.refresh_from_db()
        parent.channels = 8
        parent.save()

        self.assertEqual(CablePath.objects.count(), 8)
        for i, (channel, far_iface) in enumerate(zip(channels, far), start=1):
            channel.refresh_from_db()
            self.assertEqual(channel.cable_positions, [i])
            self.assertPathExists((channel, cable, far_iface), is_complete=True, is_active=True)

    def test_110_move_channel_to_uncabled_parent(self):
        """
        Moving a channel subinterface from a cabled parent to a channelized-but-uncabled parent tears down the
        channel's mirrored cable attributes and its (now orphaned) path.
        """
        parent, channels = self._create_channelized_interface('et0', 4)
        far = [
            Interface.objects.create(device=self.device, name=f'xe{i}', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS)
            for i in range(4)
        ]
        cable = Cable(
            profile=CableProfileChoices.BREAKOUT_1C4P_4C1P,
            a_terminations=[parent],
            b_terminations=far,
        )
        cable.clean()
        cable.save()

        # A second channelized parent with no cable
        uncabled_parent = Interface.objects.create(
            device=self.device, name='et1', type=InterfaceTypeChoices.TYPE_40GE_QSFP_PLUS, channels=4
        )

        # Move the first channel to the uncabled parent; its mirrored cable & path must be torn down
        channel = channels[0]
        channel.refresh_from_db()
        self.assertEqual(channel.cable_id, cable.pk)
        channel.parent = uncabled_parent
        channel.save()

        channel.refresh_from_db()
        self.assertIsNone(channel.cable_id)
        self.assertIsNone(channel.cable_connector)
        self.assertIsNone(channel.cable_positions)
        self.assertPathIsNotSet(channel)
        self.assertPathDoesNotExist((channel, cable, far[0]))
        self.assertPathDoesNotExist((far[0], cable, channel))

    def _rename_cabled_channelized_pair(self, device_suffix, channel_count):
        """
        Build a cabled pair of channelized interfaces with the given channel count, rename the near parent, and
        return (query_count, near_channels, far_channels, cable) for the caller to assert against.
        """
        far_device = Device.objects.create(
            site=self.site, device_type=self.device.device_type, role=self.device.role,
            name=f'Device {device_suffix}'
        )
        near_parent, near_channels = self._create_channelized_interface(f'et{device_suffix}', channel_count)
        far_parent, far_channels = self._create_channelized_interface(
            f'et{device_suffix}', channel_count, device=far_device
        )
        profile = {2: CableProfileChoices.SINGLE_1C2P, 8: CableProfileChoices.SINGLE_1C8P}[channel_count]
        cable = Cable(profile=profile, a_terminations=[near_parent], b_terminations=[far_parent])
        cable.clean()
        cable.save()

        near_parent.refresh_from_db()
        with CaptureQueriesContext(connection) as ctx:
            near_parent.name = f'ex{device_suffix}'
            with self.captureOnCommitCallbacks(execute=True):
                near_parent.save()

        return len(ctx.captured_queries), near_channels, far_channels, cable

    def test_111_rename_cabled_parent_preserves_cable_paths_without_quadratic_cost(self):
        """
        Renaming a cabled channelized parent must cascade the children's names without disturbing their cable
        paths, and without re-deriving cable state per child (which would make the rename quadratic in the
        channel count). Pinned by comparing query cost at 2 vs. 8 channels: linear per-child work scales with
        the 4x channel growth; a quadratic regression would blow well past it.
        """
        queries_2ch, near_channels_2ch, far_channels_2ch, cable_2ch = self._rename_cabled_channelized_pair('A', 2)
        queries_8ch, near_channels_8ch, far_channels_8ch, cable_8ch = self._rename_cabled_channelized_pair('B', 8)

        self.assertLess(
            queries_8ch, queries_2ch * 4,
            "Renaming an 8-channel cabled parent cost disproportionately more than a 2-channel one; check "
            "whether update_channelized_cable_paths is re-running a full cable/path rebuild per renamed child."
        )

        # Both the 2- and 8-channel cascades must have actually renamed and preserved paths correctly; checking
        # only the query count above would still pass if the larger (8-channel) cascade silently did neither.
        for prefix, near_channels, far_channels, cable in (
            ('exA:', near_channels_2ch, far_channels_2ch, cable_2ch),
            ('exB:', near_channels_8ch, far_channels_8ch, cable_8ch),
        ):
            for near, far in zip(near_channels, far_channels):
                near.refresh_from_db()
                self.assertTrue(near.name.startswith(prefix))
                self.assertEqual(near.cable_id, cable.pk)
                self.assertPathExists((near, cable, far), is_complete=True, is_active=True)
                self.assertPathExists((far, cable, near), is_complete=True, is_active=True)

    def test_112_full_resave_of_unchanged_channel_child_skips_propagation(self):
        """
        A full re-save of an already-channelized child with neither channel_id nor parent actually changed must
        not re-propagate cable state or rebuild the parent's paths; previously only update_fields-excluded
        partial saves were guarded, so a full save of an unrelated field still passed through.
        """
        parent, channels = self._create_channelized_interface('et0', 4)
        far = [
            Interface.objects.create(device=self.device, name=f'xe{i}', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS)
            for i in range(4)
        ]
        cable = Cable(profile=CableProfileChoices.BREAKOUT_1C4P_4C1P, a_terminations=[parent], b_terminations=far)
        cable.clean()
        cable.save()

        channel = channels[0]
        channel.refresh_from_db()
        channel.description = 'updated'
        with (
            mock.patch.object(Interface, 'propagate_channel_cables') as mock_propagate,
            mock.patch('dcim.signals.rebuild_cable_paths') as mock_rebuild,
        ):
            channel.save()

        mock_propagate.assert_not_called()
        mock_rebuild.assert_not_called()

    def test_113_detach_channel_clears_stale_cable_attributes(self):
        """
        Fully detaching a channel subinterface (clearing both parent and channel_id) must clear its mirrored
        cable attributes too -- once detached, it drops out of the old parent's propagation queryset and would
        otherwise retain a stale cable_id indefinitely.
        """
        parent, channels = self._create_channelized_interface('et0', 4)
        far = [
            Interface.objects.create(device=self.device, name=f'xe{i}', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS)
            for i in range(4)
        ]
        cable = Cable(profile=CableProfileChoices.BREAKOUT_1C4P_4C1P, a_terminations=[parent], b_terminations=far)
        cable.clean()
        cable.save()

        channel = channels[0]
        channel.refresh_from_db()
        self.assertEqual(channel.cable_id, cable.pk)

        channel.parent = None
        channel.channel_id = None
        channel.type = InterfaceTypeChoices.TYPE_10GE_SFP_PLUS
        channel.full_clean()
        channel.save()

        channel.refresh_from_db()
        self.assertIsNone(channel.cable_id)
        self.assertIsNone(channel.cable_connector)
        self.assertIsNone(channel.cable_positions)
        self.assertPathIsNotSet(channel)

    def test_114_update_dependent_objects_restores_channel_paths(self):
        """
        Cable.update_dependent_objects() must remirror the parent's cable attributes onto its channel
        subinterfaces before retracing. Those attributes are written by a bulk update and so are never
        change-logged: a caller replaying serialized changes leaves them empty, and the retrace would
        otherwise expand the channelized origin to nothing and create no paths at all.
        """
        parent, channels = self._create_channelized_interface('et0', 4)
        far = [
            Interface.objects.create(device=self.device, name=f'xe{i}', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS)
            for i in range(4)
        ]
        cable = Cable(profile=CableProfileChoices.BREAKOUT_1C4P_4C1P, a_terminations=[parent], b_terminations=far)
        cable.clean()
        cable.save()
        self.assertEqual(CablePath.objects.count(), 8)

        # Reduce the cable to the state a replayed create leaves behind: no paths, and no mirrored cable
        # attributes on the channel subinterfaces
        for cablepath in CablePath.objects.all():
            cablepath.delete()
        Interface.objects.filter(channel_id__isnull=False).update(
            cable=None, cable_end='', cable_connector=None, cable_positions=None
        )

        Cable.objects.get(pk=cable.pk).update_dependent_objects()

        self.assertEqual(CablePath.objects.count(), 8)
        for i, (channel, far_iface) in enumerate(zip(channels, far), start=1):
            channel.refresh_from_db()
            far_iface.refresh_from_db()
            self.assertEqual(channel.cable_id, cable.pk)
            self.assertEqual(channel.cable_positions, [i])
            forward = self.assertPathExists((channel, cable, far_iface), is_complete=True, is_active=True)
            reverse = self.assertPathExists((far_iface, cable, channel), is_complete=True, is_active=True)
            self.assertPathIsSet(channel, forward)
            self.assertPathIsSet(far_iface, reverse)

    def test_115_channelizing_cabled_interface_preserves_far_side_path(self):
        """
        [IF1] --C1-- [FP1] [RP1] --C2-- [IF2]. Channelizing IF1 retraces C1's paths; the path originating at
        IF2 traverses C1 without terminating to it, and must survive the retrace.
        """
        interface1 = Interface.objects.create(
            device=self.device, name='et0', type=InterfaceTypeChoices.TYPE_40GE_QSFP_PLUS
        )
        interface2 = Interface.objects.create(
            device=self.device, name='xe0', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS
        )
        rearport = RearPort.objects.create(device=self.device, name='rear')
        frontport = FrontPort.objects.create(device=self.device, name='front')
        PortMapping.objects.create(
            device=self.device,
            front_port=frontport,
            front_port_position=1,
            rear_port=rearport,
            rear_port_position=1
        )
        cable1 = Cable(a_terminations=[interface1], b_terminations=[frontport])
        cable1.save()
        cable2 = Cable(a_terminations=[rearport], b_terminations=[interface2])
        cable2.save()
        self.assertEqual(CablePath.objects.count(), 2)

        # Channelize the near-end interface. It originates no path of its own from here on, but the far end's
        # path to it is unaffected. Must be refetched: the in-memory instance predates the cable.
        interface1.refresh_from_db()
        interface1.channels = 4
        interface1.save()

        self.assertPathExists(
            (interface2, cable2, rearport, frontport, cable1, interface1),
            is_complete=True,
            is_active=True
        )
        self.assertEqual(CablePath.objects.count(), 1)

    def _move_channel_between_cabled_parents(self, old_name, new_name):
        """
        Cable two channelized parents, then move a channel subinterface from the first to the second. The
        parents are retraced in name order, so the caller's naming decides which is processed first.
        """
        old_parent, old_channels = self._create_channelized_interface(old_name, 4)
        new_parent, new_channels = self._create_channelized_interface(new_name, 4)
        old_far = [
            Interface.objects.create(device=self.device, name=f'xe{i}', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS)
            for i in range(4)
        ]
        new_far = [
            Interface.objects.create(device=self.device, name=f'ye{i}', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS)
            for i in range(4)
        ]
        old_cable = Cable(
            profile=CableProfileChoices.BREAKOUT_1C4P_4C1P, a_terminations=[old_parent], b_terminations=old_far
        )
        old_cable.clean()
        old_cable.save()
        new_cable = Cable(
            profile=CableProfileChoices.BREAKOUT_1C4P_4C1P, a_terminations=[new_parent], b_terminations=new_far
        )
        new_cable.clean()
        new_cable.save()

        # Free position 4 on the new parent, then move the old parent's fourth channel onto it. Both the
        # channel and its new parent must be refetched: the in-memory instances predate the cables.
        new_channels[3].delete()
        channel = Interface.objects.get(pk=old_channels[3].pk)
        channel.parent = Interface.objects.get(pk=new_parent.pk)
        channel.save()

        return channel, old_cable, new_cable, old_far[3], new_far[3]

    def _assert_single_origin_path(self, channel, cable, far):
        """Assert the channel originates exactly one path, traced through the given cable."""
        originating = [
            cp for cp in CablePath.objects.filter(_nodes__contains=channel) if channel in cp.origins
        ]
        self.assertEqual(len(originating), 1, msg=f'{len(originating)} paths originate at {channel}; expected 1')
        self.assertPathExists((channel, cable, far), is_complete=True, is_active=True)

    def test_116_move_channel_between_cabled_parents_old_first(self):
        """
        Moving a channel subinterface between two cabled channelized parents, the old parent retraced first.
        The channel's stale mirrored cable must not resurrect a path through the old cable.
        """
        channel, old_cable, new_cable, old_far, new_far = self._move_channel_between_cabled_parents('et0', 'et1')

        self._assert_single_origin_path(channel, new_cable, new_far)
        self.assertPathDoesNotExist((channel, old_cable, old_far))

    def test_117_move_channel_between_cabled_parents_new_first(self):
        """
        The same move with the new parent retraced first: restoring the old path must not duplicate the one
        already traced through the new cable.
        """
        channel, old_cable, new_cable, old_far, new_far = self._move_channel_between_cabled_parents('et1', 'et0')

        self._assert_single_origin_path(channel, new_cable, new_far)
        self.assertPathDoesNotExist((channel, old_cable, old_far))

    def test_118_replacing_a_far_end_retires_the_channels_superseded_paths(self):
        """
        Replacing one far-end interface of a breakout cable must leave one path per channel in each direction. The
        channels are the real origins, so the rows the retrace supersedes can only be found after the expansion.
        """
        parent, channels = self._create_channelized_interface('et0', 4)
        far = [
            Interface.objects.create(device=self.device, name=f'xe{i}', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS)
            for i in range(4)
        ]
        replacement = Interface.objects.create(
            device=self.device, name='xe4', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS
        )

        cable = Cable(
            profile=CableProfileChoices.BREAKOUT_1C4P_4C1P,
            a_terminations=[parent],
            b_terminations=far,
        )
        cable.clean()
        cable.save()
        self.assertEqual(CablePath.objects.count(), 8)

        cable = Cable.objects.get(pk=cable.pk)
        cable.b_terminations = [*far[:3], replacement]
        cable.clean()
        cable.save()

        self.assertEqual(CablePath.objects.count(), 8)
        for channel, far_iface in zip(channels, [*far[:3], replacement]):
            channel.refresh_from_db()
            far_iface.refresh_from_db()
            forward = self.assertPathExists((channel, cable, far_iface), is_complete=True, is_active=True)
            reverse = self.assertPathExists((far_iface, cable, channel), is_complete=True, is_active=True)
            self.assertPathIsSet(channel, forward)
            self.assertPathIsSet(far_iface, reverse)
        far[3].refresh_from_db()
        self.assertIsNone(far[3].cable)
        self.assertPathIsNotSet(far[3])

    def test_119_failed_channel_trace_restores_the_replaced_paths(self):
        """
        A trace that raises partway through a channelized end must leave every channel's stored path in place.
        """
        parent, channels = self._create_channelized_interface('et0', 2)
        far = [
            Interface.objects.create(device=self.device, name=f'xe{i}', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS)
            for i in range(2)
        ]
        cable = Cable(
            profile=CableProfileChoices.BREAKOUT_1C2P_2C1P,
            a_terminations=[parent],
            b_terminations=far,
        )
        cable.clean()
        cable.save()
        self.assertEqual(CablePath.objects.count(), 4)

        stored_paths = {}
        for channel in channels:
            channel.refresh_from_db()
            stored_paths[channel.pk] = channel._path

        traced = CablePath.from_origin

        def failing_from_origin(terminations):
            if terminations and terminations[0] == channels[1]:
                # The first channel's path must already be replaced, or the rollback proves nothing
                self.assertFalse(CablePath.objects.filter(pk=stored_paths[channels[0].pk].pk).exists())
                raise UnsupportedCablePath('Simulated trace error')
            return traced(terminations)

        with mock.patch.object(CablePath, 'from_origin', side_effect=failing_from_origin):
            with self.assertRaises(UnsupportedCablePath):
                create_cablepaths([parent])

        # Reaching a query at all proves the block kept its savepoint
        self.assertEqual(CablePath.objects.count(), 4)
        for channel in channels:
            channel.refresh_from_db()
            self.assertPathIsSet(channel, stored_paths[channel.pk])

    def test_120_recovery_preserves_channel_and_connector_groups(self):
        """
        Recovering a stale hop must keep both channels and breakout connectors in separate paths.
        """
        parent, channels = self._create_channelized_interface('et0', 4)
        far = [
            Interface.objects.create(device=self.device, name=f'xe{i}', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS)
            for i in range(4)
        ]
        cable = Cable(
            profile=CableProfileChoices.BREAKOUT_1C4P_4C1P,
            a_terminations=[parent],
            b_terminations=far,
        )
        cable.clean()
        cable.save()
        self.assertEqual(CablePath.objects.count(), 8)

        for side, origins, peers in (('channels', channels, far), ('connectors', far, channels)):
            with self.subTest(side=side):
                peer_paths = {}
                for peer in peers:
                    peer.refresh_from_db()
                    peer_paths[peer.pk] = peer._path_id

                # Keep the valid wiring, but replace this end's current paths with one obsolete origin hop.
                for origin in origins:
                    origin.refresh_from_db()
                    origin._path.delete()
                superseded = CablePath(
                    path=[
                        [object_to_path_node(origin) for origin in origins],
                        [object_to_path_node(cable)],
                        [object_to_path_node(peer) for peer in peers],
                    ],
                    is_complete=True,
                    is_active=True,
                )
                superseded.save()

                # Request just one origin so the other three must pass through recovery.
                create_cablepaths([origins[0]])

                self.assertFalse(CablePath.objects.filter(pk=superseded.pk).exists())
                self.assertEqual(CablePath.objects.count(), 8)
                for origin, peer in zip(origins, peers):
                    self.assertCurrentPathExists((origin, cable, peer), is_complete=True, is_active=True)
                    self.assertCurrentPathExists(
                        (peer, cable, origin), pk=peer_paths[peer.pk], is_complete=True, is_active=True
                    )

    def test_121_failed_recovery_restores_the_previous_paths(self):
        """
        Failure after deleting a shared origin path must restore that row and all its origin references.
        """
        parent, channels = self._create_channelized_interface('et0', 2)
        far = [
            Interface.objects.create(device=self.device, name=f'xe{i}', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS)
            for i in range(2)
        ]
        cable = Cable(
            profile=CableProfileChoices.BREAKOUT_1C2P_2C1P,
            a_terminations=[parent],
            b_terminations=far,
        )
        cable.clean()
        cable.save()
        for channel in channels:
            channel.refresh_from_db()
            channel._path.delete()
        superseded = CablePath(
            path=[
                [object_to_path_node(channel) for channel in channels],
                [object_to_path_node(cable)],
                [object_to_path_node(peer) for peer in far],
            ],
            is_complete=True,
            is_active=True,
        )
        superseded.save()
        original_ids = set(CablePath.objects.values_list('pk', flat=True))
        traced = CablePath.from_origin

        def failing_from_origin(terminations):
            if terminations and terminations[0] == channels[1]:
                self.assertFalse(CablePath.objects.filter(pk=superseded.pk).exists())
                raise UnsupportedCablePath('Simulated recovery error')
            return traced(terminations)

        with mock.patch.object(CablePath, 'from_origin', side_effect=failing_from_origin):
            with self.assertRaises(UnsupportedCablePath):
                create_cablepaths([channels[0]])

        self.assertEqual(set(CablePath.objects.values_list('pk', flat=True)), original_ids)
        for channel in channels:
            channel.refresh_from_db()
            self.assertPathIsSet(channel, superseded)

    def test_122_empty_origins_do_not_query_the_database(self):
        with self.assertNumQueries(0):
            create_cablepaths([])

    def test_123_recovery_expands_a_channelized_parent(self):
        """
        A recovered parent contributes its channels, without retracing a channel already handled by this call.
        """
        parent, channels = self._create_channelized_interface('et0', 2)
        far = [
            Interface.objects.create(device=self.device, name=f'xe{i}', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS)
            for i in range(2)
        ]
        cable = Cable(
            profile=CableProfileChoices.BREAKOUT_1C2P_2C1P,
            a_terminations=[parent],
            b_terminations=far,
        )
        cable.clean()
        cable.save()
        peer_paths = {}
        for peer in far:
            peer.refresh_from_db()
            peer_paths[peer.pk] = peer._path_id
        for channel in channels:
            channel.refresh_from_db()
            channel._path.delete()

        # Seed an obsolete hop naming the parent. Its recovery must supply the second channel's missing path.
        superseded = CablePath(
            path=[
                [object_to_path_node(channels[0]), object_to_path_node(parent)],
                [object_to_path_node(cable)],
                [object_to_path_node(peer) for peer in far],
            ],
            is_complete=True,
            is_active=True,
        )
        superseded.save()
        parent.refresh_from_db()
        self.assertPathIsSet(parent, superseded)

        with mock.patch.object(CablePath, 'from_origin', wraps=CablePath.from_origin) as trace:
            create_cablepaths([channels[0]])

        # Expanding the parent must not retrace the explicitly requested first channel a second time.
        self.assertEqual(trace.call_args_list, [mock.call([channels[0]]), mock.call([channels[1]])])
        self.assertFalse(CablePath.objects.filter(pk=superseded.pk).exists())
        self.assertEqual(CablePath.objects.count(), 4)
        parent.refresh_from_db()
        self.assertPathIsNotSet(parent)
        for channel, peer in zip(channels, far):
            self.assertCurrentPathExists((channel, cable, peer), is_complete=True, is_active=True)
            self.assertCurrentPathExists(
                (peer, cable, channel), pk=peer_paths[peer.pk], is_complete=True, is_active=True
            )

    def test_124_update_dependent_objects_mirrors_cable_onto_raw_channel(self):
        """
        A channel subinterface written raw must inherit its parent's cable and trace in both directions once
        Interface.update_dependent_objects() is called. Refs: #23595
        """
        parent, channels = self._create_channelized_interface('et0', 4)
        channels[3].delete()
        far = [
            Interface.objects.create(device=self.device, name=f'xe{i}', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS)
            for i in range(4)
        ]
        cable = Cable(profile=CableProfileChoices.BREAKOUT_1C4P_4C1P, a_terminations=[parent], b_terminations=far)
        cable.clean()
        cable.save()

        channel = Interface(
            device=self.device, name='et0:4', type=InterfaceTypeChoices.TYPE_CHANNEL, parent=parent, channel_id=4
        )
        channel.save_base(raw=True)
        channel.refresh_from_db()
        self.assertIsNone(channel.cable_id)
        self.assertPathIsNotSet(channel)

        self.update_dependent_objects(channel)

        channel.refresh_from_db()
        self.assertEqual(channel.cable_id, cable.pk)
        self.assertEqual(channel.cable_positions, [4])
        self.assertCurrentPathExists((channel, cable, far[3]), is_complete=True, is_active=True)
        self.assertCurrentPathExists((far[3], cable, channel), is_complete=True, is_active=True)
        self.assertEqual(CablePath.objects.count(), 8)

    def _assert_hook_matches_save(self, channel, **attrs):
        """
        Assert that writing attrs to channel raw and calling update_dependent_objects() leaves the same cable
        attributes and CablePaths as a normal save().
        """
        def snapshot():
            interfaces = Interface.objects.order_by('pk').values_list(
                'pk', 'cable_id', 'cable_end', 'cable_connector', 'cable_positions', '_path__path'
            )
            paths = sorted((p.path, p.is_complete, p.is_active, p.is_split) for p in CablePath.objects.all())
            return list(interfaces), paths

        class Rollback(Exception):
            pass

        try:
            with transaction.atomic():
                instance = Interface.objects.get(pk=channel.pk)
                for name, value in attrs.items():
                    setattr(instance, name, value)
                instance.full_clean()
                instance.save()
                expected = snapshot()
                raise Rollback
        except Rollback:
            pass

        instance = Interface.objects.get(pk=channel.pk)
        for name, value in attrs.items():
            setattr(instance, name, value)
        instance.save_base(raw=True)
        self.update_dependent_objects(instance)

        self.assertEqual(snapshot(), expected)

    def _create_breakout(self, name, far_prefix):
        parent, channels = self._create_channelized_interface(name, 4)
        far = [
            Interface.objects.create(
                device=self.device, name=f'{far_prefix}{i}', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS
            )
            for i in range(4)
        ]
        cable = Cable(profile=CableProfileChoices.BREAKOUT_1C4P_4C1P, a_terminations=[parent], b_terminations=far)
        cable.clean()
        cable.save()
        return parent, channels, far, cable

    def test_125_update_dependent_objects_clears_raw_detached_channel(self):
        """
        A channel subinterface detached by a raw write must drop its mirrored cable attributes and paths. Refs: #23595
        """
        _, channels, far, _ = self._create_breakout('et0', 'xe')

        self._assert_hook_matches_save(
            channels[3], parent=None, channel_id=None, type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS
        )

        channel = Interface.objects.get(pk=channels[3].pk)
        self.assertIsNone(channel.cable_id)
        self.assertPathIsNotSet(channel)
        self.assertFalse(CablePath.objects.filter(_nodes__contains=channel).exists())

    def test_126_update_dependent_objects_retraces_raw_reparented_channel(self):
        """
        A channel subinterface moved to another channelized parent by a raw write must leave no path from its former
        parent's far end. Refs: #23595
        """
        parent1, channels1, far1, cable1 = self._create_breakout('et0', 'xe')
        parent2, channels2, far2, cable2 = self._create_breakout('et1', 'ge')
        channels2[3].delete()

        self._assert_hook_matches_save(channels1[3], parent=Interface.objects.get(pk=parent2.pk), name='et1:4')

        channel = Interface.objects.get(pk=channels1[3].pk)
        self.assertEqual(channel.cable_id, cable2.pk)
        self.assertCurrentPathExists((channel, cable2, far2[3]), is_complete=True, is_active=True)
        self.assertCurrentPathExists((far2[3], cable2, channel), is_complete=True, is_active=True)
        self.assertFalse(CablePath.objects.filter(_nodes__contains=cable1).filter(_nodes__contains=channel).exists())

    def test_127_update_dependent_objects_clears_channel_of_uncabled_parent(self):
        """
        A channel subinterface moved by a raw write to a channelized parent with no cable must drop its mirrored
        cable attributes and paths. Refs: #23595
        """
        _, channels, _, _ = self._create_breakout('et0', 'xe')
        parent2, channels2 = self._create_channelized_interface('et1', 4)
        channels2[3].delete()

        self._assert_hook_matches_save(channels[3], parent=Interface.objects.get(pk=parent2.pk), name='et1:4')

        channel = Interface.objects.get(pk=channels[3].pk)
        self.assertIsNone(channel.cable_id)
        self.assertFalse(CablePath.objects.filter(_nodes__contains=channel).exists())


class ChannelizedInterfaceTestCase(TestCase):
    """
    Test validation, properties, renaming, and REST/GraphQL filtering of channelized Interfaces and their channel
    subinterfaces. Cable-path and bulk-view coverage remain in their own specialized TestCase classes below;
    commit-dependent cascade side effects remain in the separate ChannelizedInterfaceRenameSideEffectsTestCase
    (a TransactionTestCase).
    """

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Generic', slug='generic')
        device_type = DeviceType.objects.create(manufacturer=manufacturer, model='Test Device')
        role = DeviceRole.objects.create(name='Device Role', slug='device-role')
        site = Site.objects.create(name='Site', slug='site')
        cls.device = Device.objects.create(site=site, device_type=device_type, role=role, name='Device 1')
        cls.parent = Interface.objects.create(
            device=cls.device, name='et0', type=InterfaceTypeChoices.TYPE_40GE_QSFP_PLUS, channels=4
        )

        # A second, isolated device for the kind=physical filter tests further below, so their pre-built channel
        # subinterface doesn't collide with the many ad hoc channel_id=1 children the tests above create against
        # cls.parent.
        cls.filter_device = Device.objects.create(site=site, device_type=device_type, role=role, name='Device 2')
        cls.filter_parent = Interface.objects.create(
            device=cls.filter_device, name='ft0', type=InterfaceTypeChoices.TYPE_40GE_QSFP_PLUS, channels=1
        )
        cls.filter_channel = Interface.objects.create(
            device=cls.filter_device, name='ft0:1', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS,
            parent=cls.filter_parent, channel_id=1
        )
        cls.filter_plain = Interface.objects.create(
            device=cls.filter_device, name='fx0', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS
        )

    # -- validation --------------------------------------------------------------------------------------------

    def test_valid_channel_subinterface(self):
        interface = Interface(
            device=self.device, name='et0:1', type=InterfaceTypeChoices.TYPE_CHANNEL, parent=self.parent, channel_id=1
        )
        interface.full_clean()  # Should not raise

    def test_channel_type_requires_channel_id(self):
        interface = Interface(
            device=self.device, name='et0:1', type=InterfaceTypeChoices.TYPE_CHANNEL, parent=self.parent
        )
        with self.assertRaises(ValidationError):
            interface.full_clean()

    def test_channel_id_allowed_on_specific_physical_type(self):
        # A channel subinterface may keep its own specific physical type (e.g. to record the actual transceiver
        # in use) instead of the generic "channel" type.
        interface = Interface(
            device=self.device, name='et0:1', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS,
            parent=self.parent, channel_id=1
        )
        interface.full_clean()  # Should not raise

    def test_channel_id_rejected_on_virtual_type(self):
        interface = Interface(
            device=self.device, name='et0:1', type=InterfaceTypeChoices.TYPE_VIRTUAL,
            parent=self.parent, channel_id=1
        )
        with self.assertRaises(ValidationError):
            interface.full_clean()

    def test_physical_type_parent_requires_channel_id(self):
        # A physical interface type may not simply be assigned a parent without also being bound to a channel
        interface = Interface(
            device=self.device, name='et0:1', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS, parent=self.parent
        )
        with self.assertRaises(ValidationError):
            interface.full_clean()

    def test_channel_id_rejected_on_lag_type(self):
        interface = Interface(
            device=self.device, name='et0:1', type=InterfaceTypeChoices.TYPE_LAG, parent=self.parent, channel_id=1
        )
        with self.assertRaises(ValidationError):
            interface.full_clean()

    def test_channel_subinterface_with_physical_type_is_not_wired(self):
        # A channel subinterface derives its cable from its parent and cannot be cabled directly, regardless of
        # whether it uses the generic "channel" type or its own specific physical type.
        interface = Interface.objects.create(
            device=self.device, name='et0:1', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS,
            parent=self.parent, channel_id=1
        )
        self.assertFalse(interface.is_wired)

    def test_channel_subinterface_with_physical_type_is_channel(self):
        # is_channel is identified by channel_id, not by type, so it must agree with is_wired for a channel
        # subinterface that keeps its own specific physical type.
        interface = Interface.objects.create(
            device=self.device, name='et0:1', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS,
            parent=self.parent, channel_id=1
        )
        self.assertTrue(interface.is_channel)

    def test_generic_channel_type_is_channel(self):
        interface = Interface.objects.create(
            device=self.device, name='et0:2', type=InterfaceTypeChoices.TYPE_CHANNEL,
            parent=self.parent, channel_id=2
        )
        self.assertTrue(interface.is_channel)

    def test_non_channel_interface_is_not_channel(self):
        interface = Interface.objects.create(
            device=self.device, name='xe0', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS
        )
        self.assertFalse(interface.is_channel)

    def test_channel_requires_parent(self):
        interface = Interface(
            device=self.device, name='et0:1', type=InterfaceTypeChoices.TYPE_CHANNEL, channel_id=1
        )
        with self.assertRaises(ValidationError):
            interface.full_clean()

    def test_channel_requires_channelized_parent(self):
        plain_parent = Interface.objects.create(
            device=self.device, name='xe0', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS
        )
        interface = Interface(
            device=self.device, name='xe0:1', type=InterfaceTypeChoices.TYPE_CHANNEL, parent=plain_parent, channel_id=1
        )
        with self.assertRaises(ValidationError):
            interface.full_clean()

    def test_channel_id_within_parent_range(self):
        interface = Interface(
            device=self.device, name='et0:5', type=InterfaceTypeChoices.TYPE_CHANNEL, parent=self.parent, channel_id=5
        )
        with self.assertRaises(ValidationError):
            interface.full_clean()

    def test_channels_and_channel_id_mutually_exclusive(self):
        interface = Interface(
            device=self.device, name='et0:1', type=InterfaceTypeChoices.TYPE_CHANNEL,
            parent=self.parent, channel_id=1, channels=4
        )
        with self.assertRaises(ValidationError):
            interface.full_clean()

    def test_channels_not_allowed_on_virtual_type(self):
        interface = Interface(
            device=self.device, name='vlan10', type=InterfaceTypeChoices.TYPE_VIRTUAL, channels=4
        )
        with self.assertRaises(ValidationError):
            interface.full_clean()

    def test_reduce_channels_below_bound_child_rejected(self):
        # Bind a channel to the highest channel of the parent, then attempt to reduce the parent's channel count
        Interface.objects.create(
            device=self.device, name='et0:4', type=InterfaceTypeChoices.TYPE_CHANNEL, parent=self.parent, channel_id=4
        )
        self.parent.channels = 2
        with self.assertRaises(ValidationError):
            self.parent.full_clean()

    def test_clear_channels_with_bound_child_rejected(self):
        # De-channelizing a parent entirely must be rejected while any channel subinterface is still bound to it
        Interface.objects.create(
            device=self.device, name='et0:1', type=InterfaceTypeChoices.TYPE_CHANNEL, parent=self.parent, channel_id=1
        )
        self.parent.channels = None
        with self.assertRaises(ValidationError):
            self.parent.full_clean()

    def test_clear_channels_without_bound_child_allowed(self):
        # De-channelizing is permitted once no channel subinterfaces remain bound to the parent
        self.parent.channels = None
        self.parent.full_clean()  # Should not raise

    def test_parent_channel_id_must_be_unique(self):
        Interface.objects.create(
            device=self.device, name='et0:1', type=InterfaceTypeChoices.TYPE_CHANNEL, parent=self.parent, channel_id=1
        )
        duplicate = Interface(
            device=self.device, name='et0:1b', type=InterfaceTypeChoices.TYPE_CHANNEL, parent=self.parent, channel_id=1
        )
        with self.assertRaises(ValidationError):
            duplicate.full_clean()

    def test_channel_id_rejected_on_interface_with_existing_cable_termination(self):
        # A channel subinterface's cable state is mirrored from its parent; an interface that already carries its
        # own direct cable connection cannot also be converted into one.
        interface = Interface.objects.create(
            device=self.device, name='xe0', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS
        )
        far = Interface.objects.create(
            device=self.device, name='xe1', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS
        )
        cable = Cable(a_terminations=[interface], b_terminations=[far])
        cable.clean()
        cable.save()

        interface.refresh_from_db()
        interface.parent = self.parent
        interface.channel_id = 1
        with self.assertRaises(ValidationError):
            interface.full_clean()

    # -- renaming ----------------------------------------------------------------------------------------------
    # Renaming a channelized parent interface updates the names of any channel subinterfaces which follow the
    # "<parent name>:<channel ID>" convention.

    def test_rename_updates_conforming_children(self):
        child = Interface.objects.create(
            device=self.device, name='et0:1', type=InterfaceTypeChoices.TYPE_CHANNEL, parent=self.parent, channel_id=1
        )

        self.parent.name = 'et1'
        with self.captureOnCommitCallbacks(execute=True):
            self.parent.save()

        child.refresh_from_db()
        self.assertEqual(child.name, 'et1:1')

    def test_rename_cascade_uses_save_state_db_not_router(self):
        # The deferred callback and child query/save must reuse self._state.db (the DB actually used by
        # save()), not re-invoke router.db_for_write() -- which could differ from an explicit save(using=...).
        # Django's own base Model.save() legitimately consults the router once per plain save() call (when no
        # explicit using= is given); the pre-fix mixin code consulted it twice more for the same instance during
        # the cascade. Spy on calls for the Interface model specifically to confirm only that one call remains.
        child = Interface.objects.create(
            device=self.device, name='et0:1', type=InterfaceTypeChoices.TYPE_CHANNEL, parent=self.parent, channel_id=1
        )

        self.parent.name = 'et1'
        real_db_for_write = router.db_for_write
        calls = []

        def spy(model, **hints):
            if model is Interface:
                calls.append(model)
            return real_db_for_write(model, **hints)

        with mock.patch('django.db.router.db_for_write', side_effect=spy):
            with self.captureOnCommitCallbacks(execute=True):
                self.parent.save()

        child.refresh_from_db()
        self.assertEqual(child.name, 'et1:1')
        self.assertEqual(
            len(calls), 1,
            "router.db_for_write(Interface) was consulted more than once; the rename cascade should reuse "
            "self._state.db instead of re-invoking the router."
        )

    def test_rename_leaves_nonconforming_children_untouched(self):
        child = Interface.objects.create(
            device=self.device, name='et0-custom', type=InterfaceTypeChoices.TYPE_CHANNEL, parent=self.parent,
            channel_id=1
        )

        self.parent.name = 'et1'
        with self.captureOnCommitCallbacks(execute=True):
            self.parent.save()

        child.refresh_from_db()
        self.assertEqual(child.name, 'et0-custom')

    def test_rename_skips_child_on_collision(self):
        colliding_child = Interface.objects.create(
            device=self.device, name='et0:1', type=InterfaceTypeChoices.TYPE_CHANNEL, parent=self.parent, channel_id=1
        )
        Interface.objects.create(device=self.device, name='et1:1', type=InterfaceTypeChoices.TYPE_VIRTUAL)

        self.parent.name = 'et1'
        with self.captureOnCommitCallbacks(execute=True):
            self.parent.save()

        colliding_child.refresh_from_db()
        self.assertEqual(colliding_child.name, 'et0:1')

    def test_rename_collision_on_one_child_does_not_block_others(self):
        # colliding_child conforms to the naming convention, so it reaches save() and genuinely hits
        # IntegrityError; a collision there must not block the other, non-colliding child's rename.
        colliding_child = Interface.objects.create(
            device=self.device, name='et0:1', type=InterfaceTypeChoices.TYPE_CHANNEL, parent=self.parent, channel_id=1
        )
        clear_child = Interface.objects.create(
            device=self.device, name='et0:2', type=InterfaceTypeChoices.TYPE_CHANNEL, parent=self.parent, channel_id=2
        )
        Interface.objects.create(device=self.device, name='et1:1', type=InterfaceTypeChoices.TYPE_VIRTUAL)

        self.parent.name = 'et1'
        with self.captureOnCommitCallbacks(execute=True):
            self.parent.save()

        colliding_child.refresh_from_db()
        clear_child.refresh_from_db()
        self.assertEqual(colliding_child.name, 'et0:1')
        self.assertEqual(clear_child.name, 'et1:2')

    def test_rename_cascade_is_deferred_until_transaction_commits(self):
        # A sibling object saved later in the same transaction (e.g. by a bulk view) must not be able to
        # silently undo the cascade by writing back a stale in-memory copy of the child's name.
        child = Interface.objects.create(
            device=self.device, name='et0:1', type=InterfaceTypeChoices.TYPE_CHANNEL, parent=self.parent, channel_id=1
        )

        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            self.parent.name = 'et1'
            self.parent.save()

            # Deferred until "commit" (running the captured callbacks below): not yet propagated.
            child.refresh_from_db()
            self.assertEqual(child.name, 'et0:1')

            # Simulate a sibling's own save() in the same batch, re-asserting the child's stale name — exactly
            # what BulkRenameView does when the same child is also selected in a bulk rename.
            stale_copy = Interface.objects.get(pk=child.pk)
            stale_copy.save()

        # The deferred cascade is the last write once the transaction commits: still renames the child.
        for callback in callbacks:
            callback()
        child.refresh_from_db()
        self.assertEqual(child.name, 'et1:1')

    def test_rename_of_non_channelized_interface_is_a_no_op(self):
        plain = Interface.objects.create(
            device=self.device, name='xe0', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS
        )
        plain.name = 'xe1'
        plain.save()  # Should not raise despite having no channel subinterfaces to check

    def test_rename_then_channelize_then_rename_again(self):
        # Renaming while channels is unset, then channelizing, then renaming again must correctly cascade the
        # second rename to any child created in between.
        interface = Interface.objects.create(
            device=self.device, name='zz0', type=InterfaceTypeChoices.TYPE_40GE_QSFP_PLUS
        )
        interface.name = 'zz1'
        interface.save()  # Not yet channelized: no cascade, but _original_name must become 'zz1'

        interface.channels = 4
        interface.save()
        child = Interface.objects.create(
            device=self.device, name='zz1:1', type=InterfaceTypeChoices.TYPE_CHANNEL, parent=interface, channel_id=1
        )

        interface.name = 'zz2'
        with self.captureOnCommitCallbacks(execute=True):
            interface.save()

        child.refresh_from_db()
        self.assertEqual(child.name, 'zz2:1')

    def test_original_name_is_set_for_an_instance_built_without_a_name_kwarg(self):
        # An instance constructed without passing name= (so __init__ caches _original_name as None) must still
        # cascade correctly once a name and channels are assigned and it's saved for the first time.
        interface = Interface(device=self.device, type=InterfaceTypeChoices.TYPE_40GE_QSFP_PLUS)
        interface.name = 'zz0'
        interface.channels = 4
        interface.save()
        child = Interface.objects.create(
            device=self.device, name='zz0:1', type=InterfaceTypeChoices.TYPE_CHANNEL, parent=interface, channel_id=1
        )

        interface.name = 'zz1'
        with self.captureOnCommitCallbacks(execute=True):
            interface.save()

        child.refresh_from_db()
        self.assertEqual(child.name, 'zz1:1')

    def test_save_with_update_fields_excluding_name_does_not_cascade(self):
        # A save() that explicitly excludes 'name' from update_fields does not persist the in-memory name change,
        # so it must not cascade a rename to children, nor treat that unpersisted name as the new baseline.
        child = Interface.objects.create(
            device=self.device, name='et0:1', type=InterfaceTypeChoices.TYPE_CHANNEL, parent=self.parent, channel_id=1
        )

        self.parent.name = 'et1'
        with self.captureOnCommitCallbacks(execute=True):
            self.parent.save(update_fields=['description'])

        self.parent.refresh_from_db()
        child.refresh_from_db()
        self.assertEqual(self.parent.name, 'et0')  # Not persisted
        self.assertEqual(child.name, 'et0:1')  # Not cascaded

    def test_generator_update_fields_cascades_rename(self):
        # A one-shot iterable naming 'name' must still persist the rename and cascade it.
        child = Interface.objects.create(
            device=self.device, name='et0:1', type=InterfaceTypeChoices.TYPE_CHANNEL, parent=self.parent, channel_id=1
        )

        self.parent.name = 'et1'
        with self.captureOnCommitCallbacks(execute=True):
            self.parent.save(update_fields=(field for field in ('name',)))

        self.parent.refresh_from_db()
        child.refresh_from_db()
        self.assertEqual(self.parent.name, 'et1')
        self.assertEqual(child.name, 'et1:1')

    def test_update_fields_excluding_name_does_not_desync_later_full_rename(self):
        # A later full save() must still correctly cascade, proving the earlier partial save didn't refresh
        # _original_name to its unpersisted in-memory value.
        child = Interface.objects.create(
            device=self.device, name='et0:1', type=InterfaceTypeChoices.TYPE_CHANNEL, parent=self.parent, channel_id=1
        )

        self.parent.name = 'et1'
        self.parent.save(update_fields=['description'])  # Not persisted; DB name is still 'et0'

        with self.captureOnCommitCallbacks(execute=True):
            self.parent.save()  # Full save: persists 'et1', cascading from the true prior (DB) name 'et0'

        child.refresh_from_db()
        self.assertEqual(child.name, 'et1:1')

    # -- kind=physical filtering ---------------------------------------------------------------------------------
    # A channel subinterface is excluded from kind=physical (REST) / kind: PHYSICAL (GraphQL), even when it keeps
    # its own specific physical type rather than the generic "channel" type -- matching Interface.is_wired, since
    # it derives its cable from its channelized parent and cannot be cabled directly.

    def test_rest_kind_physical_excludes_channel_subinterface(self):
        filterset = InterfaceFilterSet({'kind': 'physical'}, Interface.objects.all())
        results = set(filterset.qs.values_list('pk', flat=True))
        self.assertIn(self.filter_parent.pk, results)
        self.assertIn(self.filter_plain.pk, results)
        self.assertNotIn(self.filter_channel.pk, results)

    def test_graphql_kind_physical_excludes_channel_subinterface(self):
        user = User.objects.create_user(username='testuser', is_superuser=True)
        client = Client()
        client.force_login(user)

        query = '{ interface_list(filters: {kind: KIND_PHYSICAL}) { id } }'
        response = client.post(
            reverse('graphql'), data=json.dumps({'query': query}), content_type='application/json'
        )
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertNotIn('errors', data)
        result_ids = {int(r['id']) for r in data['data']['interface_list']}
        self.assertIn(self.filter_parent.pk, result_ids)
        self.assertIn(self.filter_plain.pk, result_ids)
        self.assertNotIn(self.filter_channel.pk, result_ids)


class ChannelizedInterfaceRenameSideEffectsTestCase(TransactionTestCase):
    """
    Test that a cascaded channel subinterface rename behaves as a full save() (updating _name and last_updated,
    and recording an ObjectChange), not merely as a raw name update. Uses TransactionTestCase, not TestCase, so
    the request's transaction really commits and on_commit() fires inline as in production — under TestCase the
    whole test runs inside one uncommitted transaction, and captureOnCommitCallbacks() would only fire the
    deferred rename after the request (and its changelog's current_request context) has already torn down.
    """

    def setUp(self):
        self.user = User.objects.create_user(username='testuser', is_superuser=True)
        self.token = Token.objects.create(user=self.user)
        self.header = {'HTTP_AUTHORIZATION': f'Bearer {TOKEN_PREFIX}{self.token.key}.{self.token.token}'}
        self.client = APIClient()

        manufacturer = Manufacturer.objects.create(name='Generic', slug='generic')
        device_type = DeviceType.objects.create(manufacturer=manufacturer, model='Test Device')
        role = DeviceRole.objects.create(name='Device Role', slug='device-role')
        site = Site.objects.create(name='Site', slug='site')
        self.device = Device.objects.create(site=site, device_type=device_type, role=role, name='Device 1')
        self.parent = Interface.objects.create(
            device=self.device, name='et0', type=InterfaceTypeChoices.TYPE_40GE_QSFP_PLUS, channels=4
        )
        self.child = Interface.objects.create(
            device=self.device, name='et0:1', type=InterfaceTypeChoices.TYPE_CHANNEL, parent=self.parent,
            channel_id=1
        )

    def _rename_parent(self):
        url = reverse('dcim-api:interface-detail', kwargs={'pk': self.parent.pk})
        response = self.client.patch(url, {'name': 'et1'}, format='json', **self.header)
        self.assertEqual(response.status_code, 200, response.data)

    def test_rename_updates_child_name_ordering_field(self):
        self._rename_parent()

        self.child.refresh_from_db()
        self.assertEqual(self.child.name, 'et1:1')
        self.assertEqual(self.child._name, naturalize_interface('et1:1', max_length=100))

    def test_rename_bumps_child_last_updated(self):
        original_last_updated = self.child.last_updated

        self._rename_parent()

        self.child.refresh_from_db()
        self.assertGreater(self.child.last_updated, original_last_updated)

    def test_rename_records_child_changelog_entry(self):
        self._rename_parent()

        objectchange = ObjectChange.objects.filter(
            action=ObjectChangeActionChoices.ACTION_UPDATE,
            changed_object_type=ContentType.objects.get_for_model(Interface),
            changed_object_id=self.child.pk,
        ).first()
        self.assertIsNotNone(objectchange, "No ObjectChange was recorded for the cascaded child rename")
        self.assertEqual(objectchange.prechange_data['name'], 'et0:1')
        self.assertEqual(objectchange.postchange_data['name'], 'et1:1')


class ChannelizedInterfaceTemplateTestCase(TestCase):
    """
    Test validation, instantiation-time replication, and renaming of channelized InterfaceTemplates and their
    channel subinterface templates.
    """

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Generic', slug='generic')
        cls.device_type = DeviceType.objects.create(manufacturer=manufacturer, model='Test Device', slug='test-device')
        cls.role = DeviceRole.objects.create(name='Device Role', slug='device-role')
        cls.site = Site.objects.create(name='Site', slug='site')
        cls.parent = InterfaceTemplate.objects.create(
            device_type=cls.device_type, name='et0', type=InterfaceTypeChoices.TYPE_40GE_QSFP_PLUS, channels=4
        )

        # A second, isolated device type with its own pre-built channel subinterface templates, for the
        # instantiation-replication test below -- so its four pre-existing channel_id 1-4 children don't collide
        # with the many ad hoc children the validation/rename tests create against cls.parent.
        cls.replication_device_type = DeviceType.objects.create(
            manufacturer=manufacturer, model='Replication Device', slug='replication-device'
        )
        replication_parent = InterfaceTemplate.objects.create(
            device_type=cls.replication_device_type, name='et0', type=InterfaceTypeChoices.TYPE_40GE_QSFP_PLUS,
            channels=4
        )
        for i in range(1, 5):
            InterfaceTemplate.objects.create(
                device_type=cls.replication_device_type,
                name=f'et0:{i}',
                type=InterfaceTypeChoices.TYPE_CHANNEL,
                parent=replication_parent,
                channel_id=i,
            )

    # -- instantiation-time replication -------------------------------------------------------------------------

    def test_channelization_replicated_on_instantiation(self):
        device = Device.objects.create(
            site=self.site, device_type=self.replication_device_type, role=self.role, name='Device 1'
        )

        # The channelized parent carries its channel count
        parent = device.interfaces.get(name='et0')
        self.assertEqual(parent.channels, 4)
        self.assertIsNone(parent.channel_id)

        # Each channel subinterface carries its channel ID and is bound to the instantiated parent interface
        for i in range(1, 5):
            channel = device.interfaces.get(name=f'et0:{i}')
            self.assertEqual(channel.channel_id, i)
            self.assertIsNone(channel.channels)
            self.assertEqual(channel.parent, parent)

    # -- validation ----------------------------------------------------------------------------------------------

    def test_parent_template_validation(self):
        # A parent template must belong to the same device type
        other_type = DeviceType.objects.create(
            manufacturer=self.device_type.manufacturer, model='Other Device', slug='other-device'
        )
        template = InterfaceTemplate(
            device_type=other_type, name='et0:1', type=InterfaceTypeChoices.TYPE_CHANNEL,
            parent=self.parent, channel_id=1
        )
        with self.assertRaises(ValidationError):
            template.full_clean()

    def test_template_channel_id_allowed_on_specific_physical_type(self):
        # A channel subinterface template may keep its own specific physical type (e.g. to record the actual
        # transceiver in use) instead of the generic "channel" type.
        template = InterfaceTemplate(
            device_type=self.device_type, name='et0:1', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS,
            parent=self.parent, channel_id=1
        )
        template.full_clean()  # Should not raise

    def test_template_parent_channel_id_must_be_unique(self):
        InterfaceTemplate.objects.create(
            device_type=self.device_type, name='et0:1', type=InterfaceTypeChoices.TYPE_CHANNEL,
            parent=self.parent, channel_id=1
        )
        duplicate = InterfaceTemplate(
            device_type=self.device_type, name='et0:1b', type=InterfaceTypeChoices.TYPE_CHANNEL,
            parent=self.parent, channel_id=1
        )
        with self.assertRaises(ValidationError):
            duplicate.full_clean()

    def test_template_channel_id_within_parent_range(self):
        # A channel_id beyond the parent's channel count is rejected at the template level
        template = InterfaceTemplate(
            device_type=self.device_type, name='et0:5', type=InterfaceTypeChoices.TYPE_CHANNEL,
            parent=self.parent, channel_id=5
        )
        with self.assertRaises(ValidationError):
            template.full_clean()

    def test_template_channel_requires_channelized_parent(self):
        # A channel template bound to a non-channelized parent template is rejected
        plain_parent = InterfaceTemplate.objects.create(
            device_type=self.device_type, name='xe0', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS
        )
        template = InterfaceTemplate(
            device_type=self.device_type, name='xe0:1', type=InterfaceTypeChoices.TYPE_CHANNEL,
            parent=plain_parent, channel_id=1
        )
        with self.assertRaises(ValidationError):
            template.full_clean()

    def test_template_channel_id_requires_parent(self):
        # A channel_id with no parent assigned is rejected, regardless of type
        template = InterfaceTemplate(
            device_type=self.device_type, name='xe1', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS,
            channel_id=1
        )
        with self.assertRaises(ValidationError):
            template.full_clean()

    def test_template_reduce_channels_below_bound_child_rejected(self):
        # Bind a channel to the highest channel of the parent, then attempt to reduce the parent's channel count
        InterfaceTemplate.objects.create(
            device_type=self.device_type, name='et0:4', type=InterfaceTypeChoices.TYPE_CHANNEL,
            parent=self.parent, channel_id=4
        )
        self.parent.channels = 2
        with self.assertRaises(ValidationError):
            self.parent.full_clean()

    def test_template_clear_channels_with_bound_child_rejected(self):
        # De-channelizing a parent template entirely is rejected while a channel subinterface template is bound to it
        InterfaceTemplate.objects.create(
            device_type=self.device_type, name='et0:1', type=InterfaceTypeChoices.TYPE_CHANNEL,
            parent=self.parent, channel_id=1
        )
        self.parent.channels = None
        with self.assertRaises(ValidationError):
            self.parent.full_clean()

    # -- renaming ------------------------------------------------------------------------------------------------
    # Renaming a channelized parent InterfaceTemplate updates the names of any channel subinterface templates
    # which follow the "<parent name>:<channel ID>" convention.

    def test_rename_updates_conforming_children(self):
        child = InterfaceTemplate.objects.create(
            device_type=self.device_type, name='et0:1', type=InterfaceTypeChoices.TYPE_CHANNEL,
            parent=self.parent, channel_id=1
        )

        self.parent.name = 'et1'
        with self.captureOnCommitCallbacks(execute=True):
            self.parent.save()

        child.refresh_from_db()
        self.assertEqual(child.name, 'et1:1')

    def test_rename_leaves_nonconforming_children_untouched(self):
        child = InterfaceTemplate.objects.create(
            device_type=self.device_type, name='et0-custom', type=InterfaceTypeChoices.TYPE_CHANNEL,
            parent=self.parent, channel_id=1
        )

        self.parent.name = 'et1'
        with self.captureOnCommitCallbacks(execute=True):
            self.parent.save()

        child.refresh_from_db()
        self.assertEqual(child.name, 'et0-custom')

    def test_rename_skips_child_on_collision(self):
        colliding_child = InterfaceTemplate.objects.create(
            device_type=self.device_type, name='et0:1', type=InterfaceTypeChoices.TYPE_CHANNEL,
            parent=self.parent, channel_id=1
        )
        InterfaceTemplate.objects.create(
            device_type=self.device_type, name='et1:1', type=InterfaceTypeChoices.TYPE_VIRTUAL
        )

        self.parent.name = 'et1'
        with self.captureOnCommitCallbacks(execute=True):
            self.parent.save()

        colliding_child.refresh_from_db()
        self.assertEqual(colliding_child.name, 'et0:1')

    def test_rename_does_not_collide_across_device_types(self):
        # A same-named channel subinterface template under a different device type must not block the rename
        other_type = DeviceType.objects.create(
            manufacturer=self.device_type.manufacturer, model='Other Device', slug='other-device'
        )
        InterfaceTemplate.objects.create(
            device_type=other_type, name='et1:1', type=InterfaceTypeChoices.TYPE_VIRTUAL
        )
        child = InterfaceTemplate.objects.create(
            device_type=self.device_type, name='et0:1', type=InterfaceTypeChoices.TYPE_CHANNEL,
            parent=self.parent, channel_id=1
        )

        self.parent.name = 'et1'
        with self.captureOnCommitCallbacks(execute=True):
            self.parent.save()

        child.refresh_from_db()
        self.assertEqual(child.name, 'et1:1')

    def test_rename_collision_on_one_child_does_not_block_others(self):
        # Each child template is renamed independently: a collision on one must not prevent another,
        # non-colliding subinterface template in the same batch from being renamed.
        colliding_child = InterfaceTemplate.objects.create(
            device_type=self.device_type, name='et0:1', type=InterfaceTypeChoices.TYPE_CHANNEL,
            parent=self.parent, channel_id=1
        )
        clear_child = InterfaceTemplate.objects.create(
            device_type=self.device_type, name='et0:2', type=InterfaceTypeChoices.TYPE_CHANNEL,
            parent=self.parent, channel_id=2
        )
        InterfaceTemplate.objects.create(
            device_type=self.device_type, name='et1:1', type=InterfaceTypeChoices.TYPE_VIRTUAL
        )

        self.parent.name = 'et1'
        with self.captureOnCommitCallbacks(execute=True):
            self.parent.save()

        colliding_child.refresh_from_db()
        clear_child.refresh_from_db()
        self.assertEqual(colliding_child.name, 'et0:1')
        self.assertEqual(clear_child.name, 'et1:2')

    def test_rename_cascade_is_deferred_until_transaction_commits(self):
        # See the identical test on Interface: the cascade must not run until the enclosing transaction commits,
        # so a sibling template saved later in the same transaction cannot silently undo it.
        child = InterfaceTemplate.objects.create(
            device_type=self.device_type, name='et0:1', type=InterfaceTypeChoices.TYPE_CHANNEL,
            parent=self.parent, channel_id=1
        )

        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            self.parent.name = 'et1'
            self.parent.save()

            child.refresh_from_db()
            self.assertEqual(child.name, 'et0:1')

            stale_copy = InterfaceTemplate.objects.get(pk=child.pk)
            stale_copy.save()

        for callback in callbacks:
            callback()
        child.refresh_from_db()
        self.assertEqual(child.name, 'et1:1')


class ChannelizedBulkCreateTestCase(ViewTestCase):
    """
    Test channel_id pattern expansion when bulk-creating channel subinterfaces (and interface templates) so that each
    generated object receives a distinct channel_id.
    """

    def setUp(self):
        super().setUp()
        manufacturer = Manufacturer.objects.create(name='Generic', slug='generic')
        self.device_type = DeviceType.objects.create(
            manufacturer=manufacturer, model='Test Device', slug='test-device'
        )
        role = DeviceRole.objects.create(name='Device Role', slug='device-role')
        site = Site.objects.create(name='Site', slug='site')
        self.device = Device.objects.create(
            site=site, device_type=self.device_type, role=role, name='Device 1'
        )

    def test_bulk_create_channel_subinterfaces(self):
        parent = Interface.objects.create(
            device=self.device, name='et0', type=InterfaceTypeChoices.TYPE_40GE_QSFP_PLUS, channels=4
        )
        self.add_permissions('dcim.add_interface', 'dcim.view_interface', 'dcim.view_device')

        request_data = {
            'device': self.device.pk,
            'name': 'et0:[1-4]',
            'type': InterfaceTypeChoices.TYPE_CHANNEL,
            'parent': parent.pk,
            'channel_id': '[1-4]',
        }
        response = self.client.post(reverse('dcim:interface_add'), request_data)
        self.assertHttpStatus(response, 302)

        # Four channel subinterfaces are created, each bound to a distinct channel on the parent
        channels = Interface.objects.filter(parent=parent).order_by('channel_id')
        self.assertEqual(channels.count(), 4)
        for i, channel in enumerate(channels, start=1):
            self.assertEqual(channel.name, f'et0:{i}')
            self.assertEqual(channel.channel_id, i)

    def test_bulk_create_channel_subinterface_templates(self):
        parent = InterfaceTemplate.objects.create(
            device_type=self.device_type, name='et0', type=InterfaceTypeChoices.TYPE_40GE_QSFP_PLUS, channels=4
        )
        self.add_permissions('dcim.add_interfacetemplate', 'dcim.view_interfacetemplate', 'dcim.view_devicetype')

        request_data = {
            'device_type': self.device_type.pk,
            'name': 'et0:[1-4]',
            'type': InterfaceTypeChoices.TYPE_CHANNEL,
            'parent': parent.pk,
            'channel_id': '[1-4]',
        }
        response = self.client.post(reverse('dcim:interfacetemplate_add'), request_data)
        self.assertHttpStatus(response, 302)

        templates = InterfaceTemplate.objects.filter(parent=parent).order_by('channel_id')
        self.assertEqual(templates.count(), 4)
        for i, template in enumerate(templates, start=1):
            self.assertEqual(template.name, f'et0:{i}')
            self.assertEqual(template.channel_id, i)


class ChannelizedInterfaceViewTestCase(ViewTestCase):
    """
    Test the UI views of a cabled channelized interface, which carries no cable path of its own.
    """

    def setUp(self):
        super().setUp()
        manufacturer = Manufacturer.objects.create(name='Generic', slug='generic')
        device_type = DeviceType.objects.create(manufacturer=manufacturer, model='Test Device', slug='test-device')
        role = DeviceRole.objects.create(name='Device Role', slug='device-role')
        site = Site.objects.create(name='Site', slug='site')
        self.device = Device.objects.create(site=site, device_type=device_type, role=role, name='Device 1')
        self.parent, self.channels = self._create_parent('et0')
        self.far = self._create_far_interfaces('xe', 4)
        Cable(
            profile=CableProfileChoices.BREAKOUT_1C4P_4C1P,
            a_terminations=[self.parent],
            b_terminations=self.far,
        ).save()
        self.add_permissions('dcim.view_interface', 'dcim.view_cable', 'dcim.view_device')

    def _create_parent(self, name, channel_ids=range(1, 5)):
        parent = Interface.objects.create(
            device=self.device, name=name, type=InterfaceTypeChoices.TYPE_40GE_QSFP_PLUS, channels=4
        )
        channels = [
            Interface.objects.create(
                device=self.device, name=f'{name}:{i}', type=InterfaceTypeChoices.TYPE_CHANNEL, parent=parent,
                channel_id=i
            )
            for i in channel_ids
        ]
        return parent, channels

    def _create_far_interfaces(self, prefix, count):
        return [
            Interface.objects.create(
                device=self.device, name=f'{prefix}{i}', type=InterfaceTypeChoices.TYPE_10GE_SFP_PLUS
            )
            for i in range(count)
        ]

    @tag('regression')  # Issue #23491
    def test_connection_panel_shows_channel_paths(self):
        response = self.client.get(self.parent.get_absolute_url())
        self.assertHttpStatus(response, 200)

        # The parent has no path of its own, so the panel reports each channel's path instead
        self.assertNotContains(response, 'Not Reachable')
        self.assertContains(response, 'Reachable', count=4)
        for channel, far in zip(self.channels, self.far):
            self.assertContains(response, reverse('dcim:interface_trace', kwargs={'pk': channel.pk}))
            self.assertContains(response, f'href="{far.get_absolute_url()}"')

    @tag('regression')  # Issue #23491
    def test_trace_lists_channel_paths(self):
        url = reverse('dcim:interface_trace', kwargs={'pk': self.parent.pk})
        channel_paths = [channel.path for channel in Interface.objects.filter(parent=self.parent)]
        self.assertNotIn(None, channel_paths)

        response = self.client.get(url)
        self.assertHttpStatus(response, 200)
        self.assertNotContains(response, 'No paths found')
        self.assertCountEqual(response.context['related_paths'], channel_paths)
        self.assertIn(response.context['path'], channel_paths)

        # A specific channel's path may be selected
        response = self.client.get(url, {'cablepath_id': channel_paths[2].pk})
        self.assertEqual(response.context['path'], channel_paths[2])

    def test_trace_orders_paths_by_channel(self):
        # Retrace the first channel so that its path is the most recently created
        channel = Interface.objects.get(pk=self.channels[0].pk)
        channel.path.delete()
        create_cablepaths([Interface.objects.get(pk=channel.pk)])
        channel_paths = [
            channel.path for channel in Interface.objects.filter(parent=self.parent).order_by('channel_id')
        ]
        self.assertEqual(max(path.pk for path in channel_paths), channel_paths[0].pk)

        url = reverse('dcim:interface_trace', kwargs={'pk': self.parent.pk})
        response = self.client.get(url)
        self.assertEqual(list(response.context['related_paths']), channel_paths)
        self.assertEqual(response.context['path'], channel_paths[0])

    def test_channel_paths_respect_view_permission(self):
        # Replace the unconstrained permission with one which excludes the last two channels
        ObjectPermission.objects.filter(users=self.user).delete()
        self.add_permissions('dcim.view_cable', 'dcim.view_device')
        hidden = self.channels[2:]
        obj_perm = ObjectPermission.objects.create(
            name='Visible interfaces',
            actions=['view'],
            constraints={'id__in': [
                i.pk for i in (self.parent, *self.channels[:2], *self.far)
            ]},
        )
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ContentType.objects.get_for_model(Interface))

        response = self.client.get(self.parent.get_absolute_url())
        self.assertHttpStatus(response, 200)
        for channel in self.channels[:2]:
            self.assertContains(response, reverse('dcim:interface_trace', kwargs={'pk': channel.pk}))
        for channel in hidden:
            self.assertNotContains(response, reverse('dcim:interface_trace', kwargs={'pk': channel.pk}))

        response = self.client.get(reverse('dcim:interface_trace', kwargs={'pk': self.parent.pk}))
        self.assertHttpStatus(response, 200)
        visible_paths = [Interface.objects.get(pk=channel.pk).path for channel in self.channels[:2]]
        self.assertEqual(list(response.context['related_paths']), visible_paths)

        # A hidden channel's path must not be selectable
        hidden_path = Interface.objects.get(pk=hidden[0].pk).path
        response = self.client.get(
            reverse('dcim:interface_trace', kwargs={'pk': self.parent.pk}), {'cablepath_id': hidden_path.pk}
        )
        self.assertEqual(response.context['path'], visible_paths[0])

    def test_trace_ignores_invalid_cablepath_id(self):
        url = reverse('dcim:interface_trace', kwargs={'pk': self.parent.pk})
        first_path = Interface.objects.get(pk=self.channels[0].pk).path

        # A path belonging to another interface must not be selectable
        near, far = self._create_far_interfaces('ge', 2)
        Cable(a_terminations=[near], b_terminations=[far]).save()
        foreign_path = Interface.objects.get(pk=near.pk).path
        self.assertIsNotNone(foreign_path)

        for cablepath_id in (foreign_path.pk, 'invalid'):
            response = self.client.get(url, {'cablepath_id': cablepath_id})
            self.assertHttpStatus(response, 200)
            self.assertEqual(response.context['path'], first_path)

    def test_partially_cabled_far_end(self):
        parent, channels = self._create_parent('et1')
        far = self._create_far_interfaces('te', 2)
        Cable(
            profile=CableProfileChoices.BREAKOUT_1C4P_4C1P,
            a_terminations=[parent],
            b_terminations=far,
        ).save()

        response = self.client.get(parent.get_absolute_url())
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'Not Reachable', count=2)
        for channel in channels:
            self.assertContains(response, reverse('dcim:interface_trace', kwargs={'pk': channel.pk}))
        for interface in far:
            self.assertContains(response, f'href="{interface.get_absolute_url()}"')

    def test_missing_channel_interfaces(self):
        parent, _ = self._create_parent('et1', channel_ids=())
        Cable(
            profile=CableProfileChoices.BREAKOUT_1C4P_4C1P,
            a_terminations=[parent],
            b_terminations=self._create_far_interfaces('te', 4),
        ).save()

        response = self.client.get(parent.get_absolute_url())
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'No channel interfaces found')

        response = self.client.get(reverse('dcim:interface_trace', kwargs={'pk': parent.pk}))
        self.assertHttpStatus(response, 200)
        self.assertIsNone(response.context['path'])
        self.assertContains(response, 'No paths found')

    def test_unprofiled_cable(self):
        parent, channels = self._create_parent('et1')
        far = self._create_far_interfaces('te', 1)
        Cable(a_terminations=[parent], b_terminations=far).save()
        trace_url = reverse('dcim:interface_trace', kwargs={'pk': parent.pk})

        # An unprofiled cable carries no per-channel paths, so the panel explains why instead of listing channels
        response = self.client.get(parent.get_absolute_url())
        self.assertHttpStatus(response, 200)
        self.assertContains(response, 'A cable profile is required to trace individual channels.')
        self.assertNotContains(response, 'Not Reachable')
        self.assertNotContains(response, trace_url)

        response = self.client.get(trace_url)
        self.assertHttpStatus(response, 200)
        self.assertIsNone(response.context['path'])

    def test_non_channelized_interface(self):
        near, far = self._create_far_interfaces('ge', 2)
        Cable(a_terminations=[near], b_terminations=[far]).save()

        response = self.client.get(near.get_absolute_url())
        self.assertHttpStatus(response, 200)
        self.assertContains(response, reverse('dcim:interface_trace', kwargs={'pk': near.pk}))
        self.assertContains(response, 'Reachable', count=1)
        self.assertNotContains(response, 'Not Reachable')
        self.assertContains(response, f'href="{far.get_absolute_url()}"')
