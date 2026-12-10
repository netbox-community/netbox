import copy
import json
import re
import warnings
from types import SimpleNamespace

from django import forms
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db.models import QuerySet
from django.templatetags.static import static
from django.test import TestCase, override_settings, tag
from django.utils import translation
from django.utils.functional import Promise
from django.utils.html import escape
from django.utils.translation import gettext

from core.models import ObjectType
from dcim.models import Rack, Region, Site
from extras.models import Tag
from ipam.models import VLAN
from netbox.choices import ColorChoices, ImportFormatChoices
from users.models import ObjectPermission, User
from utilities.choices import Choice, ChoiceSet
from utilities.forms.bulk_import import BulkImportForm
from utilities.forms.fields import ChoiceField, CommentField, JSONField, MultipleChoiceField, TypedChoiceField
from utilities.forms.fields.csv import CSVModelChoiceField, CSVModelMultipleChoiceField, CSVSelectWidget
from utilities.forms.fields.dynamic import (
    DynamicChoiceField,
    DynamicModelChoiceField,
    DynamicModelMultipleChoiceField,
    DynamicMultipleChoiceField,
)
from utilities.forms.fields.generic import GenericObjectChoiceField
from utilities.forms.forms import BulkRenameForm, CSVModelForm
from utilities.forms.mixins import GenericObjectFormMixin
from utilities.forms.rendering import FieldSet
from utilities.forms.utils import (
    add_blank_choice,
    expand_alphanumeric_pattern,
    expand_ipnetwork_pattern,
    get_capacity_unit_label,
    get_field_value,
    parse_numeric_range,
)
from utilities.forms.widgets.select import AvailableOptions, ColorSelect, HTMXSelect, Select, SelectedOptions


class ExpandIPNetworkTestCase(TestCase):
    """
    Validate the operation of expand_ipnetwork_pattern().
    """
    def test_ipv4_range(self):
        input = '1.2.3.[9-10]/32'
        output = sorted([
            '1.2.3.9/32',
            '1.2.3.10/32',
        ])

        self.assertEqual(sorted(expand_ipnetwork_pattern(input, 4)), output)

    def test_ipv4_set(self):
        input = '1.2.3.[4,44]/32'
        output = sorted([
            '1.2.3.4/32',
            '1.2.3.44/32',
        ])

        self.assertEqual(sorted(expand_ipnetwork_pattern(input, 4)), output)

    def test_ipv4_multiple_ranges(self):
        input = '1.[9-10].3.[9-11]/32'
        output = sorted([
            '1.9.3.9/32',
            '1.9.3.10/32',
            '1.9.3.11/32',
            '1.10.3.9/32',
            '1.10.3.10/32',
            '1.10.3.11/32',
        ])

        self.assertEqual(sorted(expand_ipnetwork_pattern(input, 4)), output)

    def test_ipv4_multiple_sets(self):
        input = '1.[2,22].3.[4,44]/32'
        output = sorted([
            '1.2.3.4/32',
            '1.2.3.44/32',
            '1.22.3.4/32',
            '1.22.3.44/32',
        ])

        self.assertEqual(sorted(expand_ipnetwork_pattern(input, 4)), output)

    def test_ipv4_set_and_range(self):
        input = '1.[2,22].3.[9-11]/32'
        output = sorted([
            '1.2.3.9/32',
            '1.2.3.10/32',
            '1.2.3.11/32',
            '1.22.3.9/32',
            '1.22.3.10/32',
            '1.22.3.11/32',
        ])

        self.assertEqual(sorted(expand_ipnetwork_pattern(input, 4)), output)

    def test_ipv6_range(self):
        input = 'fec::abcd:[9-b]/64'
        output = sorted([
            'fec::abcd:9/64',
            'fec::abcd:a/64',
            'fec::abcd:b/64',
        ])

        self.assertEqual(sorted(expand_ipnetwork_pattern(input, 6)), output)

    def test_ipv6_range_multichar_field(self):
        input = 'fec::abcd:[f-11]/64'
        output = sorted([
            'fec::abcd:f/64',
            'fec::abcd:10/64',
            'fec::abcd:11/64',
        ])

        self.assertEqual(sorted(expand_ipnetwork_pattern(input, 6)), output)

    def test_ipv6_set(self):
        input = 'fec::abcd:[9,ab]/64'
        output = sorted([
            'fec::abcd:9/64',
            'fec::abcd:ab/64',
        ])

        self.assertEqual(sorted(expand_ipnetwork_pattern(input, 6)), output)

    def test_ipv6_multiple_ranges(self):
        input = 'fec::[1-2]bcd:[9-b]/64'
        output = sorted([
            'fec::1bcd:9/64',
            'fec::1bcd:a/64',
            'fec::1bcd:b/64',
            'fec::2bcd:9/64',
            'fec::2bcd:a/64',
            'fec::2bcd:b/64',
        ])

        self.assertEqual(sorted(expand_ipnetwork_pattern(input, 6)), output)

    def test_ipv6_multiple_sets(self):
        input = 'fec::[a,f]bcd:[9,ab]/64'
        output = sorted([
            'fec::abcd:9/64',
            'fec::abcd:ab/64',
            'fec::fbcd:9/64',
            'fec::fbcd:ab/64',
        ])

        self.assertEqual(sorted(expand_ipnetwork_pattern(input, 6)), output)

    def test_ipv6_set_and_range(self):
        input = 'fec::[dead,beaf]:[9-b]/64'
        output = sorted([
            'fec::dead:9/64',
            'fec::dead:a/64',
            'fec::dead:b/64',
            'fec::beaf:9/64',
            'fec::beaf:a/64',
            'fec::beaf:b/64',
        ])

        self.assertEqual(sorted(expand_ipnetwork_pattern(input, 6)), output)

    def test_invalid_address_family(self):
        with self.assertRaisesRegex(Exception, 'Invalid IP address family: 5'):
            sorted(expand_ipnetwork_pattern(None, 5))

    def test_invalid_non_pattern(self):
        with self.assertRaises(ValueError):
            sorted(expand_ipnetwork_pattern('1.2.3.4/32', 4))

    def test_invalid_range(self):
        with self.assertRaises(ValueError):
            sorted(expand_ipnetwork_pattern('1.2.3.[4-]/32', 4))

        with self.assertRaises(ValueError):
            sorted(expand_ipnetwork_pattern('1.2.3.[-4]/32', 4))

        with self.assertRaises(ValueError):
            sorted(expand_ipnetwork_pattern('1.2.3.[4--5]/32', 4))

    def test_invalid_range_bounds(self):
        self.assertEqual(sorted(expand_ipnetwork_pattern('1.2.3.[4-3]/32', 6)), [])

    def test_invalid_set(self):
        with self.assertRaises(ValueError):
            sorted(expand_ipnetwork_pattern('1.2.3.[4]/32', 4))

        with self.assertRaises(ValueError):
            sorted(expand_ipnetwork_pattern('1.2.3.[4,]/32', 4))

        with self.assertRaises(ValueError):
            sorted(expand_ipnetwork_pattern('1.2.3.[,4]/32', 4))

        with self.assertRaises(ValueError):
            sorted(expand_ipnetwork_pattern('1.2.3.[4,,5]/32', 4))


