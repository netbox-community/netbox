import os
import sys
import tempfile
import warnings
from pathlib import Path
from types import MappingProxyType, ModuleType, SimpleNamespace
from unittest.mock import patch

from django.conf import settings as django_settings
from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, override_settings, tag
from rq.queue import Queue
from social_core.backends.bitbucket import BitbucketOAuth2
from social_core.backends.google import GoogleOAuth2
from social_core.backends.keycloak import KeycloakOAuth2
from social_core.backends.qiita import QiitaOAuth2
from social_django.utils import load_strategy

from netbox import settings_utils


class LoadConfigurationTest(SimpleTestCase):
    def test_explicit_module_wins(self):
        with patch('netbox.settings_utils.importlib.import_module') as import_module:
            settings_utils.load_configuration(
                install_mode='wheel', install_root='/opt/netbox',
                environ={'NETBOX_CONFIGURATION': 'my.config'},
            )
        import_module.assert_called_once_with('my.config')

    def test_checkout_uses_default_module(self):
        with patch('netbox.settings_utils.importlib.import_module') as import_module:
            settings_utils.load_configuration(
                install_mode='checkout', install_root='/repo', environ={},
            )
        import_module.assert_called_once_with('netbox.configuration')

    def test_checkout_missing_module_raises_improperly_configured(self):
        with patch(
            'netbox.settings_utils.importlib.import_module',
            side_effect=ModuleNotFoundError("No module named 'netbox.configuration'", name='netbox.configuration'),
        ):
            with self.assertRaises(ImproperlyConfigured):
                settings_utils.load_configuration(
                    install_mode='checkout', install_root='/repo', environ={},
                )

    def test_wheel_prefers_conf_dir(self):
        with tempfile.TemporaryDirectory() as root:
            conf = os.path.join(root, 'conf')
            os.mkdir(conf)
            preferred = os.path.join(conf, 'configuration.py')
            open(preferred, 'w').close()
            saved = list(sys.path)
            try:
                with patch('netbox.settings_utils._import_from_path') as import_from_path:
                    settings_utils.load_configuration(
                        install_mode='wheel', install_root=root, environ={},
                    )
                import_from_path.assert_called_once_with('netbox_local_configuration', preferred)
                self.assertEqual(sys.path, saved)
            finally:
                sys.path[:] = saved

    def test_wheel_falls_back_to_legacy_with_warning(self):
        with tempfile.TemporaryDirectory() as root:
            legacy_dir = os.path.join(root, 'netbox', 'netbox')
            os.makedirs(legacy_dir)
            legacy = os.path.join(legacy_dir, 'configuration.py')
            open(legacy, 'w').close()
            with (
                patch('netbox.settings_utils._import_from_path') as importer,
                self.assertWarns(RuntimeWarning),
            ):
                settings_utils.load_configuration(
                    install_mode='wheel', install_root=root, environ={},
                )
            self.assertEqual(importer.call_args.args[1], legacy)

    def test_wheel_missing_configuration_raises(self):
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaisesMessage(ImproperlyConfigured, 'conf/configuration.py'):
                settings_utils.load_configuration(
                    install_mode='wheel', install_root=root, environ={},
                )

    def test_explicit_module_reraises_other_import_error(self):
        # A missing dependency of the config module must propagate, not become a friendly error.
        with patch(
            'netbox.settings_utils.importlib.import_module',
            side_effect=ModuleNotFoundError("No module named 'missing_dep'", name='missing_dep'),
        ):
            with self.assertRaises(ModuleNotFoundError):
                settings_utils.load_configuration(
                    install_mode='checkout', install_root='/repo',
                    environ={'NETBOX_CONFIGURATION': 'my.config'},
                )

    def test_import_from_path_loads_module_and_restores_sys_path(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, 'legacy_cfg.py')
            with open(path, 'w') as handle:
                handle.write('ALLOWED_HOSTS = ["example"]\n')
            self.addCleanup(sys.modules.pop, 'netbox_test_legacy_cfg', None)
            saved = list(sys.path)
            module = settings_utils._import_from_path('netbox_test_legacy_cfg', path)
            self.assertEqual(module.ALLOWED_HOSTS, ['example'])
            self.assertEqual(sys.path, saved)
            self.assertIs(sys.modules['netbox_test_legacy_cfg'], module)

    def test_import_from_path_removes_module_on_failure(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, 'broken_cfg.py')
            with open(path, 'w') as handle:
                handle.write('raise RuntimeError("Simulated configuration error")\n')
            with self.assertRaisesMessage(RuntimeError, 'Simulated configuration error'):
                settings_utils._import_from_path('netbox_test_broken_cfg', path)
            self.assertNotIn('netbox_test_broken_cfg', sys.modules)

    def test_import_from_path_rejects_unloadable_path(self):
        # A suffix-less file yields no loader; the helper must fail cleanly.
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, 'noext')
            open(path, 'w').close()
            with self.assertRaisesMessage(ImproperlyConfigured, 'Unable to load'):
                settings_utils._import_from_path('netbox_test_noext_cfg', path)

    def test_import_from_path_preserves_preexisting_sys_path_entry(self):
        # Only the index-0 entry this helper inserted is popped; a pre-existing entry survives.
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, 'preexisting_cfg.py')
            with open(path, 'w') as handle:
                handle.write('ALLOWED_HOSTS = ["example"]\n')
            self.addCleanup(sys.modules.pop, 'netbox_test_preexisting_cfg', None)
            saved = list(sys.path)
            sys.path.append(root)
            try:
                settings_utils._import_from_path('netbox_test_preexisting_cfg', path)
                self.assertEqual(sys.path, saved + [root])
            finally:
                sys.path[:] = saved

    def test_import_from_path_reuses_module_loaded_from_same_path(self):
        """A repeated load of the same path returns the first module and runs the file only once."""
        with tempfile.TemporaryDirectory() as root:
            marker = os.path.join(root, 'executions')
            path = os.path.join(root, 'cached_cfg.py')
            with open(path, 'w') as handle:
                handle.write(f'with open({marker!r}, "a") as handle:\n    handle.write("x")\n')
            self.addCleanup(sys.modules.pop, 'netbox_test_cached_cfg', None)
            first = settings_utils._import_from_path('netbox_test_cached_cfg', path)
            second = settings_utils._import_from_path('netbox_test_cached_cfg', path)
            self.assertIs(second, first)
            with open(marker) as handle:
                self.assertEqual(handle.read(), 'x')

    def test_import_from_path_replaces_module_loaded_from_another_path(self):
        """The same module name at a different path is loaded fresh, not served from the cache."""
        with tempfile.TemporaryDirectory() as root:
            first_path = os.path.join(root, 'first_cfg.py')
            second_path = os.path.join(root, 'second_cfg.py')
            with open(first_path, 'w') as handle:
                handle.write('ALLOWED_HOSTS = ["first"]\n')
            with open(second_path, 'w') as handle:
                handle.write('ALLOWED_HOSTS = ["second"]\n')
            self.addCleanup(sys.modules.pop, 'netbox_test_switched_cfg', None)
            settings_utils._import_from_path('netbox_test_switched_cfg', first_path)
            module = settings_utils._import_from_path('netbox_test_switched_cfg', second_path)
            self.assertEqual(module.ALLOWED_HOSTS, ['second'])
            self.assertIs(sys.modules['netbox_test_switched_cfg'], module)

    def test_import_from_path_restores_previous_module_on_failure(self):
        """A failed replacement does not evict the previously loaded module."""
        with tempfile.TemporaryDirectory() as root:
            module_name = 'netbox_test_restore_cfg'
            first_path = os.path.join(root, 'first_cfg.py')
            broken_path = os.path.join(root, 'broken_cfg.py')
            with open(first_path, 'w') as handle:
                handle.write('ALLOWED_HOSTS = ["first"]\n')
            with open(broken_path, 'w') as handle:
                handle.write('raise RuntimeError("Simulated configuration error")\n')
            self.addCleanup(sys.modules.pop, module_name, None)
            first = settings_utils._import_from_path(module_name, first_path)
            with self.assertRaisesMessage(RuntimeError, 'Simulated configuration error'):
                settings_utils._import_from_path(module_name, broken_path)
            self.assertIs(sys.modules[module_name], first)
            self.assertIs(settings_utils._import_from_path(module_name, first_path), first)

    def test_wheel_both_configs_present_warns_and_prefers_conf(self):
        with tempfile.TemporaryDirectory() as root:
            conf = os.path.join(root, 'conf')
            os.mkdir(conf)
            preferred = os.path.join(conf, 'configuration.py')
            open(preferred, 'w').close()
            legacy_dir = os.path.join(root, 'netbox', 'netbox')
            os.makedirs(legacy_dir)
            open(os.path.join(legacy_dir, 'configuration.py'), 'w').close()
            saved = list(sys.path)
            try:
                with (
                    patch('netbox.settings_utils._import_from_path') as import_from_path,
                    self.assertWarns(RuntimeWarning),
                ):
                    settings_utils.load_configuration(install_mode='wheel', install_root=root, environ={})
                import_from_path.assert_called_once_with('netbox_local_configuration', preferred)
            finally:
                sys.path[:] = saved


