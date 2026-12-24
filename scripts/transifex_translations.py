#!/usr/bin/env python3
"""Export untranslated strings from Transifex, and upload translations for them.

Usage: transifex_translations.py export <file>
       transifex_translations.py upload <file>

The exported JSON file lists each untranslated string with its missing translations set to null. Fill
these in, then upload the file. Uploaded translations are left unreviewed, and strings which already
have a translation are never overwritten. The API token is read from $TX_TOKEN or ~/.transifexrc, as
for the Transifex CLI client.
"""

import argparse
import ast
import json
import os
import re
import subprocess
import sys
import time
from configparser import ConfigParser
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen

API_URL = 'https://rest.api.transifex.com'
BASE_DIR = Path(__file__).resolve().parent.parent
BATCH_SIZE = 150  # Maximum items per bulk API request
PAGE_SIZE = 1000  # Maximum items per page of strings
STATS_RETRIES = 6
STATS_RETRY_INTERVAL = 10  # Seconds
SOURCE_LANGUAGE = 'en'
SOURCE_FILE = BASE_DIR / 'netbox' / 'translations' / SOURCE_LANGUAGE / 'LC_MESSAGES' / 'django.po'

# Matches {name}, %(name)s, %s, %%, and HTML tags
PLACEHOLDER_PATTERN = re.compile(r'\{[^{}]*\}|%(?:\(\w+\))?[-+#0-9.]*[a-zA-Z%]|</?[a-zA-Z][^>]*>')
TAG_PATTERN = re.compile(r'<(/?)([a-zA-Z][\w-]*)[^>]*?(/?)>')
VOID_TAGS = {'br', 'hr', 'img', 'input'}


class TransifexClient:

    def __init__(self):
        config = ConfigParser(interpolation=None)
        config.read(BASE_DIR / '.tx' / 'config')
        self.resource = next(section for section in config.sections() if section.startswith('o:'))
        self.project = self.resource.split(':r:')[0]

        self.token = os.environ.get('TX_TOKEN')
        if not self.token:
            credentials = ConfigParser(interpolation=None)
            credentials.read(Path.home() / '.transifexrc')
            self.token = credentials.get(config['main']['host'], 'token', fallback=None)
        if not self.token:
            sys.exit('No Transifex API token found: set $TX_TOKEN or create ~/.transifexrc')

    def request(self, path, method='GET', params=None, data=None):
        content_type = 'application/vnd.api+json'
        if data is not None:
            content_type += ';profile="bulk"'
        request = Request(
            f'{API_URL}/{path}' + (f'?{urlencode(params)}' if params else ''),
            method=method,
            data=json.dumps({'data': data}).encode() if data is not None else None,
            headers={
                'Authorization': f'Bearer {self.token}',
                'Accept': 'application/vnd.api+json',
                'Content-Type': content_type,
            },
        )
        with urlopen(request, timeout=60) as response:
            return json.load(response)

    def get_language_stats(self):
        """Return a mapping of language code to its string counts."""
        params = {'filter[project]': self.project, 'filter[resource]': self.resource}
        data = self.request('resource_language_stats', params=params)['data']
        return {item['id'].rsplit(':l:', 1)[1]: item['attributes'] for item in data}

    def get_plural_forms(self, language):
        return list(self.request(f'languages/l:{language}')['data']['attributes']['plural_rules'])

    def get_pages(self, path, params):
        params = {**params, 'filter[resource]': self.resource, 'limit': PAGE_SIZE}
        while True:
            page = self.request(path, params=params)
            yield page
            next_url = page['links'].get('next')
            if not next_url:
                return
            params['page[cursor]'] = parse_qs(urlsplit(next_url).query)['page[cursor]'][0]

    def get_source_strings(self):
        """Return the set of (context, singular, plural) keys for all source strings."""
        return {
            get_string_key(item['attributes']['context'], item['attributes']['strings'])
            for page in self.get_pages('resource_strings', {})
            for item in page['data']
        }

    def get_untranslated_strings(self, language):
        """Return a mapping of string hash to source string for a language's untranslated strings."""
        params = {
            'filter[language]': f'l:{language}',
            'filter[translated]': 'false',
            'include': 'resource_string',
        }
        return {
            item['attributes']['string_hash']: item['attributes']
            for page in self.get_pages('resource_translations', params)
            for item in page.get('included', [])
        }

    def upload(self, language, translations):
        """Upload a mapping of string hash to translated plural forms."""
        items = [
            {
                'type': 'resource_translations',
                'id': f'{self.resource}:s:{string_hash}:l:{language}',
                'attributes': {'strings': forms, 'reviewed': False, 'proofread': False},
            }
            for string_hash, forms in translations.items()
        ]
        for i in range(0, len(items), BATCH_SIZE):
            self.request('resource_translations', method='PATCH', data=items[i:i + BATCH_SIZE])