class ExpandAlphanumericTestCase(TestCase):
    """
    Validate the operation of expand_alphanumeric_pattern().
    """
    def test_range_numberic(self):
        input = 'r[9-11]a'
        output = sorted([
            'r9a',
            'r10a',
            'r11a',
        ])

        self.assertEqual(sorted(expand_alphanumeric_pattern(input)), output)

    def test_range_alpha(self):
        input = '[r-t]1a'
        output = sorted([
            'r1a',
            's1a',
            't1a',
        ])

        self.assertEqual(sorted(expand_alphanumeric_pattern(input)), output)

    def test_set_numeric(self):
        input = 'r[1,2]a'
        output = sorted([
            'r1a',
            'r2a',
        ])

        self.assertEqual(sorted(expand_alphanumeric_pattern(input)), output)

    def test_set_alpha(self):
        input = '[r,t]1a'
        output = sorted([
            'r1a',
            't1a',
        ])

        self.assertEqual(sorted(expand_alphanumeric_pattern(input)), output)

    def test_set_multichar(self):
        input = '[ra,tb]1a'
        output = sorted([
            'ra1a',
            'tb1a',
        ])

        self.assertEqual(sorted(expand_alphanumeric_pattern(input)), output)

    def test_multiple_ranges(self):
        input = '[r-t]1[a-b]'
        output = sorted([
            'r1a',
            'r1b',
            's1a',
            's1b',
            't1a',
            't1b',
        ])

        self.assertEqual(sorted(expand_alphanumeric_pattern(input)), output)

    def test_multiple_sets(self):
        input = '[ra,tb]1[ax,by]'
        output = sorted([
            'ra1ax',
            'ra1by',
            'tb1ax',
            'tb1by',
        ])

        self.assertEqual(sorted(expand_alphanumeric_pattern(input)), output)

    def test_set_and_range(self):
        input = '[ra,tb]1[a-c]'
        output = sorted([
            'ra1a',
            'ra1b',
            'ra1c',
            'tb1a',
            'tb1b',
            'tb1c',
        ])

        self.assertEqual(sorted(expand_alphanumeric_pattern(input)), output)

    def test_invalid_non_pattern(self):
        with self.assertRaises(ValueError):
            sorted(expand_alphanumeric_pattern('r9a'))

    def test_invalid_range(self):
        with self.assertRaises(ValueError):
            sorted(expand_alphanumeric_pattern('r[8-]a'))

        with self.assertRaises(ValueError):
            sorted(expand_alphanumeric_pattern('r[-8]a'))

        with self.assertRaises(ValueError):
            sorted(expand_alphanumeric_pattern('r[8--9]a'))

    def test_invalid_range_alphanumeric(self):
        self.assertEqual(sorted(expand_alphanumeric_pattern('r[9-a]a')), [])
        self.assertEqual(sorted(expand_alphanumeric_pattern('r[a-9]a')), [])

    def test_invalid_range_bounds(self):
        with self.assertRaises(forms.ValidationError):
            sorted(expand_alphanumeric_pattern('r[9-8]a'))
            sorted(expand_alphanumeric_pattern('r[b-a]a'))

    def test_invalid_range_len(self):
        with self.assertRaises(forms.ValidationError):
            sorted(expand_alphanumeric_pattern('r[a-bb]a'))

    def test_invalid_set(self):
        with self.assertRaises(ValueError):
            sorted(expand_alphanumeric_pattern('r[a]a'))

        with self.assertRaises(ValueError):
            sorted(expand_alphanumeric_pattern('r[a,]a'))

        with self.assertRaises(ValueError):
            sorted(expand_alphanumeric_pattern('r[,a]a'))

        with self.assertRaises(ValueError):
            sorted(expand_alphanumeric_pattern('r[a,,b]a'))


class ParseNumericRangeTestCase(TestCase):
    """
    Validate the operation of parse_numeric_range(), in particular its optional min_value/max_value
    bounds checking.
    """
    def test_unbounded(self):
        self.assertEqual(parse_numeric_range('0-3,5'), [0, 1, 2, 3, 5])
        self.assertEqual(parse_numeric_range('2,8-b,d,f', base=16), [2, 8, 9, 10, 11, 13, 15])

    def test_unbounded_reversed_range_yields_nothing(self):
        # Without bounds a reversed range expands to an empty list, as it always has. Callers which can't
        # tolerate that (e.g. port mappings) pass bounds to get an error instead.
        self.assertEqual(parse_numeric_range('9-5'), [])
        self.assertEqual(parse_numeric_range('1,9-5'), [1])

    def test_bounded_within_range(self):
        self.assertEqual(parse_numeric_range('80,443,8000-8002', min_value=1, max_value=65535),
                         [80, 443, 8000, 8001, 8002])
        # The bounds are inclusive at both ends
        self.assertEqual(parse_numeric_range('1,65535', min_value=1, max_value=65535), [1, 65535])
        self.assertEqual(parse_numeric_range('1-3', min_value=1, max_value=3), [1, 2, 3])

    def test_bounded_below_min(self):
        with self.assertRaises(forms.ValidationError):
            parse_numeric_range('0', min_value=1, max_value=65535)
        with self.assertRaises(forms.ValidationError):
            parse_numeric_range('0-80', min_value=1, max_value=65535)

    def test_bounded_above_max(self):
        with self.assertRaises(forms.ValidationError):
            parse_numeric_range('70000', min_value=1, max_value=65535)
        with self.assertRaises(forms.ValidationError):
            parse_numeric_range('80-70000', min_value=1, max_value=65535)

    def test_bounded_rejects_before_expanding(self):
        # A pathological range must be rejected on its endpoints rather than materialized first
        with self.assertRaises(forms.ValidationError):
            parse_numeric_range('1-9999999999', min_value=1, max_value=65535)

    def test_bounded_reversed_range_raises(self):
        # With bounds, a reversed range is an error rather than a silent empty expansion — otherwise it
        # would be swallowed when combined with a valid range (e.g. '80,9000-53')
        with self.assertRaises(forms.ValidationError):
            parse_numeric_range('9000-53', min_value=1, max_value=65535)
        with self.assertRaises(forms.ValidationError):
            parse_numeric_range('80,9000-53', min_value=1, max_value=65535)

    def test_bounded_invalid_value(self):
        with self.assertRaises(forms.ValidationError):
            parse_numeric_range('80,abc', min_value=1, max_value=65535)

    def test_bounds_are_all_or_nothing(self):
        # Supplying only one bound would opt into a lower bound while leaving the expansion size uncapped
        with self.assertRaises(ValueError):
            parse_numeric_range('80', min_value=1)
        with self.assertRaises(ValueError):
            parse_numeric_range('80', max_value=65535)