class ConfigurationDirTest(SimpleTestCase):
    def test_returns_directory_of_module_file(self):
        module = ModuleType('cfg')
        module.__file__ = '/srv/netbox/conf/configuration.py'
        self.assertEqual(settings_utils.get_configuration_dir(module), '/srv/netbox/conf')

    def test_returns_none_without_file(self):
        self.assertIsNone(settings_utils.get_configuration_dir(ModuleType('cfg')))


class GetParamTest(SimpleTestCase):
    """get_param() retrieves and validates a parameter from the configuration module."""

    @staticmethod
    def get_param(name, *args, **kwargs):
        configuration = ModuleType('cfg')
        configuration.FOO = 5
        configuration.EMPTY = None
        return settings_utils.get_param(configuration, name, *args, **kwargs)

    def test_returns_configured_value(self):
        self.assertEqual(self.get_param('FOO', 10), 5)

    def test_missing_parameter_returns_default_without_validation(self):
        self.assertEqual(self.get_param('BAR', 10), 10)
        self.assertEqual(self.get_param('BAR', 'abc', types=int, min_value=1), 'abc')

    def test_missing_required_parameter_raises(self):
        with self.assertRaisesMessage(ImproperlyConfigured, 'Required parameter BAR is missing from configuration.'):
            self.get_param('BAR')

    def test_none(self):
        with self.assertRaisesMessage(ImproperlyConfigured, 'EMPTY must not be None.'):
            self.get_param('EMPTY', types=int)
        self.assertIsNone(self.get_param('EMPTY', 10, types=int, min_value=1, allow_none=True))

    def test_none_uses_default_with_warning(self):
        # TODO: Remove in v5.0
        with self.assertWarnsMessage(FutureWarning, 'EMPTY must not be None; using the default value'):
            self.assertEqual(self.get_param('EMPTY', 10, types=int), 10)

    def test_int_converted_to_bool_with_warning(self):
        # TODO: Remove in v5.0
        configuration = ModuleType('cfg')
        for value, expected in ((0, False), (1, True)):
            configuration.FOO = value
            with self.subTest(value=value):
                with self.assertWarnsMessage(FutureWarning, f'FOO must be True or False (found {value})'):
                    self.assertIs(settings_utils.get_param(configuration, 'FOO', False, types=bool), expected)
        # An int is still rejected where neither bool nor int is accepted
        with self.assertRaisesMessage(ImproperlyConfigured, 'FOO must be of type str (found int)'):
            settings_utils.get_param(configuration, 'FOO', types=str)

    def test_set_converted_to_list_with_warning(self):
        # TODO: Remove in v5.0
        configuration = ModuleType('cfg')
        configuration.FOO = {'a'}
        with self.assertWarnsMessage(FutureWarning, 'FOO must be a list or tuple (found set)'):
            self.assertEqual(settings_utils.get_param(configuration, 'FOO', [], types=(list, tuple)), ['a'])
        # A set is kept where it's accepted
        with warnings.catch_warnings():
            warnings.simplefilter('error')
            self.assertEqual(settings_utils.get_param(configuration, 'FOO', [], types=(list, tuple, set)), {'a'})

    def test_types(self):
        self.assertEqual(self.get_param('FOO', types=int), 5)
        self.assertEqual(self.get_param('FOO', types=(str, int)), 5)
        with self.assertRaisesMessage(ImproperlyConfigured, 'FOO must be of type list or tuple (found int)'):
            self.get_param('FOO', types=(list, tuple))

    def test_bool_is_not_accepted_as_int(self):
        configuration = ModuleType('cfg')
        configuration.FOO = True
        with self.assertRaisesMessage(ImproperlyConfigured, 'FOO must be of type int (found bool)'):
            settings_utils.get_param(configuration, 'FOO', types=int)
        self.assertIs(settings_utils.get_param(configuration, 'FOO', types=(int, bool)), True)

    def test_choices(self):
        self.assertEqual(self.get_param('FOO', choices=(5, 10)), 5)
        with self.assertRaisesMessage(ImproperlyConfigured, "FOO must be one of 1, 'a' (found 5)"):
            self.get_param('FOO', choices=(1, 'a'))

    def test_min_and_max_value(self):
        self.assertEqual(self.get_param('FOO', min_value=5, max_value=5), 5)
        with self.assertRaisesMessage(ImproperlyConfigured, 'FOO must be at least 6 (found 5)'):
            self.get_param('FOO', min_value=6)
        with self.assertRaisesMessage(ImproperlyConfigured, 'FOO must not exceed 4 (found 5)'):
            self.get_param('FOO', max_value=4)

    def test_min_length(self):
        configuration = ModuleType('cfg')
        configuration.FOO = 'abc'
        self.assertEqual(settings_utils.get_param(configuration, 'FOO', min_length=3), 'abc')
        with self.assertRaisesMessage(ImproperlyConfigured, 'FOO must be at least 4 characters in length'):
            settings_utils.get_param(configuration, 'FOO', min_length=4)

    def test_validators(self):
        def validate_even(name, value):
            if value % 2:
                raise ImproperlyConfigured(f"{name} must be even")

        calls = []
        self.assertEqual(self.get_param('FOO', validators=(lambda *args: calls.append(args),)), 5)
        self.assertEqual(calls, [('FOO', 5)])
        with self.assertRaisesMessage(ImproperlyConfigured, 'FOO must be even'):
            self.get_param('FOO', validators=(validate_even,))