def describe_error(error):
    if isinstance(error, HTTPError):
        return f'HTTP {error.code}: {error.read().decode(errors="replace")[:500]}'
    return str(error)


def get_string_key(context, strings):
    """Return the (context, singular, plural) key of a source string, as used by read_source_strings()."""
    if 'one' in strings:
        return context, strings['one'], strings['other']
    return context, strings['other'], None


def read_source_strings(path=SOURCE_FILE):
    """Return a mapping of (context, singular, plural) to gettext flags for each string in a .po file."""
    strings = {}
    for block in path.read_text(encoding='utf-8').split('\n\n'):
        flags, fields, field = [], {}, None
        for line in block.splitlines():
            if line.startswith('#,'):
                flags = [flag.strip() for flag in line[2:].split(',')]
            elif line and not line.startswith('#'):
                if not line.startswith('"'):
                    field, line = line.split(' ', 1)
                fields[field] = fields.get(field, '') + ast.literal_eval(line)
        if fields.get('msgid'):  # Exclude the header
            strings[fields.get('msgctxt', ''), fields['msgid'], fields.get('msgid_plural')] = flags
    return strings


def get_gaps(stats):
    """Return a mapping of each incomplete language to its number of untranslated strings."""
    return {
        language: counts['untranslated_strings']
        for language, counts in sorted(stats.items())
        if language != SOURCE_LANGUAGE and counts['untranslated_strings']
    }