class ImportFormTestCase(TestCase):

    def test_format_detection(self):
        form = BulkImportForm()

        data = (
            "a,b,c\n"
            "1,2,3\n"
            "4,5,6\n"
        )
        self.assertEqual(form._detect_format(data), ImportFormatChoices.CSV)

        data = '{"a": 1, "b": 2, "c": 3"}'
        self.assertEqual(form._detect_format(data), ImportFormatChoices.JSON)

        data = '[{"a": 1, "b": 2, "c": 3"}, {"a": 4, "b": 5, "c": 6"}]'
        self.assertEqual(form._detect_format(data), ImportFormatChoices.JSON)

        data = (
            "- a: 1\n"
            "  b: 2\n"
            "  c: 3\n"
            "- a: 4\n"
            "  b: 5\n"
            "  c: 6\n"
        )
        self.assertEqual(form._detect_format(data), ImportFormatChoices.YAML)

        data = (
            "---\n"
            "a: 1\n"
            "b: 2\n"
            "c: 3\n"
            "---\n"
            "a: 4\n"
            "b: 5\n"
            "c: 6\n"
        )
        self.assertEqual(form._detect_format(data), ImportFormatChoices.YAML)

        # Invalid data
        with self.assertRaises(forms.ValidationError):
            form._detect_format('')
        with self.assertRaises(forms.ValidationError):
            form._detect_format('?')

    def test_csv_delimiters(self):
        form = BulkImportForm()

        data = (
            "a,b,c\n"
            "1,2,3\n"
            "4,5,6\n"
        )
        self.assertEqual(form._clean_csv(data, delimiter=','), [
            {'a': '1', 'b': '2', 'c': '3'},
            {'a': '4', 'b': '5', 'c': '6'},
        ])

        data = (
            "a;b;c\n"
            "1;2;3\n"
            "4;5;6\n"
        )
        self.assertEqual(form._clean_csv(data, delimiter=';'), [
            {'a': '1', 'b': '2', 'c': '3'},
            {'a': '4', 'b': '5', 'c': '6'},
        ])

        data = (
            "a\tb\tc\n"
            "1\t2\t3\n"
            "4\t5\t6\n"
        )
        self.assertEqual(form._clean_csv(data, delimiter='\t'), [
            {'a': '1', 'b': '2', 'c': '3'},
            {'a': '4', 'b': '5', 'c': '6'},
        ])


class BulkRenameFormTestCase(TestCase):
    def test_no_strip_whitespace(self):
        # Tests to make sure Bulk Rename Form isn't stripping whitespaces
        # See: https://github.com/netbox-community/netbox/issues/13791
        form = BulkRenameForm(data={
            "find": " hello ",
            "replace": " world "
        })
        self.assertTrue(form.is_valid())
        self.assertEqual(form.cleaned_data["find"], " hello ")
        self.assertEqual(form.cleaned_data["replace"], " world ")


class GetFieldValueTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        class TestForm(forms.Form):
            site = forms.ModelChoiceField(
                queryset=Site.objects.all(),
                required=False
            )
        cls.form_class = TestForm

        cls.sites = (
            Site(name='Test Site 1', slug='test-site-1'),
            Site(name='Test Site 2', slug='test-site-2'),
        )
        Site.objects.bulk_create(cls.sites)

    def test_unbound_without_initial(self):
        form = self.form_class()
        self.assertEqual(
            get_field_value(form, 'site'),
            None
        )

    def test_unbound_with_initial(self):
        form = self.form_class(initial={'site': self.sites[0].pk})
        self.assertEqual(
            get_field_value(form, 'site'),
            self.sites[0].pk
        )

    def test_bound_value_without_initial(self):
        form = self.form_class({'site': self.sites[0].pk})
        self.assertEqual(
            get_field_value(form, 'site'),
            self.sites[0].pk
        )

    def test_bound_value_with_initial(self):
        form = self.form_class({'site': self.sites[0].pk}, initial={'site': self.sites[1].pk})
        self.assertEqual(
            get_field_value(form, 'site'),
            self.sites[0].pk
        )

    def test_bound_null_without_initial(self):
        form = self.form_class({'site': None})
        self.assertEqual(
            get_field_value(form, 'site'),
            None
        )

    def test_bound_null_with_initial(self):
        form = self.form_class({'site': None}, initial={'site': self.sites[1].pk})
        self.assertEqual(
            get_field_value(form, 'site'),
            None
        )


class CSVSelectWidgetTestCase(TestCase):
    """
    Validate that CSVSelectWidget treats blank values as omitted.
    This allows model defaults to be applied when CSV fields are present but empty.
    Related to issue #20645.
    """

    def test_blank_value_treated_as_omitted(self):
        """Test that blank string values are treated as omitted"""
        widget = CSVSelectWidget()
        data = {'test_field': ''}
        self.assertTrue(widget.value_omitted_from_data(data, {}, 'test_field'))

    def test_none_value_treated_as_omitted(self):
        """Test that None values are treated as omitted"""
        widget = CSVSelectWidget()
        data = {'test_field': None}
        self.assertTrue(widget.value_omitted_from_data(data, {}, 'test_field'))

    def test_missing_field_treated_as_omitted(self):
        """Test that missing fields are treated as omitted"""
        widget = CSVSelectWidget()
        data = {}
        self.assertTrue(widget.value_omitted_from_data(data, {}, 'test_field'))

    def test_valid_value_not_omitted(self):
        """Test that valid values are not treated as omitted"""
        widget = CSVSelectWidget()
        data = {'test_field': 'valid_value'}
        self.assertFalse(widget.value_omitted_from_data(data, {}, 'test_field'))


class CSVModelFieldFilterByValueTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        Site.objects.bulk_create((
            Site(name='Site 1', slug='site-1'),
            Site(name='Site 2', slug='site-2'),
        ))

    def test_filter_by_value_with_to_field_name(self):
        site = Site.objects.get(slug='site-1')
        for field_class in (CSVModelChoiceField, CSVModelMultipleChoiceField):
            with self.subTest(field_class=field_class.__name__):
                field = field_class(queryset=Site.objects.all(), to_field_name='slug')
                self.assertQuerySetEqual(field.filter_by_value('site-1'), [site])

    def test_filter_by_value_without_to_field_name(self):
        site = Site.objects.get(slug='site-2')
        for field_class in (CSVModelChoiceField, CSVModelMultipleChoiceField):
            with self.subTest(field_class=field_class.__name__):
                field = field_class(queryset=Site.objects.all())
                self.assertQuerySetEqual(field.filter_by_value(site.pk), [site])

    def test_filter_by_value_no_match(self):
        field = CSVModelChoiceField(queryset=Site.objects.all(), to_field_name='name')
        self.assertFalse(field.filter_by_value('Site 3').exists())