class ResolveInstallPathsTest(SimpleTestCase):
    """resolve_install_paths() centralizes wheel-vs-checkout filesystem layout decisions."""

    def test_checkout_roots(self):
        with tempfile.TemporaryDirectory() as root:
            settings_dir = os.path.join(root, 'netbox', 'netbox')
            os.makedirs(settings_dir)
            base_dir = os.path.join(root, 'netbox')
            paths = settings_utils.resolve_install_paths(settings_dir, {})
            self.assertEqual(paths.install_mode, 'checkout')
            self.assertEqual(paths.base_dir, base_dir)
            self.assertEqual(paths.netbox_root, base_dir)
            self.assertEqual(paths.docs_root, os.path.join(root, 'docs'))
            self.assertEqual(paths.static_docs_root, os.path.join(base_dir, 'project-static', 'docs'))

    def test_wheel_roots_default_netbox_root(self):
        with tempfile.TemporaryDirectory() as root:
            settings_dir = os.path.join(root, 'site-packages', 'netbox')
            base_dir = os.path.join(settings_dir, '_data')
            os.makedirs(base_dir)
            paths = settings_utils.resolve_install_paths(settings_dir, {})
            self.assertEqual(paths.install_mode, 'wheel')
            self.assertEqual(paths.base_dir, base_dir)
            self.assertEqual(paths.netbox_root, '/opt/netbox')
            self.assertEqual(paths.docs_root, os.path.join(base_dir, 'docs'))
            self.assertEqual(paths.static_docs_root, os.path.join(base_dir, 'docs'))

    def test_netbox_root_env_override_is_abspathed(self):
        with tempfile.TemporaryDirectory() as root:
            settings_dir = os.path.join(root, 'site-packages', 'netbox')
            os.makedirs(os.path.join(settings_dir, '_data'))
            paths = settings_utils.resolve_install_paths(settings_dir, {'NETBOX_ROOT': 'relative/root'})
            self.assertEqual(paths.netbox_root, os.path.abspath('relative/root'))


