import json
import logging
import sys
import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from extras.jobs import ScriptJob
from extras.scripts import EXEC_PARAM_FIELDS, get_module_and_script
from users.models import User
from utilities.request import NetBoxFakeRequest


class Command(BaseCommand):
    help = "Run a script in NetBox"

    def add_arguments(self, parser):
        parser.add_argument(
            '--loglevel',
            help="Logging Level (default: info)",
            dest='loglevel',
            default='info',
            choices=['debug', 'info', 'warning', 'error', 'critical'])
        parser.add_argument('--commit', help="Commit this script to database", action='store_true')
        parser.add_argument('--user', help="User script is running as")
        parser.add_argument('--data', help="Data as a string encapsulated JSON blob")
        parser.add_argument('script', help="Script to run")

    def handle(self, *args, **options):
        if not settings.SCRIPTS_ENABLED:
            raise CommandError("Custom scripts are disabled. Set SCRIPTS_ENABLED to True to enable them.")

        # Params
        script = options['script']
        loglevel = options['loglevel']
        commit = options['commit']

        try:
            data = json.loads(options['data'])
        except TypeError:
            data = {}

        module_name, script_name = script.split('.', 1)
        script_obj = get_module_and_script(module_name, script_name)[1]
        script = script_obj.python_class

        # Take user from command line if provided and exists, other
        if options['user']:
            try:
                user = User.objects.get(username=options['user'])
            except User.DoesNotExist:
                user = User.objects.filter(is_superuser=True).order_by('pk')[0]
        else:
            user = User.objects.filter(is_superuser=True).order_by('pk')[0]

        # Setup logging to Stdout
        formatter = logging.Formatter('[%(asctime)s][%(levelname)s] - %(message)s')
        stdouthandler = logging.StreamHandler(sys.stdout)
        stdouthandler.setLevel(logging.DEBUG)
        stdouthandler.setFormatter(formatter)

        logger = logging.getLogger(f"netbox.scripts.{script.full_name}")
        logger.addHandler(stdouthandler)

        try:
            logger.setLevel({
                'critical': logging.CRITICAL,
                'debug': logging.DEBUG,
                'error': logging.ERROR,
                'fatal': logging.FATAL,
                'info': logging.INFO,
                'warning': logging.WARNING,
            }[loglevel])
        except KeyError:  # pragma: no cover
            raise CommandError(f"Invalid log level: {loglevel}")

        # Initialize the script form
        script = script()
        form = script.as_form(data, None)
        if not form.is_valid():
            logger.error('Data is not valid:')
            for field, errors in form.errors.get_json_data().items():
                for error in errors:
                    logger.error(f'\t{field}: {error.get("message")}')
            raise CommandError()

        # Remove exec-parameter fields from ScriptForm before passing data to the script
        cleaned_data = form.cleaned_data.copy()
        notifications = cleaned_data.pop('_notifications')
        for key in EXEC_PARAM_FIELDS:
            cleaned_data.pop(key, None)

        # Execute the script.
        try:
            job = ScriptJob.enqueue(
                instance=script_obj,
                user=user,
                immediate=True,
                data=cleaned_data,
                notifications=notifications,
                request=NetBoxFakeRequest({
                    'META': {},
                    'COOKIES': {},
                    'POST': data,
                    'GET': {},
                    'FILES': {},
                    'user': user,
                    'method': 'POST',
                    'path': '',
                    'id': uuid.uuid4()
                }),
                commit=commit,
            )
        except ValidationError as e:
            # The script's Meta configuration is invalid (see #22872). Report it as a clean command error rather than
            # an unhandled traceback.
            raise CommandError('; '.join(e.messages))

        logger.info(f"Script completed in {job.duration}")