class CSVModelMultipleChoiceFieldAttributeReferenceTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        Site.objects.bulk_create((
            Site(name='Site 1', slug='site-1'),
            Site(name='Site 10', slug='site-10'),
            Site(name='Site 2', slug='site-2'),
        ))
        cls.superuser = User.objects.create_superuser(username='superuser')

    def get_field(self, to_field_name, user=None):
        # Configure the field the way CSVModelForm does for a header such as "sites.slug"
        field = CSVModelMultipleChoiceField(queryset=Site.objects.all(), to_field_name=to_field_name)
        field.attribute_reference = True
        field.user = user or self.superuser
        return field

    def test_query_count_is_constant(self):
        field = self.get_field('slug')
        with self.assertNumQueries(2):
            self.assertEqual(len(field.clean(['site-1'])), 1)
        with self.assertNumQueries(2):
            self.assertEqual(len(field.clean(['site-1', 'site-10', 'site-2'])), 3)

    def test_unmatched_item_is_named(self):
        field = self.get_field('slug')
        with self.assertRaises(forms.ValidationError) as cm:
            field.clean(['site-1', 'site-3', 'site-2'])
        self.assertEqual(cm.exception.messages, ['Object not found: site-3'])

    def test_unviewable_object_is_unmatched(self):
        user = User.objects.create_user(username='constrained')
        obj_perm = ObjectPermission.objects.create(
            name='Constrained view', constraints={'name': 'Site 1'}, actions=['view']
        )
        obj_perm.users.add(user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(Site))

        field = self.get_field('slug', user=user)
        self.assertQuerySetEqual(field.clean(['site-1']), Site.objects.filter(slug='site-1'))
        with self.assertRaises(forms.ValidationError) as cm:
            field.clean(['site-1', 'site-2'])
        self.assertEqual(cm.exception.messages, ['Object not found: site-2'])

    def test_lookup_in_to_field(self):
        # The value equals no attribute of the objects it matches, and one value matches two objects
        field = self.get_field('name__istartswith')
        self.assertQuerySetEqual(field.clean(['site 1', 'site 2']), Site.objects.all(), ordered=False)
        with self.assertRaises(forms.ValidationError) as cm:
            field.clean(['site 1', 'site 3', 'SITE 2'])
        self.assertEqual(cm.exception.messages, ['Object not found: site 3'])

    def test_hops_in_to_field(self):
        regions = (Region(name='Region 1', slug='region-1'), Region(name='Region 2', slug='region-2'))
        for region in regions:
            region.save()
        tag = Tag.objects.create(name='Alpha', slug='alpha')
        site1, site10, site2 = Site.objects.order_by('pk')
        Site.objects.filter(pk__in=[site1.pk, site10.pk]).update(region=regions[0])
        Site.objects.filter(pk=site2.pk).update(region=regions[1])
        site1.tags.add(tag)

        field = self.get_field('region__slug')
        with self.assertNumQueries(2):
            self.assertEqual(len(field.clean(['region-1', 'region-2'])), 3)
        with self.assertRaises(forms.ValidationError) as cm:
            field.clean(['region-1', 'region-3'])
        self.assertEqual(cm.exception.messages, ['Object not found: region-3'])

        # Many-valued relations cannot be traversed, even to viewable objects
        field = self.get_field('tags__name')
        with self.assertRaises(forms.ValidationError) as cm:
            field.clean(['Alpha'])
        self.assertEqual(cm.exception.messages, ['tags cannot be traversed by attribute lookup'])

    def test_invalid_lookup_raises_validation_error(self):
        field = self.get_field('name__bogus')
        with self.assertRaises(forms.ValidationError):
            field.clean(['site-1'])

    def test_more_references_than_one_query_can_select(self):
        # PostgreSQL selects at most 1664 columns, so the references are resolved in batches
        VLAN.objects.bulk_create(VLAN(vid=vid, name=f'VLAN {vid}') for vid in range(1, 1701))
        field = CSVModelMultipleChoiceField(queryset=VLAN.objects.all(), to_field_name='vid')
        field.attribute_reference = True
        field.user = self.superuser
        # Four batches of references, then the matched objects
        with self.assertNumQueries(5):
            self.assertEqual(len(field.clean([str(vid) for vid in range(1, 1701)])), 1700)


class CSVModelFormGetRelatedFilterTestCase(TestCase):

    class RackImportTestForm(CSVModelForm):
        site = CSVModelChoiceField(queryset=Site.objects.all(), to_field_name='name')

        class Meta:
            model = Rack
            fields = ('site',)

    def test_get_related_filter(self):
        form = self.RackImportTestForm()
        self.assertEqual(form.get_related_filter('site', 'site', 'Site 1'), {'site__name': 'Site 1'})

    def test_get_related_filter_nested_path(self):
        form = self.RackImportTestForm()
        self.assertEqual(
            form.get_related_filter('rack__site', 'site', 'Site 1'),
            {'rack__site__name': 'Site 1'}
        )

    def test_get_related_filter_with_csv_header(self):
        # A CSV header such as "site.slug" references the related object by attribute
        site = Site.objects.create(name='Site 1', slug='site-1')
        user = User.objects.create_superuser(username='superuser')
        form = self.RackImportTestForm(headers={'site': 'slug'}, user=user)
        related_filter = form.get_related_filter('site', 'site', 'site-1')
        self.assertEqual(list(related_filter), ['site__in'])
        self.assertQuerySetEqual(related_filter['site__in'], [site])

    def test_csv_header_without_user_matches_nothing(self):
        # Outside a request and without a user, a related object attribute in a CSV header cannot be restricted
        Site.objects.create(name='Site 1', slug='site-1')
        form = self.RackImportTestForm(headers={'site': 'slug'})
        related_filter = form.get_related_filter('site', 'site', 'site-1')
        self.assertEqual(list(related_filter), ['site__in'])
        self.assertFalse(related_filter['site__in'].exists())

    def test_plain_csv_header_without_user(self):
        form = self.RackImportTestForm(headers={'site': None})
        self.assertEqual(form.get_related_filter('site', 'site', 'Site 1'), {'site__name': 'Site 1'})


class SelectMultipleWidgetTestCase(TestCase):
    """
    Validate filtering behavior of AvailableOptions and SelectedOptions widgets.
    """

    def test_available_options_flat_choices(self):
        """AvailableOptions should exclude selected values from flat choices"""
        widget = AvailableOptions(choices=[
            (1, 'Option 1'),
            (2, 'Option 2'),
            (3, 'Option 3'),
        ])
        widget.optgroups('test', ['2'], None)

        self.assertEqual(len(widget.choices), 2)
        self.assertEqual(widget.choices[0], (1, 'Option 1'))
        self.assertEqual(widget.choices[1], (3, 'Option 3'))

    def test_available_options_optgroups(self):
        """AvailableOptions should exclude selected values from optgroups"""
        widget = AvailableOptions(choices=[
            ('Group A', [(1, 'Option 1'), (2, 'Option 2')]),
            ('Group B', [(3, 'Option 3'), (4, 'Option 4')]),
        ])

        # Select options 2 and 3
        widget.optgroups('test', ['2', '3'], None)

        # Should have 2 groups with filtered choices
        self.assertEqual(len(widget.choices), 2)
        self.assertEqual(widget.choices[0][0], 'Group A')
        self.assertEqual(widget.choices[0][1], [(1, 'Option 1')])
        self.assertEqual(widget.choices[1][0], 'Group B')
        self.assertEqual(widget.choices[1][1], [(4, 'Option 4')])

    def test_selected_options_flat_choices(self):
        """SelectedOptions should include only selected values from flat choices"""
        widget = SelectedOptions(choices=[
            (1, 'Option 1'),
            (2, 'Option 2'),
            (3, 'Option 3'),
        ])

        # Select option 2
        widget.optgroups('test', ['2'], None)

        # Should only have option 2
        self.assertEqual(len(widget.choices), 1)
        self.assertEqual(widget.choices[0], (2, 'Option 2'))

    def test_selected_options_optgroups(self):
        """SelectedOptions should include only selected values from optgroups"""
        widget = SelectedOptions(choices=[
            ('Group A', [(1, 'Option 1'), (2, 'Option 2')]),
            ('Group B', [(3, 'Option 3'), (4, 'Option 4')]),
        ])

        # Select options 2 and 3
        widget.optgroups('test', ['2', '3'], None)

        # Should have 2 groups with only selected choices
        self.assertEqual(len(widget.choices), 2)
        self.assertEqual(widget.choices[0][0], 'Group A')
        self.assertEqual(widget.choices[0][1], [(2, 'Option 2')])
        self.assertEqual(widget.choices[1][0], 'Group B')
        self.assertEqual(widget.choices[1][1], [(3, 'Option 3')])