class SecretKeyHintTest(SimpleTestCase):
    """secret_key_hint() picks the SECRET_KEY-too-short hint by install mode."""

    def test_wheel_mode_suggests_console_command(self):
        self.assertEqual(settings_utils.secret_key_hint('wheel', '/opt/netbox/lib/netbox'), 'netbox secret-key')

    def test_checkout_mode_suggests_generate_secret_key_script(self):
        self.assertEqual(
            settings_utils.secret_key_hint('checkout', '/repo/netbox'),
            'python /repo/netbox/generate_secret_key.py',
        )


class ParseJobTimeoutTest(SimpleTestCase):
    """parse_job_timeout() normalizes RQ_DEFAULT_TIMEOUT to a comparable number of seconds."""

    def test_integer_is_returned_unchanged(self):
        self.assertEqual(settings_utils.parse_job_timeout(300), 300)

    def test_numeric_string_is_coerced(self):
        self.assertEqual(settings_utils.parse_job_timeout('300'), 300)

    def test_duration_string_is_normalized(self):
        self.assertEqual(settings_utils.parse_job_timeout('1h'), 3600)
        self.assertEqual(settings_utils.parse_job_timeout('30m'), 1800)
        self.assertEqual(settings_utils.parse_job_timeout('45s'), 45)

    def test_absent_or_zero_timeout_falls_back_to_queue_default(self):
        # RQ does not treat a null or zero default timeout as unlimited: Queue substitutes its own
        # default, which remains a real ceiling on job execution.
        for value in (None, 0, '0'):
            with self.subTest(value=value):
                self.assertEqual(settings_utils.parse_job_timeout(value), Queue.DEFAULT_TIMEOUT)

    def test_negative_timeout_is_unbounded(self):
        # -1 is RQ's documented infinite timeout; it disables the death penalty, so there is no
        # ceiling to compare against.
        self.assertIsNone(settings_utils.parse_job_timeout(-1))
        self.assertIsNone(settings_utils.parse_job_timeout('-1'))

    def test_invalid_value_raises(self):
        for value in ('1x', 'abc', [300]):
            with self.subTest(value=value):
                with self.assertRaisesMessage(ImproperlyConfigured, 'RQ_DEFAULT_TIMEOUT'):
                    settings_utils.parse_job_timeout(value)


class ValidateWebhookDefaultTimeoutTest(SimpleTestCase):
    """validate_webhook_default_timeout() is the startup check applied to WEBHOOK_DEFAULT_TIMEOUT."""

    def test_valid_timeout_below_job_timeout(self):
        settings_utils.validate_webhook_default_timeout(60, 300)

    def test_timeout_at_or_above_job_timeout_raises(self):
        for timeout in (300, 301):
            with self.subTest(timeout=timeout):
                with self.assertRaisesMessage(ImproperlyConfigured, 'must be less than RQ_DEFAULT_TIMEOUT'):
                    settings_utils.validate_webhook_default_timeout(timeout, 300)

    def test_normalized_job_timeout_is_enforced(self):
        # A duration string such as "1h" must be normalized by the caller and enforced like any other value.
        job_timeout = settings_utils.parse_job_timeout('1h')
        with self.assertRaises(ImproperlyConfigured):
            settings_utils.validate_webhook_default_timeout(3600, job_timeout)
        settings_utils.validate_webhook_default_timeout(3599, job_timeout)

    def test_unbounded_job_timeout_skips_comparison(self):
        settings_utils.validate_webhook_default_timeout(3600, None)

    def test_out_of_range_timeout_raises(self):
        for timeout in (0, 3601):
            with self.subTest(timeout=timeout):
                with self.assertRaisesMessage(ImproperlyConfigured, 'between 1 and 3600'):
                    settings_utils.validate_webhook_default_timeout(timeout, None)

    def test_non_integer_timeout_raises(self):
        for timeout in ('60', 60.5, None):
            with self.subTest(timeout=timeout):
                with self.assertRaisesMessage(ImproperlyConfigured, 'must be an integer'):
                    settings_utils.validate_webhook_default_timeout(timeout, 300)


