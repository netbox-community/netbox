from decimal import Decimal

from django.test import SimpleTestCase, TestCase, override_settings
from jinja2 import ChainableUndefined, StrictUndefined, Undefined, UndefinedError
from jinja2.sandbox import SecurityError
from rest_framework.utils.serializer_helpers import ReturnDict

from netbox.constants import TEMPLATE_RENDERING_LEGACY, TEMPLATE_RENDERING_RESTRICTED
from utilities.jinja2 import RestrictedRenderState, get_template_rendering_mode, render_jinja2


class Thing:
    name = 'thing'

    def __str__(self):
        return 'Thing'

    def __getitem__(self, key):
        return key

    def method(self):
        return 'called'


class ThingDict(dict):

    def method(self):
        return 'called'


def thing_filter(value):
    return Thing()


def render(template_code, **context):
    return render_jinja2(template_code, context, restricted=RestrictedRenderState())


class RestrictedSandboxedEnvironmentTest(TestCase):

    def test_data_types(self):
        context = {
            'd': {'a': 1, 'b': [1, 2]},
            't': (1, 2),
            'dec': Decimal('1.50'),
            'n': None,
        }
        cases = (
            ('{{ d.a }}', '1'),
            ('{{ d["b"][1] }}', '2'),
            ('{{ d.get("c", 3) }}', '3'),
            ('{% for k, v in d.items() %}{{ k }}{% endfor %}', 'ab'),
            ('{{ t[0] }}', '1'),
            ('{{ "a,b".split(",") | join("-") }}', 'a-b'),
            ('{{ "x".upper() }}', 'X'),
            ('{{ "{}-{}".format(1, 2) }}', '1-2'),
            ('{{ (7).bit_length() }}', '3'),
            ('{{ dec.quantize(dec) }}', '1.50'),
            ('{{ n is none }}', 'True'),
            ('{{ range(3)[1] }}', '1'),
            ('{{ ("a" | e).upper() }}', 'A'),
        )
        for template_code, expected in cases:
            with self.subTest(template_code=template_code):
                self.assertEqual(render(template_code, **context), expected)

    def test_jinja_template_objects(self):
        cases = (
            ('{% for i in range(3) %}{{ loop.index }}{{ loop.cycle("a", "b") }}{% endfor %}', '1a2b3a'),
            ('{% set ns = namespace(x=1) %}{% set ns.x = 2 %}{{ ns.x }}', '2'),
            ('{% set c = cycler("a", "b") %}{{ c.next() }}{{ c.next() }}', 'ab'),
            ('{% set j = joiner(",") %}{{ j() }}a{{ j() }}b', 'a,b'),
            ('{{ dict(a=1).a }}', '1'),
            ('{% macro m(x) %}{{ x }}{{ caller() }}{% endmacro %}{% call m(1) %}2{% endcall %}', '12'),
            (
                '{% for i in [[1, [2]]] recursive %}{% if i is iterable %}{{ loop(i) }}{% else %}{{ i }}{% endif %}'
                '{% endfor %}',
                '12'
            ),
        )
        for template_code, expected in cases:
            with self.subTest(template_code=template_code):
                self.assertEqual(render(template_code), expected)

    def test_filters(self):
        context = {'items': [{'name': 'a'}, {'name': 'b'}]}
        self.assertEqual(render('{{ items | map(attribute="name") | join }}', **context), 'ab')
        self.assertEqual(
            render('{% for g in items | groupby("name") %}{{ g.grouper }}{{ g.list | length }}{% endfor %}', **context),
            'a1b1'
        )
        self.assertEqual(
            render_jinja2(
                '{{ "x" | custom }}', {}, filters={'custom': str.upper}, restricted=RestrictedRenderState()
            ),
            'X'
        )

    def test_other_objects_render_as_strings(self):
        self.assertEqual(render('{{ obj }}', obj=Thing()), 'Thing')

    def test_other_objects_are_inaccessible(self):
        context = {
            'obj': Thing(),
            'objs': [Thing()],
            'thing_dict': ThingDict(a=1),
            'rd': ReturnDict({'a': 1}, serializer=Thing()),
        }
        for template_code in (
            '{{ thing_dict.a }}',
            '{{ thing_dict.method() }}',
            '{{ rd.a }}',
            '{{ rd.serializer }}',
            '{{ obj.name }}',
            '{{ obj["name"] }}',
            '{{ obj.method() }}',
            '{{ obj | attr("name") }}',
            '{{ objs | map(attribute="name") | join }}',
            '{{ "{0.name}".format(obj) }}',
        ):
            with self.subTest(template_code=template_code):
                with self.assertRaises(SecurityError):
                    render(template_code, **context)

    def test_private_attributes_are_inaccessible(self):
        for template_code in ('{{ d.__class__ }}', '{{ "x".__class__ }}', '{{ d | attr("__class__") }}'):
            with self.subTest(template_code=template_code):
                with self.assertRaises(SecurityError):
                    render(template_code, d={})

    def test_filter_results_are_inaccessible(self):
        with self.assertRaises(SecurityError):
            render_jinja2(
                '{{ ("x" | thing).name }}', {}, filters={'thing': thing_filter}, restricted=RestrictedRenderState()
            )

    def test_calls(self):
        thing = Thing()
        context = {
            'cls': Thing,
            'func': thing_filter,
            'methods': {'method': thing.method},
        }
        for template_code in ('{{ cls() }}', '{{ func("x") }}', '{{ methods.method() }}'):
            with self.subTest(template_code=template_code):
                with self.assertRaises(SecurityError):
                    render(template_code, **context)

    def test_undefined(self):
        with self.assertRaises(UndefinedError):
            render('{{ missing.attr }}')
        # Undefined names and attributes fail by default
        for template_code, context in (
            ('{{ missing }}', {}),
            ('{{ data.missing }}', {'data': {'name': 'x'}}),
            ('{% if data.missing %}x{% endif %}', {'data': {'name': 'x'}}),
        ):
            with self.subTest(template_code=template_code):
                with self.assertRaises(UndefinedError):
                    render(template_code, **context)
        # Except where tested for, for attributes of None, and for Jinja's placeholders for missing results (as in
        # legacy mode)
        for template_code, expected in (
            ('{{ data.missing is defined }}', 'False'),
            ('{{ data.missing | default("x") }}', 'x'),
            ('{{ data.tenant.name }}', ''),
            ('{{ data.tenant["name"] }}', ''),
            ('{% if data.tenant.name %}x{% endif %}', ''),
            ('{% for i in [1, 2] %}{{ loop.previtem }}{% if loop.nextitem %}-{% endif %}{% endfor %}', '-1'),
            ('{{ [] | first }}{% if [] | last %}x{% endif %}', ''),
        ):
            with self.subTest(template_code=template_code):
                self.assertEqual(render(template_code, data={'name': 'x', 'tenant': None}), expected)
        # Unless the environment parameters set the undefined type, which may be strict throughout
        with self.assertRaises(UndefinedError):
            render_jinja2(
                '{{ data.tenant.name }}',
                {'data': {'tenant': None}},
                environment_params={'undefined': StrictUndefined},
                restricted=RestrictedRenderState(),
            )
        self.assertEqual(
            render_jinja2(
                '{{ missing }}', {}, environment_params={'undefined': Undefined}, restricted=RestrictedRenderState()
            ),
            ''
        )
        self.assertEqual(render_jinja2('{{ missing }}', {}), '')
        with self.assertRaises(UndefinedError):
            render_jinja2(
                '{{ missing }}',
                {},
                environment_params={'undefined': StrictUndefined},
                restricted=RestrictedRenderState(),
            )
        self.assertEqual(
            render_jinja2(
                '{{ missing.attr.other }}',
                {},
                environment_params={'undefined': ChainableUndefined},
                restricted=RestrictedRenderState(),
            ),
            ''
        )

    def test_finalize_is_ignored(self):
        environment_params = {'finalize': lambda value: 'finalized'}
        self.assertEqual(render_jinja2('{{ 1 }}', {}, environment_params=environment_params), 'finalized')
        self.assertEqual(
            render_jinja2('{{ 1 }}', {}, environment_params=environment_params, restricted=RestrictedRenderState()),
            '1'
        )

    def test_restricted_requires_render_state(self):
        with self.assertRaises(TypeError):
            render_jinja2('{{ 1 }}', {}, restricted=False)

    def test_legacy_rendering_is_unchanged(self):
        self.assertEqual(render_jinja2('{{ obj.name }} {{ obj.method() }}', {'obj': Thing()}), 'thing called')


class GetTemplateRenderingModeTest(SimpleTestCase):

    @override_settings(TEMPLATE_RENDERING=TEMPLATE_RENDERING_RESTRICTED)
    def test_single_mode(self):
        self.assertEqual(get_template_rendering_mode('webhooks'), TEMPLATE_RENDERING_RESTRICTED)

    @override_settings(TEMPLATE_RENDERING={'webhooks': TEMPLATE_RENDERING_RESTRICTED})
    def test_mode_per_feature(self):
        self.assertEqual(get_template_rendering_mode('webhooks'), TEMPLATE_RENDERING_RESTRICTED)
        self.assertEqual(get_template_rendering_mode('custom_links'), TEMPLATE_RENDERING_LEGACY)

    def test_default(self):
        self.assertEqual(get_template_rendering_mode('export_templates'), TEMPLATE_RENDERING_LEGACY)

    def test_unknown_feature(self):
        with self.assertRaises(ValueError):
            get_template_rendering_mode('reports')