def export_strings(client, path):
    # Transifex imports the source file on its own schedule, so it may lag behind the repository
    remote_strings = client.get_source_strings()
    local_strings = read_source_strings().keys()
    if remote_strings != local_strings:
        print(
            f'Source strings differ: {len(local_strings - remote_strings)} not yet on Transifex, '
            f'{len(remote_strings - local_strings)} only on Transifex'
        )
        return 1

    entries = {}
    for language in get_gaps(client.get_language_stats()):
        plural_forms = client.get_plural_forms(language)
        for string_hash, string in client.get_untranslated_strings(language).items():
            entry = entries.setdefault(string_hash, {
                'hash': string_hash,
                'source': string['strings'],
                'context': string['context'],
                'comment': (string['developer_comment'] or '').strip(),
                'occurrences': string['occurrences'],
                'translations': {},
            })
            forms = plural_forms if string['pluralized'] else ['other']
            entry['translations'][language] = dict.fromkeys(forms)

    path.write_text(json.dumps(list(entries.values()), ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    count = sum(len(entry['translations']) for entry in entries.values())
    print(f'Exported {len(entries)} strings needing {count} translations to {path}')
    return 0


def tags_are_nested(text):
    stack = []
    for closing, name, self_closing in TAG_PATTERN.findall(text):
        if self_closing or name in VOID_TAGS:
            continue
        if not closing:
            stack.append(name)
        elif not stack or stack.pop() != name:
            return False
    return not stack


def validate_translation(source, translation):
    """Return a description of the first problem found, or None."""
    if not isinstance(translation, str) or not translation.strip():
        return 'missing translation'
    expected = sorted(PLACEHOLDER_PATTERN.findall(source))
    found = sorted(PLACEHOLDER_PATTERN.findall(translation))
    if expected != found:
        return f'placeholders or tags differ: expected {expected}, found {found}'
    for character in '{}%':
        if source.count(character) != translation.count(character):
            return f'stray or missing {character!r}'
    if tags_are_nested(source) and not tags_are_nested(translation):
        return 'tags are not nested correctly'
    # msgfmt requires these to match
    if source.startswith('\n') != translation.startswith('\n') or source.endswith('\n') != translation.endswith('\n'):
        return 'leading or trailing newline differs'
    return None


def validate_form(source, form, translation):
    """Validate a plural form, allowing a singular form to match either form of the source string."""
    problem = validate_translation(source['other'], translation)
    if problem and form == 'one' and 'one' in source:
        return validate_translation(source['one'], translation)
    return problem


def check_format(entries, flags):
    """Return msgfmt's errors for a mapping of (context, singular, plural) to translated forms."""
    def quote(text):
        return json.dumps(text, ensure_ascii=False)

    blocks = ['msgid ""\nmsgstr "Content-Type: text/plain; charset=UTF-8\\n"']
    for key, forms in entries.items():
        context, singular, plural = key
        lines = [f'#, {", ".join(flags[key])}'] if flags.get(key) else []
        if context:
            lines.append(f'msgctxt {quote(context)}')
        lines.append(f'msgid {quote(singular)}')
        if plural is None:
            lines.append(f'msgstr {quote(forms["other"])}')
        else:
            lines.append(f'msgid_plural {quote(plural)}')
            lines.extend(f'msgstr[{i}] {quote(text)}' for i, text in enumerate(forms.values()))
        blocks.append('\n'.join(lines))
    result = subprocess.run(
        ['msgfmt', '--check-format', '-o', os.devnull, '-'],
        input='\n\n'.join(blocks) + '\n', capture_output=True, encoding='utf-8',
    )
    return result.stderr.strip() if result.returncode else ''


def upload_strings(client, path):
    entries = json.loads(path.read_text(encoding='utf-8'))

    # Validate the whole file before uploading anything
    errors = 0
    languages = {}
    for entry in entries:
        for language, forms in entry['translations'].items():
            languages.setdefault(language, {})[entry['hash']] = forms
            for form, translation in forms.items():
                if problem := validate_form(entry['source'], form, translation):
                    print(f'{language}: {entry["source"]["other"]!r} ({form}): {problem}')
                    errors += 1
    if not errors:
        # Also check that the translations will compile
        flags = read_source_strings()
        for language, translations in sorted(languages.items()):
            messages = {
                get_string_key(entry['context'], entry['source']): translations[entry['hash']]
                for entry in entries if entry['hash'] in translations
            }
            if problems := check_format(messages, flags):
                print(f'{language}: {problems}')
                errors += 1
    if errors:
        print(f'Found {errors} problems; nothing was uploaded')
        return 1

    for language, translations in sorted(languages.items()):
        try:
            # Someone may have translated a string since the export
            untranslated = client.get_untranslated_strings(language)
            pending = {key: forms for key, forms in translations.items() if key in untranslated}
            client.upload(language, pending)
        except OSError as e:
            print(f'{language}: upload failed: {describe_error(e)}')
            errors += 1
        else:
            print(f'{language}: uploaded {len(pending)}, skipped {len(translations) - len(pending)}')

    # Transifex may take a moment to update its statistics
    remaining = get_gaps(client.get_language_stats())
    for _ in range(STATS_RETRIES):
        if errors or not remaining:
            break
        time.sleep(STATS_RETRY_INTERVAL)
        remaining = get_gaps(client.get_language_stats())
    if errors or remaining:
        print(f'Untranslated strings remain: {remaining}')
        return 1
    print('OK: all languages are fully translated')
    return 0


def main():
    parser = argparse.ArgumentParser(description='Export and upload untranslated strings on Transifex.')
    parser.add_argument('command', choices=('export', 'upload'))
    parser.add_argument('file', type=Path)
    args = parser.parse_args()

    command = export_strings if args.command == 'export' else upload_strings
    try:
        return command(TransifexClient(), args.file)
    except OSError as e:
        print(f'Failed: {describe_error(e)}')
        return 1


if __name__ == '__main__':
    sys.exit(main())