class ValidateAbsolutePathsTest(SimpleTestCase):

    def test_absolute_paths(self):
        settings_utils.validate_absolute_paths('DATA_SOURCE_LOCAL_PATHS', [])
        settings_utils.validate_absolute_paths('DATA_SOURCE_LOCAL_PATHS', ['/opt/data', '/srv', Path('/opt/other')])

    def test_invalid_paths(self):
        class BytesPath:
            def __fspath__(self):
                return b'/opt/data'

        for path in ('relative/path', '', Path('relative')):
            with self.subTest(path=path):
                with self.assertRaisesMessage(ImproperlyConfigured, 'must contain only absolute paths'):
                    settings_utils.validate_absolute_paths('DATA_SOURCE_LOCAL_PATHS', ['/opt/data', path])
        for path in (None, 1, b'/opt/data', BytesPath()):
            with self.subTest(path=path):
                with self.assertRaisesMessage(ImproperlyConfigured, 'must contain only strings or path-like objects'):
                    settings_utils.validate_absolute_paths('DATA_SOURCE_LOCAL_PATHS', ['/opt/data', path])


class ValidatePermissionsPolicyTest(SimpleTestCase):
    """validate_permissions_policy() is the startup check applied to PERMISSIONS_POLICY."""

    def test_valid_policies(self):
        valid = (
            {},
            {'camera': []},
            {'camera': ['self']},
            {'camera': ['*']},
            {'camera': ('self',)},
            {'camera': ['self', 'https://scan.example.com'], 'usb': []},
            {'camera': ['http://localhost:8000']},
            {'camera': ['https://[::1]:8443']},
            {'camera': ['https://*.example.com']},
            {'camera': ['https://*.example.com:8443']},
            {'camera': ['https://localhost']},
            {'camera': ['https://xn--bcher-kva.example']},
            {'camera': ['https://scan_1.example.com']},
            {'camera': ['https://_service.example.com']},
        )
        for value in valid:
            with self.subTest(value=value):
                settings_utils.validate_permissions_policy('PERMISSIONS_POLICY', value)

    def test_csp_quoted_keywords_raise(self):
        for entry in ("'self'", "'none'"):
            with self.subTest(entry=entry):
                with self.assertRaisesMessage(ImproperlyConfigured, 'without the CSP quotes'):
                    settings_utils.validate_permissions_policy('PERMISSIONS_POLICY', {'camera': [entry]})

    def test_error_names_feature_and_entry(self):
        with self.assertRaisesMessage(ImproperlyConfigured, "camera"):
            settings_utils.validate_permissions_policy('PERMISSIONS_POLICY', {'camera': ['scan.example.com']})
        with self.assertRaisesMessage(ImproperlyConfigured, "'scan.example.com'"):
            settings_utils.validate_permissions_policy('PERMISSIONS_POLICY', {'camera': ['scan.example.com']})

    def test_malformed_feature_names_raise(self):
        for feature in ('camera ()', 'cam=era', 'Camera', '', 5, '1camera', '-camera'):
            with self.subTest(feature=feature):
                with self.assertRaisesMessage(ImproperlyConfigured, repr(feature)):
                    settings_utils.validate_permissions_policy('PERMISSIONS_POLICY', {feature: []})

    def test_well_formed_feature_names_are_not_checked_against_a_list(self):
        for feature in ('camera', 'publickey-credentials-get', 'future-feature'):
            with self.subTest(feature=feature):
                settings_utils.validate_permissions_policy('PERMISSIONS_POLICY', {feature: []})

    def test_bare_string_value_raises(self):
        with self.assertRaisesMessage(ImproperlyConfigured, 'must be a list or tuple'):
            settings_utils.validate_permissions_policy('PERMISSIONS_POLICY', {'camera': 'self'})

    def test_invalid_origins_raise(self):
        invalid = (
            'scan.example.com', 'ftp://scan.example.com', 'https://', 'https://example.com/path', '', 5,
            'https://u@x', 'https://x:abc', 'https://x:99999', 'https://x:', 'https://x?', 'https://x#',
            'https://x y', 'https:// x', 'HTTPS://x',
            'https://x"y', 'https://x,y', 'https://x;y', 'https://x%20y', 'https://x\x00', 'https://x\x7f',
            'https://bücher.example',
            'https://*', 'https://ex*ample.com', 'https://a*b.example.com', 'https://*.*.example.com',
            'https://-', 'https://..', 'https://.example.com', 'https://example.com.', 'https://*.example.com:',
        )
        for entry in invalid:
            with self.subTest(entry=entry):
                with self.assertRaises(ImproperlyConfigured):
                    settings_utils.validate_permissions_policy('PERMISSIONS_POLICY', {'camera': [entry]})