class FormFieldsTestCase(TestCase):
    """
    Tests for shared form field classes.
    """

    @tag('regression')  # Ref: #23751
    def test_comment_field_help_text_translation(self):
        with translation.override('it'):
            field = CommentField()
            self.assertIsInstance(field.help_text, Promise)
            expected = gettext(
                '<i class="mdi mdi-information-outline" aria-hidden="true"></i> '
                '<a href="{url}" target="_blank" tabindex="-1">Markdown</a> syntax is supported'
            ).format(url=static('docs/reference/markdown/'))
            self.assertEqual(str(field.help_text), expected)

    @tag('regression')  # Ref: #23803
    def test_json_field_unsupported_unicode(self):
        class TestForm(forms.Form):
            data = JSONField(required=False)

        for value in (
            r'{"a": "\ud800"}',
            r'{"\udfff": 1}',
            r'{"a": [{"b": "\ud800"}]}',
            r'"\ud800"',
            r'{"a": "\u0000"}',
            r'{"\u0000": 1}',
            r'[["\u0000"]]',
            r'"\u0000"',
        ):
            with self.subTest(value=value):
                form = TestForm(data={'data': value})
                self.assertFalse(form.is_valid())
                self.assertEqual([e.code for e in form.errors.as_data()['data']], ['invalid_unicode'])
                # Re-rendered and prefilled values must encode as UTF-8 and keep the data
                for bound_field in (form['data'], TestForm(initial={'data': value})['data']):
                    self.assertEqual(json.loads(bound_field.value().encode()), json.loads(value))

        with self.assertRaises(forms.ValidationError):
            JSONField().clean({'a': ['\x00']})

    def test_json_field_valid_unicode(self):
        field = JSONField()
        value = {'a': 'Grüße', 'b': chr(0x1F600), 'c': r'\ud800\u0000', 'd': 'line\nbreak'}
        for data in (json.dumps(value), json.dumps(value, ensure_ascii=False)):
            with self.subTest(data=data):
                self.assertEqual(field.clean(data), value)
                self.assertEqual(
                    field.prepare_value(data),
                    json.dumps(value, sort_keys=True, indent=4, ensure_ascii=False)
                )

    def test_json_field_non_json_string(self):
        field = JSONField()
        for value, expected in (
            ('Grüße', '"Grüße"'),
            ('a"b', r'"a\"b"'),
            ('a\\b', r'"a\\b"'),
            ('a\nb', r'"a\nb"'),
        ):
            with self.subTest(value=value):
                self.assertEqual(field.prepare_value(value), expected)


class DynamicChoiceFieldTestCase(TestCase):
    """
    Validate that DynamicChoiceField.get_bound_field() limits choices to the current
    selection and clears them when nothing is selected.
    """
    CHOICES = [('a', 'Option A'), ('b', 'Option B'), ('c', 'Option C')]

    def _make_form(self, data=None):
        class TestForm(forms.Form):
            field = DynamicChoiceField(choices=self.CHOICES, required=False)
        return TestForm(data=data)

    def test_unbound_clears_choices(self):
        form = self._make_form()
        form.fields['field'].get_bound_field(form, 'field')
        self.assertEqual(form.fields['field'].choices, [])

    def test_bound_with_value_filters_to_selection(self):
        form = self._make_form(data={'field': 'b'})
        form.fields['field'].get_bound_field(form, 'field')
        self.assertEqual(form.fields['field'].choices, [('b', 'Option B')])

    def test_bound_with_no_value_clears_choices(self):
        form = self._make_form(data={})
        form.fields['field'].get_bound_field(form, 'field')
        self.assertEqual(form.fields['field'].choices, [])


class DynamicMultipleChoiceFieldTestCase(TestCase):
    """
    Validate that DynamicMultipleChoiceField.get_bound_field() limits choices to
    the current selection and clears them when nothing is selected.
    """
    CHOICES = [('a', 'Option A'), ('b', 'Option B'), ('c', 'Option C')]

    def _make_form(self, data=None):
        class TestForm(forms.Form):
            field = DynamicMultipleChoiceField(choices=self.CHOICES, required=False)
        return TestForm(data=data)

    def test_unbound_clears_choices(self):
        """Regression test for #22328: unbound form must not retain the full choices list."""
        form = self._make_form()
        form.fields['field'].get_bound_field(form, 'field')
        self.assertEqual(form.fields['field'].choices, [])

    def test_bound_with_values_filters_to_selection(self):
        form = self._make_form(data={'field': ['a', 'c']})
        form.fields['field'].get_bound_field(form, 'field')
        self.assertEqual(form.fields['field'].choices, [('a', 'Option A'), ('c', 'Option C')])

    def test_bound_with_no_values_clears_choices(self):
        form = self._make_form(data={})
        form.fields['field'].get_bound_field(form, 'field')
        self.assertEqual(form.fields['field'].choices, [])


class DynamicModelChoiceFieldTestCase(TestCase):
    """Validate how dynamic model choice fields seed their initial value and render their options."""

    @classmethod
    def setUpTestData(cls):
        # The quote in Site 2's name proves that a rendered parent name is escaped
        cls.sites = (
            Site(name='Site 1', slug='site-1'),
            Site(name='Site "2"', slug='site-2'),
        )
        Site.objects.bulk_create(cls.sites)

        # Rack 2 and Rack 3 share Site 2, so the reverse lookup returns it twice
        cls.racks = (
            Rack(name='Rack 1', site=cls.sites[0]),
            Rack(name='Rack 2', site=cls.sites[1]),
            Rack(name='Rack 3', site=cls.sites[1]),
        )
        Rack.objects.bulk_create(cls.racks)

    def _make_form(self, site_field_class, data=None, rack_context=None, rack_initial=None):
        class TestForm(forms.Form):
            rack = DynamicModelMultipleChoiceField(queryset=Rack.objects.all(), required=False, context=rack_context)
            site = site_field_class(
                queryset=Site.objects.all(),
                required=False,
                initial_params={'racks__in': '$rack'},
            )
        if rack_initial is None:
            rack_initial = [rack.pk for rack in self.racks]
        return TestForm(data=data, initial={'rack': rack_initial})

    def test_multiple_choice_field_selects_every_matching_object(self):
        """A multiple-choice parent field selects every distinct object matched by initial_params."""
        field = self._make_form(DynamicModelMultipleChoiceField)['site'].field

        self.assertCountEqual([site.pk for site in field.queryset], [site.pk for site in self.sites])
        # The queryset filter deduplicates, so only initial reveals a repeated parent
        self.assertCountEqual(field.initial, self.sites)

    def test_multiple_choice_field_supports_changed_data(self):
        """An unchanged submission of a multiple-choice parent field is absent from changed_data."""
        data = {
            'rack': [rack.pk for rack in self.racks],
            'site': [site.pk for site in self.sites],
        }
        form = self._make_form(DynamicModelMultipleChoiceField, data=data)

        self.assertEqual(form.changed_data, [])

    def test_single_choice_field_selects_one_matching_object(self):
        """A single-choice parent field still selects one object matched by initial_params."""
        field = self._make_form(DynamicModelChoiceField)['site'].field

        self.assertIn(field.initial, self.sites)
        self.assertEqual(field.queryset.count(), 1)

    def test_invalid_child_value_leaves_initial_unset(self):
        """An invalid child value leaves a parent field without an initial value."""
        field = self._make_form(DynamicModelMultipleChoiceField, rack_initial=[''])['site'].field

        self.assertFalse(field.initial)

    def test_options_name_their_parent(self):
        """Each rendered option names its parent object."""
        html = str(self._make_form(DynamicModelMultipleChoiceField, rack_context={'parent': 'site'})['rack'])

        for rack in self.racks:
            self.assertInHTML(
                f'<option value="{rack.pk}" data-parent="{escape(rack.site)}" selected>{rack}</option>', html
            )

    def test_options_omit_a_missing_parent(self):
        """Options carry no parent when the context names an unset relation or no model attribute."""
        unset_parent = self._make_form(DynamicModelMultipleChoiceField, rack_context={'parent': 'location'})
        unknown_parent = self._make_form(DynamicModelMultipleChoiceField, rack_context={'parent': 'region'})

        self.assertNotIn('data-parent', str(unset_parent['rack']))
        self.assertNotIn('data-parent', str(unknown_parent['rack']))


