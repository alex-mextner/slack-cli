"""Invalid archive metadata is rejected before inspection or native preparation."""

import contextlib
import io
import json
import unittest
from unittest.mock import patch
import zipfile

from PIL import Image
from slack_cli import archive_input
from slack_cli.archive_input import Archive, inspect_archive
from slack_cli.cli import main
from slack_cli.import_emoji import _image
from slack_cli.migration_common import MigrationError
import test_importer as fixtures
import test_cli as legacy_fixtures


class ArchiveBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ImportTests()
        self.fixture.setUp()

    def tearDown(self):
        self.fixture.tearDown()

    def replace(self, name, value, *, raw=False):
        path = self.fixture.source
        with zipfile.ZipFile(path) as archive:
            contents = {entry.filename: archive.read(entry) for entry in archive.infolist()}
        contents['slack-archive/' + name] = value if raw else json.dumps(value)
        with zipfile.ZipFile(path, 'w') as archive:
            for member, data in contents.items():
                archive.writestr(member, data)

    def test_metadata_objects_have_explicit_shape_errors(self):
        cases = [
            ('manifest.json', []),
            ('manifest.json', dict(self.fixture.manifest, workspace=[])),
            ('manifest.json', dict(self.fixture.manifest, self=None)),
            ('attachments.json', []),
            ('attachments.json', {'files': [None]}),
        ]
        for name, value in cases:
            with self.subTest(name=name, value=value):
                self.fixture.write()
                self.replace(name, value)
                with self.assertRaises(MigrationError):
                    inspect_archive(self.fixture.source)

    def test_message_and_file_records_are_objects(self):
        for value in [[], dict(self.fixture.messages[0], files=[None])]:
            with self.subTest(value=value):
                self.fixture.write()
                self.replace('messages.jsonl', json.dumps(value) + '\n', raw=True)
                with self.assertRaises(MigrationError):
                    inspect_archive(self.fixture.source)

    def test_invalid_attachment_path_is_a_validation_error(self):
        self.replace('attachments.json', {'files': [{
            'file_id': 'FFILE', 'available': True, 'path': None,
            'bytes': 0, 'sha256': '0' * 64,
        }]})
        with self.assertRaises(MigrationError):
            inspect_archive(self.fixture.source)

    def test_emoji_document_and_rows_are_objects(self):
        for document in [[], {'emoji': [None]}, {'emoji': [{'name': [], 'available': False}]}]:
            with self.subTest(document=document):
                self.fixture.write()
                self.replace('emoji.json', document)
                with Archive(self.fixture.source) as source:
                    with self.assertRaises(MigrationError):
                        source.verify_assets()

    def test_parser_recursion_is_a_bounded_validation_error(self):
        with patch('slack_cli.archive_input.json.loads', side_effect=RecursionError):
            with self.assertRaises(MigrationError):
                inspect_archive(self.fixture.source)

    def test_message_inventory_size_is_bounded_before_any_row_is_parsed(self):
        parsed = []
        original = archive_input.parse_json
        def spying(data):
            parsed.append(data)
            return original(data)
        with patch.object(archive_input, 'MESSAGES_LIMIT', 64), \
             patch.object(archive_input, 'parse_json', spying):
            with self.assertRaisesRegex(MigrationError, 'archive_messages_too_large'):
                inspect_archive(self.fixture.source)
        self.assertEqual([row for row in parsed if b'channel_id' in row], [])

    def test_declared_message_count_must_fit_the_inventory_before_parsing(self):
        self.fixture.manifest['message_count'] = 400_000
        self.fixture.write()
        parsed = []
        original = archive_input.parse_json
        def spying(data):
            parsed.append(data)
            return original(data)
        with patch.object(archive_input, 'parse_json', spying):
            with self.assertRaisesRegex(MigrationError, 'archive_message_count_mismatch'):
                inspect_archive(self.fixture.source)
        self.assertEqual([row for row in parsed if b'channel_id' in row], [])

    def test_rows_beyond_the_declared_count_stop_the_read_at_once(self):
        extra = [dict(self.fixture.messages[0], ts='1700000100.00000' + str(index)) for index in range(1, 5)]
        self.fixture.messages.extend(extra)
        self.fixture.write()
        added = []
        original = Archive._add_message
        def counting(archive, row):
            added.append(row['ts'])
            return original(archive, row)
        with patch.object(Archive, '_add_message', counting):
            with self.assertRaisesRegex(MigrationError, 'archive_message_count_mismatch'):
                inspect_archive(self.fixture.source)
        # Two rows are declared; the third proves the overflow and nothing after it is read.
        self.assertEqual(len(added), 3)

    def test_image_library_limits_are_validation_errors(self):
        for error in [Image.DecompressionBombError, Image.DecompressionBombWarning]:
            with self.subTest(error=error.__name__):
                with patch.object(Image, 'open', side_effect=error('synthetic limit')):
                    with self.assertRaises(MigrationError):
                        _image(b'synthetic')

    def test_inspect_reports_invalid_shape_without_traceback(self):
        self.replace('manifest.json', [])
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            result = main(['inspect', str(self.fixture.source)])
        self.assertEqual(result, 1)
        self.assertEqual(output.getvalue(), '')
        self.assertIn('invalid_archive_manifest', errors.getvalue())
        self.assertNotIn('Traceback', errors.getvalue())

    def test_offline_conversion_emits_one_json_document(self):
        fixture = legacy_fixtures.TestCLI()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            result = main(['convert', '--archive', str(fixture.source),
                           '--identities', str(fixture.map), '--output', str(fixture.output)])
        self.assertEqual(result, 0, errors.getvalue())
        document = json.loads(output.getvalue())
        self.assertEqual(document['messages'], 2)
        self.assertTrue(fixture.output.is_file())


class EmojiDecoderSurface(unittest.TestCase):
    """Pillow may only try the three formats Mattermost accepts for an emoji."""

    def picture(self, image_format):
        mode = 'RGB' if image_format == 'JPEG' else 'RGBA'
        buffer = io.BytesIO()
        Image.new(mode, (4, 4), 'red').save(buffer, format=image_format)
        return buffer.getvalue()

    def test_the_accepted_formats_still_verify(self):
        for image_format in ('PNG', 'GIF', 'JPEG'):
            with self.subTest(image_format=image_format):
                _image(self.picture(image_format))

    def test_the_decoders_of_every_other_format_are_never_run(self):
        from PIL import BmpImagePlugin, TiffImagePlugin, WebPImagePlugin, features
        decoders = [('BMP', BmpImagePlugin.BmpImageFile), ('TIFF', TiffImagePlugin.TiffImageFile)]
        if features.check('webp'):
            decoders.append(('WEBP', WebPImagePlugin.WebPImageFile))
        for image_format, decoder in decoders:
            with self.subTest(image_format=image_format):
                data = self.picture(image_format)
                with patch.object(decoder, '_open', side_effect=AssertionError('decoder ran')):
                    with self.assertRaisesRegex(MigrationError, 'emoji_image_format'):
                        _image(data)

    def test_bytes_that_are_no_image_at_all_are_a_format_error_too(self):
        with self.assertRaisesRegex(MigrationError, 'emoji_image_format'):
            _image(b'not an image at all')


if __name__ == '__main__':
    unittest.main()