@patch.dict('netbox.constants.TEMPLATE_RENDERING_FEATURES', {
    'custom_links': ('legacy',),
    'webhooks': ('legacy', 'restricted'),
}, clear=True)
class ValidateTemplateRenderingTest(SimpleTestCase):
    """validate_template_rendering() is the startup check applied to TEMPLATE_RENDERING."""

    def test_valid_values(self):
        for value in (
            'legacy',
            {},
            {'webhooks': 'restricted'},
            {'custom_links': 'legacy', 'webhooks': 'restricted'},
        ):
            with self.subTest(value=value):
                settings_utils.validate_template_rendering('TEMPLATE_RENDERING', value)

    def test_unknown_feature_raises(self):
        with self.assertRaisesMessage(ImproperlyConfigured, "unknown feature 'reports'"):
            settings_utils.validate_template_rendering('TEMPLATE_RENDERING', {'reports': 'legacy'})

    def test_unknown_mode_raises(self):
        for value in ('disabled', {'webhooks': 'disabled'}, {'webhooks': None}):
            with self.subTest(value=value):
                with self.assertRaisesMessage(ImproperlyConfigured, 'unknown mode'):
                    settings_utils.validate_template_rendering('TEMPLATE_RENDERING', value)

    def test_unsupported_mode_raises(self):
        with self.assertRaisesMessage(ImproperlyConfigured, "custom_links does not support the 'restricted'"):
            settings_utils.validate_template_rendering('TEMPLATE_RENDERING', {'custom_links': 'restricted'})

    def test_unsupported_single_mode_names_features(self):
        with self.assertRaisesMessage(ImproperlyConfigured, "'restricted' mode is not supported by custom_links."):
            settings_utils.validate_template_rendering('TEMPLATE_RENDERING', 'restricted')


class LoadLdapConfigTest(SimpleTestCase):
    def test_loads_sibling_ldap_config(self):
        with tempfile.TemporaryDirectory() as conf_dir:
            with open(os.path.join(conf_dir, 'ldap_config.py'), 'w') as handle:
                handle.write('AUTH_LDAP_SERVER_URI = "ldaps://example"\n')
            self.addCleanup(sys.modules.pop, 'netbox.ldap_config', None)
            module = settings_utils.load_ldap_config(conf_dir)
            self.assertEqual(module.AUTH_LDAP_SERVER_URI, 'ldaps://example')
            self.assertIs(sys.modules['netbox.ldap_config'], module)

    def test_repeated_calls_reuse_the_sibling_module(self):
        """Two calls with an unchanged sibling ldap_config.py return the same module object."""
        with tempfile.TemporaryDirectory() as conf_dir:
            with open(os.path.join(conf_dir, 'ldap_config.py'), 'w') as handle:
                handle.write('AUTH_LDAP_SERVER_URI = "ldaps://example"\n')
            self.addCleanup(sys.modules.pop, 'netbox.ldap_config', None)
            first = settings_utils.load_ldap_config(conf_dir)
            second = settings_utils.load_ldap_config(conf_dir)
            self.assertIs(second, first)

    def test_legacy_fallback_loads_historical_module_with_warning(self):
        legacy = ModuleType('netbox.ldap_config')
        legacy.AUTH_LDAP_SERVER_URI = 'ldaps://legacy'
        with tempfile.TemporaryDirectory() as conf_dir:
            with patch.dict(sys.modules, {'netbox.ldap_config': legacy}), self.assertWarns(RuntimeWarning):
                module = settings_utils.load_ldap_config(conf_dir, allow_legacy_fallback=True)
        self.assertIs(module, legacy)

    def test_legacy_fallback_prefers_sibling_file(self):
        legacy = ModuleType('netbox.ldap_config')
        legacy.AUTH_LDAP_SERVER_URI = 'ldaps://legacy'
        with tempfile.TemporaryDirectory() as conf_dir:
            with open(os.path.join(conf_dir, 'ldap_config.py'), 'w') as handle:
                handle.write('AUTH_LDAP_SERVER_URI = "ldaps://sibling"\n')
            with patch.dict(sys.modules, {'netbox.ldap_config': legacy}):
                module = settings_utils.load_ldap_config(conf_dir, allow_legacy_fallback=True)
            self.assertEqual(module.AUTH_LDAP_SERVER_URI, 'ldaps://sibling')

    def test_legacy_fallback_disabled_raises(self):
        legacy = ModuleType('netbox.ldap_config')
        with tempfile.TemporaryDirectory() as conf_dir:
            with patch.dict(sys.modules, {'netbox.ldap_config': legacy}):
                with self.assertRaisesMessage(ImproperlyConfigured, 'alongside configuration.py'):
                    settings_utils.load_ldap_config(conf_dir)

    def test_legacy_fallback_missing_module_raises(self):
        with tempfile.TemporaryDirectory() as conf_dir:
            with patch(
                'netbox.settings_utils.importlib.import_module',
                side_effect=ModuleNotFoundError("No module named 'netbox.ldap_config'", name='netbox.ldap_config'),
            ):
                with self.assertRaisesMessage(ImproperlyConfigured, 'alongside configuration.py'):
                    settings_utils.load_ldap_config(conf_dir, allow_legacy_fallback=True)

    def test_legacy_fallback_reraises_broken_dependency(self):
        with tempfile.TemporaryDirectory() as conf_dir:
            with patch(
                'netbox.settings_utils.importlib.import_module',
                side_effect=ModuleNotFoundError("No module named 'missing_dep'", name='missing_dep'),
            ):
                with self.assertRaises(ModuleNotFoundError):
                    settings_utils.load_ldap_config(conf_dir, allow_legacy_fallback=True)

    def test_none_config_dir_raises(self):
        with self.assertRaisesMessage(ImproperlyConfigured, 'unable to determine'):
            settings_utils.load_ldap_config(None)

    def test_missing_file_raises(self):
        with tempfile.TemporaryDirectory() as conf_dir:
            with self.assertRaisesMessage(ImproperlyConfigured, 'ldap_config.py'):
                settings_utils.load_ldap_config(conf_dir)

    def test_configuration_dir_setting_matches_active_configuration(self):
        from netbox import configuration_testing
        self.assertEqual(
            django_settings.CONFIGURATION_DIR,
            os.path.dirname(os.path.abspath(configuration_testing.__file__)),
        )