class OrderedDynamicModelMultipleChoiceFieldTestCase(TestCase):
    """Validate that an ordered dynamic multiple-choice field keeps the order of its selection."""

    @classmethod
    def setUpTestData(cls):
        # Created out of name order, so that the order used below differs from both name and PK order
        Site.objects.bulk_create([
            Site(name=f'Site {letter}', slug=f'site-{letter.lower()}') for letter in ('C', 'A', 'B', 'D')
        ])
        cls.sites = {site.name[-1]: site for site in Site.objects.all()}
        cls.order = [cls.sites[letter] for letter in ('B', 'D', 'C', 'A')]

    def _make_form(self, data=None, initial=None, **field_kwargs):
        field_kwargs.setdefault('required', False)

        class TestForm(forms.Form):
            sites = DynamicModelMultipleChoiceField(queryset=Site.objects.all(), ordered=True, **field_kwargs)
            count = forms.IntegerField(required=False)

        return TestForm(data=data, initial=initial)

    @staticmethod
    def _make_field(**kwargs):
        return DynamicModelMultipleChoiceField(queryset=Site.objects.all(), ordered=True, **kwargs)

    @staticmethod
    def _rendered_values(form):
        return re.findall(r'<option value="([^"]*)"', str(form['sites']))

    def test_clean_returns_submitted_order(self):
        """Cleaning returns a list of the selected objects in the order submitted."""
        form = self._make_form(data={'sites': [site.pk for site in self.order]})

        self.assertTrue(form.is_valid(), form.errors)
        self.assertIsInstance(form.cleaned_data['sites'], list)
        self.assertEqual(form.cleaned_data['sites'], self.order)

    def test_clean_collapses_repeated_values(self):
        """A repeated value is kept at its first position only."""
        site_a, site_b = self.sites['A'], self.sites['B']
        form = self._make_form(data={'sites': [site_b.pk, site_a.pk, site_b.pk]})

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['sites'], [site_b, site_a])

    def test_clean_empty_selection(self):
        """An empty selection cleans to an empty list."""
        self.assertEqual(self._make_field(required=False).clean([]), [])

    def test_clean_respects_to_field_name(self):
        """Values are matched on to_field_name, and the order submitted is kept."""
        field = self._make_field(to_field_name='slug')

        self.assertEqual(field.clean([site.slug for site in self.order]), self.order)

    def test_clean_disabled_field_keeps_initial_order(self):
        """A disabled field cleans to its initial objects in the order given."""
        form = self._make_form(data={}, initial={'sites': self.order}, disabled=True)

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['sites'], self.order)

    def test_clean_with_null_option(self):
        """A null selection is listed first, followed by the selected objects in the order submitted."""
        field = self._make_field(null_option='None')
        value = [self.order[0].pk, settings.FILTERS_NULL_CHOICE_VALUE, *[site.pk for site in self.order[1:]]]

        self.assertEqual(field.clean(value), [None, *self.order])

    def test_render_follows_initial_value(self):
        """An unbound form renders its selected options in the order of its initial value."""
        form = self._make_form(initial={'sites': self.order})

        self.assertEqual(self._rendered_values(form), [str(site.pk) for site in self.order])

    def test_render_follows_bound_data_after_failed_validation(self):
        """A bound form which fails validation re-renders its selected options in the order submitted."""
        form = self._make_form(data={'sites': [site.pk for site in self.order], 'count': 'invalid'})

        self.assertFalse(form.is_valid())
        self.assertIn('count', form.errors)
        self.assertEqual(self._rendered_values(form), [str(site.pk) for site in self.order])

    def test_render_with_null_option(self):
        """The null option is rendered first, followed by the selected options in the order submitted."""
        form = self._make_form(
            data={'sites': [site.pk for site in self.order] + [settings.FILTERS_NULL_CHOICE_VALUE]},
            null_option='None',
        )

        self.assertEqual(
            self._rendered_values(form),
            [settings.FILTERS_NULL_CHOICE_VALUE, *[str(site.pk) for site in self.order]]
        )

    def test_reordering_is_a_change(self):
        """A selection of the same objects in a different order counts as a change."""
        initial = {'sites': self.order}

        unchanged = self._make_form(data={'sites': [site.pk for site in self.order]}, initial=initial)
        reordered = self._make_form(data={'sites': [site.pk for site in reversed(self.order)]}, initial=initial)

        self.assertEqual(unchanged.changed_data, [])
        self.assertEqual(reordered.changed_data, ['sites'])

    def test_unordered_field_is_unchanged(self):
        """Without ordered=True, cleaning returns a QuerySet in default order and a reordering is not a change."""
        field = DynamicModelMultipleChoiceField(queryset=Site.objects.all())
        cleaned = field.clean([site.pk for site in self.order])

        self.assertIsInstance(cleaned, QuerySet)
        self.assertEqual(list(cleaned), sorted(self.order, key=lambda site: site.name))
        self.assertFalse(field.has_changed(self.order, [str(site.pk) for site in reversed(self.order)]))


