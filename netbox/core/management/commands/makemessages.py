import ast
from functools import cached_property
from importlib import import_module
from inspect import getsourcefile
from pathlib import Path

from django.apps import apps
from django.core.management.commands.makemessages import BuildFile
from django.core.management.commands.makemessages import Command as _Command
from django.utils.translation import override

from netbox.ui.panels import ObjectAttributesPanel


class PanelBuildFile(BuildFile):
    """Expose derived panel labels to gettext without changing the source files."""

    @cached_property
    def panel_labels(self):
        if self.domain != 'django':
            return {}
        module_name = self.command.panel_modules.get(Path(self.path).resolve())
        if module_name is None:
            return {}

        labels = {}
        # The msgid must not depend on the active language
        with override(None):
            module = import_module(module_name)
            for node in ast.parse(self.source, filename=self.path).body:
                if not isinstance(node, ast.ClassDef):
                    continue
                panel = getattr(module, node.name, None)
                if not isinstance(panel, type) or not issubclass(panel, ObjectAttributesPanel):
                    continue

                for statement in node.body:
                    if isinstance(statement, ast.Assign):
                        targets = statement.targets
                    elif isinstance(statement, ast.AnnAssign):
                        targets = [statement.target]
                    else:
                        continue
                    for target in targets:
                        if not isinstance(target, ast.Name):
                            continue
                        attr = panel._attrs.get(target.id)
                        if attr is not None and not attr.label:
                            label = str(panel._name_to_label(target.id))
                            labels.setdefault(statement.lineno, []).append(label)
        return labels

    @cached_property
    def source(self):
        return Path(self.path).read_text(encoding='utf-8')

    @cached_property
    def is_templatized(self):
        # Routes extraction through a work copy, never the source file
        return super().is_templatized or bool(self.panel_labels)

    def preprocess(self):
        if not self.panel_labels:
            super().preprocess()
            return

        lines = self.source.split('\n')
        for lineno, labels in self.panel_labels.items():
            line = lines[lineno - 1]
            indent = line[:len(line) - len(line.lstrip())]
            calls = ''.join(f'gettext_noop({label!r}); ' for label in labels)
            # Keep line numbers intact for gettext's source references
            lines[lineno - 1] = indent + calls + line.lstrip()
        Path(self.work_path).write_text('\n'.join(lines), encoding='utf-8')


class Command(_Command):
    build_file_class = PanelBuildFile

    @cached_property
    def panel_modules(self):
        modules = {
            (Path(app.path) / 'ui' / 'panels.py').resolve(): f'{app.name}.ui.panels'
            for app in apps.get_app_configs()
        }
        modules[Path(getsourcefile(ObjectAttributesPanel)).resolve()] = ObjectAttributesPanel.__module__
        return modules