class SocialAuthOldIdKeysTest(SimpleTestCase):
    """
    social-auth-core 5.2.0 stored Google's `sub` as the uid when USE_UNIQUE_USER_ID was set, which
    social-auth-app-django's id_key backfill migration cannot detect (#23661).
    """
    @staticmethod
    def old_id_keys(**params):
        return settings_utils.social_auth_old_id_keys(SimpleNamespace(**params))

    def test_nothing_configured(self):
        self.assertEqual(self.old_id_keys(), {})

    def test_google_oauth2_flag(self):
        self.assertEqual(
            self.old_id_keys(SOCIAL_AUTH_GOOGLE_OAUTH2_USE_UNIQUE_USER_ID=True),
            {'google-oauth2': 'sub'},
        )

    def test_google_openidconnect_flag(self):
        self.assertEqual(
            self.old_id_keys(SOCIAL_AUTH_GOOGLE_OPENIDCONNECT_USE_UNIQUE_USER_ID=True),
            {'google-openidconnect': 'sub'},
        )

    def test_global_flag_covers_google_sub_backends(self):
        # google-oauth (OAuth1) is left out: its current ID_KEY is `id`, not `sub`.
        self.assertEqual(
            self.old_id_keys(SOCIAL_AUTH_USE_UNIQUE_USER_ID=True),
            {'google-oauth2': 'sub', 'google-onetap': 'sub', 'google-openidconnect': 'sub'},
        )

    def test_backend_flag_overrides_global_flag(self):
        self.assertEqual(
            self.old_id_keys(
                SOCIAL_AUTH_USE_UNIQUE_USER_ID=True,
                SOCIAL_AUTH_GOOGLE_OAUTH2_USE_UNIQUE_USER_ID=False,
            ),
            {'google-onetap': 'sub', 'google-openidconnect': 'sub'},
        )

    def test_id_key_overrides_flag(self):
        # 5.2.0 used a configured ID_KEY ahead of USE_UNIQUE_USER_ID.
        self.assertEqual(
            self.old_id_keys(
                SOCIAL_AUTH_GOOGLE_OAUTH2_USE_UNIQUE_USER_ID=True,
                SOCIAL_AUTH_GOOGLE_OAUTH2_ID_KEY='email',
            ),
            {'google-oauth2': 'email'},
        )

    def test_backend_id_key(self):
        self.assertEqual(
            self.old_id_keys(SOCIAL_AUTH_KEYCLOAK_ID_KEY='sub'),
            {'keycloak': 'sub'},
        )

    def test_global_id_key_covers_every_provider(self):
        result = self.old_id_keys(SOCIAL_AUTH_ID_KEY='sub', SOCIAL_AUTH_GITHUB_ID_KEY='login')
        self.assertEqual(result['keycloak'], 'sub')
        self.assertEqual(result['google-oauth2'], 'sub')
        self.assertEqual(result['github'], 'login')

    def test_bitbucket_username_flag_keeps_default(self):
        # 7.x keys the username uid under `uuid`, the migration's own default, so tagging `username` would orphan it.
        self.assertEqual(self.old_id_keys(SOCIAL_AUTH_BITBUCKET_OAUTH2_USERNAME_AS_ID=True), {})

    def test_qiita_permanent_id_flag(self):
        self.assertEqual(
            self.old_id_keys(SOCIAL_AUTH_QIITA_IDENTIFIED_BY_PERMANENT_ID=True),
            {'qiita': 'permanent_id'},
        )

    def test_missing_backfill_migration(self):
        # An older social-auth-app-django (e.g. a downstream pin) has no 0020 migration, so settings must still load.
        with patch.object(settings_utils, 'SOCIAL_AUTH_BACKFILL_MIGRATION', None):
            self.assertEqual(
                self.old_id_keys(SOCIAL_AUTH_KEYCLOAK_ID_KEY='sub', SOCIAL_AUTH_GOOGLE_OAUTH2_USE_UNIQUE_USER_ID=True),
                {'google-oauth2': 'sub'},
            )

    @tag('regression')
    def test_tag_matches_lookup_key(self):
        # A backfilled tag must be the key social-auth-core 7.x looks the association up with, or the row is orphaned.
        cases = (
            (GoogleOAuth2, {'SOCIAL_AUTH_GOOGLE_OAUTH2_USE_UNIQUE_USER_ID': True}),
            (QiitaOAuth2, {'SOCIAL_AUTH_QIITA_IDENTIFIED_BY_PERMANENT_ID': True}),
            (BitbucketOAuth2, {'SOCIAL_AUTH_BITBUCKET_OAUTH2_USERNAME_AS_ID': True}),
            (KeycloakOAuth2, {'SOCIAL_AUTH_KEYCLOAK_ID_KEY': 'sub'}),
            (KeycloakOAuth2, {'SOCIAL_AUTH_ID_KEY': 'sub'}),
        )
        default_tags = settings_utils.SOCIAL_AUTH_BACKFILL_MIGRATION.OLD_ID_KEYS
        for backend_class, params in cases:
            with self.subTest(backend=backend_class.name, settings=params):
                derived = self.old_id_keys(**params)
                backfilled = derived.get(backend_class.name, default_tags[backend_class.name])
                with override_settings(**params):
                    backend = backend_class(load_strategy())
                    self.assertEqual(backfilled, backend.id_key())

    def test_configured_google_entry_wins(self):
        self.assertEqual(
            self.old_id_keys(
                SOCIAL_AUTH_GOOGLE_OAUTH2_USE_UNIQUE_USER_ID=True,
                SOCIAL_AUTH_OLD_ID_KEYS={'google-oauth2': 'email'},
            ),
            {'google-oauth2': 'email'},
        )

    def test_configured_entries_are_kept(self):
        self.assertEqual(
            self.old_id_keys(
                SOCIAL_AUTH_GOOGLE_OAUTH2_USE_UNIQUE_USER_ID=True,
                SOCIAL_AUTH_OLD_ID_KEYS={'okta-oauth2': 'email'},
            ),
            {'google-oauth2': 'sub', 'okta-oauth2': 'email'},
        )
        self.assertEqual(
            self.old_id_keys(SOCIAL_AUTH_OLD_ID_KEYS={'okta-oauth2': 'email'}),
            {'okta-oauth2': 'email'},
        )

    def test_invalid_configured_value_passed_through(self):
        # The migration rejects anything but a dict with its own error. Settings must still load.
        for value in (None, [('google-oauth2', 'sub')], 'google-oauth2', 1, MappingProxyType({'a': 'b'})):
            with self.subTest(value=value):
                result = self.old_id_keys(
                    SOCIAL_AUTH_GOOGLE_OAUTH2_USE_UNIQUE_USER_ID=True,
                    SOCIAL_AUTH_OLD_ID_KEYS=value,
                )
                self.assertIs(result, value)