class GenericObjectChoiceFieldTestCase(TestCase):
    """Validate generic foreign key object selection via a content type plus an API-backed object selector."""

    @classmethod
    def setUpTestData(cls):
        cls.site = Site.objects.create(name='Test Site 1', slug='test-site-1')
        cls.site_type = ContentType.objects.get_for_model(Site)
        cls.invalid_type = ContentType.objects.get_for_model(ContentType)

    def _make_form(self, data=None, initial=None, required=False):
        site_type = self.site_type

        class TestForm(forms.Form):
            obj = GenericObjectChoiceField(
                content_type_queryset=ContentType.objects.filter(pk=site_type.pk),
                required=required,
                selector=True,
            )

        return TestForm(data=data, initial=initial)

    def test_valid_value_returns_selected_object(self):
        form = self._make_form(
            data={'obj_content_type': str(self.site_type.pk), 'obj_object_id': str(self.site.pk)},
            required=True,
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['obj'], self.site)

    def test_optional_empty_value_returns_none(self):
        form = self._make_form(data={'obj_content_type': '', 'obj_object_id': ''})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertIsNone(form.cleaned_data['obj'])

    def test_required_empty_value_is_invalid(self):
        form = self._make_form(data={'obj_content_type': '', 'obj_object_id': ''}, required=True)
        self.assertFalse(form.is_valid())
        self.assertIn('obj', form.errors)

    def test_incomplete_value_is_invalid(self):
        for data in (
            {'obj_content_type': str(self.site_type.pk), 'obj_object_id': ''},
            {'obj_content_type': '', 'obj_object_id': str(self.site.pk)},
        ):
            form = self._make_form(data=data)
            self.assertFalse(form.is_valid())
            self.assertIn('obj', form.errors)

    def test_invalid_content_type_is_rejected(self):
        form = self._make_form(
            data={'obj_content_type': str(self.invalid_type.pk), 'obj_object_id': str(self.site.pk)}
        )
        self.assertFalse(form.is_valid())
        self.assertIn('obj', form.errors)

    def test_invalid_object_id_is_rejected(self):
        form = self._make_form(
            data={'obj_content_type': str(self.site_type.pk), 'obj_object_id': str(self.site.pk + 1000)}
        )
        self.assertFalse(form.is_valid())
        self.assertIn('obj', form.errors)

    def test_initial_object_configures_object_selector(self):
        form = self._make_form(initial={'obj': self.site})
        field = form.fields['obj']
        bound_field = field.get_bound_field(form, 'obj')
        self.assertEqual(field.selected_model, Site)
        self.assertEqual(list(field.object_field.queryset), [self.site])
        self.assertEqual(field.object_field.widget.attrs['selector'], Site._meta.label_lower)
        self.assertIn('data-url', field.object_field.widget.attrs)
        self.assertIn('obj_content_type', str(bound_field))
        self.assertIn('obj_object_id', str(bound_field))

    def test_unbound_htmx_rerender_preserves_selection(self):
        # Simulates an HTMX content-type change: the view passes the submitted subwidget values
        # via `initial` (form is unbound). The object selector must reconfigure for the new type.
        form = self._make_form(initial={
            'obj_content_type': str(self.site_type.pk),
            'obj_object_id': str(self.site.pk),
        })
        field = form.fields['obj']
        field.get_bound_field(form, 'obj')
        self.assertEqual(field.selected_model, Site)
        self.assertIn('data-url', field.object_field.widget.attrs)
        self.assertEqual(field.initial, [str(self.site_type.pk), str(self.site.pk)])

    def test_initial_content_type_is_selected_on_render(self):
        # The content-type subwidget must render its options and mark the current type selected on edit forms.
        form = self._make_form(initial={'obj': self.site})
        content_type_html = str(form['obj']).split('name="obj_object_id"')[0]
        self.assertRegex(content_type_html, rf'value="{self.site_type.pk}"\s+selected')

    def test_queryset_property_proxies_object_field(self):
        """The top-level queryset proxy reads and writes the nested object field's queryset."""
        form = self._make_form()
        field = form.fields['obj']
        self.assertIs(field.queryset, field.object_field.queryset)
        field.queryset = Site.objects.all()
        self.assertIs(field.object_field.queryset, field.queryset)
        self.assertEqual(list(field.queryset), list(Site.objects.all()))

    def test_queryset_setter_syncs_rendered_subwidget(self):
        """Assigning queryset (as restrict_form_fields does, pre-render) populates the rendered subwidget."""
        form = self._make_form()
        field = form.fields['obj']
        field.queryset = Site.objects.all()
        self.assertIs(field.object_field.widget, field.widget.widgets[1])
        rendered_values = [getattr(value, 'value', value) for value, label in field.object_field.widget.choices]
        self.assertIn(self.site.pk, rendered_values)

    def test_restricted_queryset_rejects_unviewable_object(self):
        """An object outside the restricted queryset is rejected, mirroring restrict_form_fields()."""
        form = self._make_form(
            data={'obj_content_type': str(self.site_type.pk), 'obj_object_id': str(self.site.pk)},
            required=True,
        )
        # restrict_form_fields() narrows the nested queryset via the top-level proxy before validation.
        form.fields['obj'].queryset = Site.objects.exclude(pk=self.site.pk)
        self.assertFalse(form.is_valid())
        self.assertIn('obj', form.errors)

    def test_restricted_queryset_allows_viewable_object(self):
        """An object within the restricted queryset still validates."""
        form = self._make_form(
            data={'obj_content_type': str(self.site_type.pk), 'obj_object_id': str(self.site.pk)},
            required=True,
        )
        form.fields['obj'].queryset = Site.objects.all()
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['obj'], self.site)

    def test_incomplete_value_names_selected_type(self):
        """When a type is chosen but no object, the error names the selected type."""
        form = self._make_form(
            data={'obj_content_type': str(self.site_type.pk), 'obj_object_id': ''},
        )
        self.assertFalse(form.is_valid())
        self.assertIn('Please select a site.', form.errors['obj'])

    def test_content_type_change_clears_stale_object_id(self):
        """The content-type selector clears its paired object_id client-side on change (stale-PK guard)."""
        form = self._make_form(initial={'obj': self.site})
        field = form.fields['obj']
        field.get_bound_field(form, 'obj')
        self.assertEqual(
            field.content_type_field.widget.attrs.get('hx-on::config-request'),
            "event.detail.parameters['obj_object_id'] = ''",
        )

    def test_content_type_lookup_is_cached(self):
        """Repeated content-type resolution hits the database only once per field instance."""
        field = self._make_form().fields['obj']
        with self.assertNumQueries(1):
            first = field._get_content_type(str(self.site_type.pk))
            second = field._get_content_type(str(self.site_type.pk))
        self.assertEqual(first, self.site_type)
        self.assertEqual(second, self.site_type)

    def test_content_type_outside_queryset_returns_none(self):
        """A content type outside the allowed queryset still resolves to None (constraint preserved)."""
        field = self._make_form().fields['obj']
        self.assertIsNone(field._get_content_type(str(self.invalid_type.pk)))

    def test_compress_is_not_implemented(self):
        """compress() is intentionally unreachable and raises to signal clean() owns the conversion."""
        field = self._make_form().fields['obj']
        with self.assertRaises(NotImplementedError):
            field.compress([self.site_type, self.site])


class GenericObjectFormMixinTestCase(TestCase):
    """Validate the DEBUG warning emitted when an HTMX target has no matching FieldSet."""

    @classmethod
    def setUpTestData(cls):
        cls.site = Site.objects.create(name='Mixin Test Site', slug='mixin-test-site')
        cls.site_type = ContentType.objects.get_for_model(Site)

    def _field(self):
        return GenericObjectChoiceField(
            content_type_queryset=ContentType.objects.filter(pk=self.site_type.pk),
            required=False,
            hx_target_id='scope',
        )

    @override_settings(DEBUG=True)
    def test_missing_htmx_fieldset_warns(self):
        field = self._field()

        class MissingFieldsetForm(GenericObjectFormMixin, forms.Form):
            obj = field

        with self.assertWarns(UserWarning):
            MissingFieldsetForm()

    @override_settings(DEBUG=True)
    def test_present_htmx_fieldset_does_not_warn(self):
        field = self._field()

        class PresentFieldsetForm(GenericObjectFormMixin, forms.Form):
            obj = field
            fieldsets = (FieldSet('obj', name='Scope', html_id='scope'),)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter('always')
            PresentFieldsetForm()
        self.assertEqual([w for w in caught if 'html_id' in str(w.message)], [])

    def test_gfk_name_routes_assignment(self):
        """When gfk_name differs from the field name, the cleaned object is assigned to that attribute."""
        site_type = self.site_type

        class TargetForm(GenericObjectFormMixin, forms.Form):
            target = GenericObjectChoiceField(
                content_type_queryset=ContentType.objects.filter(pk=site_type.pk),
                required=False,
                gfk_name='assigned_object',
            )

        form = TargetForm(data={'target_content_type': str(site_type.pk), 'target_object_id': str(self.site.pk)})
        form.instance = SimpleNamespace()
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.instance.assigned_object, self.site)


class GetCapacityUnitLabelTestCase(TestCase):
    """
    Test the get_capacity_unit_label function for correct base unit label.
    """

    def test_si_label(self):
        self.assertEqual(get_capacity_unit_label(1000), 'MB')

    def test_iec_label(self):
        self.assertEqual(get_capacity_unit_label(1024), 'MiB')


class FieldSetTestCase(TestCase):

    def test_html_id_defaults_to_none(self):
        fs = FieldSet('field1', 'field2', name='Test')
        self.assertIsNone(fs.html_id)

    def test_html_id_stored(self):
        fs = FieldSet('field1', 'field2', name='Test', html_id='my-fieldset')
        self.assertEqual(fs.html_id, 'my-fieldset')

    @override_settings(DEBUG=True)
    def test_html_id_invalid_css_identifier_raises(self):
        with self.assertRaises(ValueError):
            FieldSet('field1', html_id='123-bad')

    @override_settings(DEBUG=False)
    def test_html_id_invalid_css_identifier_ignored_outside_debug(self):
        fs = FieldSet('field1', html_id='123-bad')
        self.assertEqual(fs.html_id, '123-bad')


class HTMXSelectTestCase(TestCase):

    def test_default_targets_form_fields(self):
        widget = HTMXSelect()
        self.assertEqual(widget.attrs['hx-target'], '#form_fields')
        self.assertEqual(widget.attrs['hx-include'], '#form_fields')
        self.assertNotIn('hx-select', widget.attrs)
        self.assertNotIn('hx-swap', widget.attrs)

    def test_hx_target_id_sets_target_select_and_swap(self):
        widget = HTMXSelect(hx_target_id='my-fieldset')
        self.assertEqual(widget.attrs['hx-target'], '#my-fieldset')
        self.assertEqual(widget.attrs['hx-select'], '#my-fieldset')
        self.assertEqual(widget.attrs['hx-swap'], 'outerHTML')

    def test_hx_target_id_include_stays_on_form_fields(self):
        widget = HTMXSelect(hx_target_id='my-fieldset')
        self.assertEqual(widget.attrs['hx-include'], '#form_fields')


class DescriptionSelectTestCase(TestCase):
    """
    Validate the rendering of option descriptions in static select fields.
    """
    class ExampleChoices(ChoiceSet):
        FOO = 'foo'
        BAR = 'bar'
        CHOICES = (
            Choice(FOO, 'Foo', description='Description of foo'),
            Choice(BAR, 'Bar'),
        )

    def test_choiceset_descriptions_populate_widget(self):
        field = ChoiceField(choices=self.ExampleChoices)
        self.assertEqual(field.widget.descriptions, {self.ExampleChoices.FOO: 'Description of foo'})

    def test_multiplechoicefield_descriptions_populate_widget(self):
        field = MultipleChoiceField(choices=self.ExampleChoices)
        self.assertEqual(field.widget.descriptions, {self.ExampleChoices.FOO: 'Description of foo'})

    def test_show_descriptions_false_suppresses_descriptions(self):
        field = ChoiceField(choices=self.ExampleChoices, show_descriptions=False)
        self.assertEqual(field.widget.descriptions, {})

    def test_add_blank_choice_preserves_descriptions(self):
        field = ChoiceField(choices=add_blank_choice(self.ExampleChoices))
        self.assertEqual(field.widget.descriptions, {self.ExampleChoices.FOO: 'Description of foo'})

    def test_data_description_rendered_on_option(self):
        field = ChoiceField(choices=self.ExampleChoices)
        html = field.widget.render('test', None)
        self.assertInHTML(
            '<option value="foo" data-description="Description of foo">Foo</option>',
            html
        )
        # Options without a description should not receive the attribute
        self.assertInHTML('<option value="bar">Bar</option>', html)

    def test_choiceset_without_descriptions(self):
        class NoDescriptions(ChoiceSet):
            CHOICES = (('a', 'A'),)

        field = ChoiceField(choices=NoDescriptions)
        self.assertEqual(field.widget.descriptions, {})

    def test_descriptions_refresh_when_choices_reassigned(self):
        """Reassigning a field's choices after construction should refresh the widget's description map."""
        class OtherChoices(ChoiceSet):
            CHOICES = (
                Choice('baz', 'Baz', description='Description of baz'),
            )

        field = ChoiceField(choices=self.ExampleChoices)
        self.assertEqual(field.widget.descriptions, {self.ExampleChoices.FOO: 'Description of foo'})

        field.choices = OtherChoices
        self.assertEqual(field.widget.descriptions, {'baz': 'Description of baz'})

    def test_show_descriptions_false_suppresses_on_reassignment(self):
        field = ChoiceField(choices=self.ExampleChoices, show_descriptions=False)
        field.choices = self.ExampleChoices
        self.assertEqual(field.widget.descriptions, {})

    def test_typedchoicefield_populates_descriptions(self):
        field = TypedChoiceField(choices=self.ExampleChoices)
        self.assertEqual(field.widget.descriptions, {self.ExampleChoices.FOO: 'Description of foo'})

    def test_typedchoicefield_empty_value_defaults_to_none(self):
        """A blank selection on a TypedChoiceField resolves to None (for storage as NULL) rather than ''."""
        field = TypedChoiceField(choices=add_blank_choice(self.ExampleChoices), required=False)
        self.assertIsNone(field.empty_value)
        self.assertIsNone(field.clean(''))

    def test_explicit_descriptions_mapping(self):
        widget = Select(choices=[('x', 'X'), ('y', 'Y')], descriptions={'x': 'Description X'})
        html = widget.render('test', None)
        self.assertInHTML('<option value="x" data-description="Description X">X</option>', html)
        self.assertInHTML('<option value="y">Y</option>', html)

    def test_deepcopy_does_not_share_descriptions(self):
        widget = Select(choices=[('x', 'X')], descriptions={'x': 'Description X'})
        clone = copy.deepcopy(widget)
        self.assertIsNot(widget.descriptions, clone.descriptions)
        widget.descriptions['y'] = 'leaked'
        self.assertNotIn('y', clone.descriptions)

    def test_choices_setter_delegates_through_mro(self):
        """
        AttrChoiceMixin must delegate to the parent field's choices setter via the MRO, not a hardcoded base,
        so a setter override on an intermediate class is not bypassed.
        """
        from django import forms

        from utilities.forms.fields.choices import AttrChoiceMixin
        from utilities.forms.widgets import Select as DescriptionSelect

        calls = []

        class OverridingChoiceField(forms.ChoiceField):
            def _set_choices(self, value):
                calls.append(value)
                forms.ChoiceField.choices.fset(self, value)
            choices = property(forms.ChoiceField.choices.fget, _set_choices)

        class CustomField(AttrChoiceMixin, OverridingChoiceField):
            widget = DescriptionSelect

        field = CustomField(choices=self.ExampleChoices)
        # The intermediate class's setter must have been invoked (delegation not bypassed)
        self.assertTrue(calls)
        # And descriptions are still collected as normal
        self.assertEqual(field.widget.descriptions, {self.ExampleChoices.FOO: 'Description of foo'})


class ColorSelectTestCase(TestCase):

    def test_predefined_color_selected(self):
        html = ColorSelect().render('color', ColorChoices.COLOR_RED)
        self.assertInHTML(f'<option value="{ColorChoices.COLOR_RED}" selected>Red</option>', html)
        self.assertEqual(html.count(f'value="{ColorChoices.COLOR_RED}"'), 1)

    def test_custom_color_rendered_as_selected_option(self):
        html = ColorSelect().render('color', 'e20074')
        self.assertInHTML('<option value="e20074" selected>e20074</option>', html)

    def test_empty_value_adds_no_option(self):
        widget = ColorSelect()
        html = widget.render('color', None)
        self.assertEqual(html.count('<option'), len(widget.choices))

    def test_invalid_color_adds_no_option(self):
        widget = ColorSelect()
        html = widget.render('color', 'ff0000;background:url(x)')
        self.assertNotIn('background:url', html)
        self.assertEqual(html.count('<option'), len(widget.choices))