class NDXConfigurationTest(SimpleTestCase):
    PLUGIN_CONFIG = {
        'api_token': 'plugin-token',
        'api_url': 'https://gateway.example.com/ndx/api/v1',
        'import_images': False,
        'sync_interval_minutes': 60,
    }

    @staticmethod
    def get_params(**kwargs):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter('always')
            params = vars(settings_utils.get_ndx_configuration(SimpleNamespace(**kwargs)))
        return params, [str(warning.message) for warning in caught]

    def test_defined_parameters(self):
        params, caught = self.get_params(NDX_API_TOKEN='token', PLUGINS=[], PLUGINS_CONFIG={})
        self.assertEqual(params, {'NDX_API_TOKEN': 'token'})
        self.assertEqual(caught, [])

    def test_plugin_settings_inherited(self):
        params, caught = self.get_params(PLUGINS=['netbox_ndx'], PLUGINS_CONFIG={'netbox_ndx': self.PLUGIN_CONFIG})
        self.assertEqual(params, {
            'NDX_API_TOKEN': 'plugin-token',
            'NDX_API_URL': 'https://gateway.example.com/ndx/api/v1',
            'NDX_IMPORT_IMAGES': False,
            'NDX_SYNC_INTERVAL': 60,
        })
        self.assertEqual(len(caught), 1)
        self.assertIn('NDX_API_TOKEN, NDX_API_URL, NDX_IMPORT_IMAGES, NDX_SYNC_INTERVAL', caught[0])
        self.assertNotIn('plugin-token', caught[0])

    def test_defined_parameters_take_precedence(self):
        params, _ = self.get_params(
            NDX_API_TOKEN=None, NDX_SYNC_INTERVAL=30, PLUGINS=['netbox_ndx'],
            PLUGINS_CONFIG={'netbox_ndx': {**self.PLUGIN_CONFIG, 'auto_sync_enabled': False}},
        )
        self.assertIsNone(params['NDX_API_TOKEN'])
        self.assertEqual(params['NDX_SYNC_INTERVAL'], 30)
        self.assertEqual(params['NDX_API_URL'], 'https://gateway.example.com/ndx/api/v1')

    def test_plugin_sync_disabled(self):
        params, _ = self.get_params(
            PLUGINS=['netbox_ndx'],
            PLUGINS_CONFIG={'netbox_ndx': {**self.PLUGIN_CONFIG, 'auto_sync_enabled': False}},
        )
        self.assertEqual(params['NDX_SYNC_INTERVAL'], 0)

    def test_plugin_not_enabled(self):
        # The settings of a plugin which is not listed in PLUGINS are ignored
        params, caught = self.get_params(PLUGINS=[], PLUGINS_CONFIG={'netbox_ndx': self.PLUGIN_CONFIG})
        self.assertEqual(params, {})
        self.assertEqual(caught, [])

    def test_empty_plugin_settings_ignored(self):
        for plugins_config in ({}, {'netbox_ndx': None}, {'netbox_ndx': {'api_token': '', 'api_url': None}}):
            with self.subTest(plugins_config=plugins_config):
                params, caught = self.get_params(PLUGINS=['netbox_ndx'], PLUGINS_CONFIG=plugins_config)
                self.assertEqual(params, {})
                self.assertEqual(caught, [])
