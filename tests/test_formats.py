import unittest

import support  # noqa: F401
from tokindle.formats import Choice, NoUsableFormat, choose_format, guard_conversion

CALIBRE_INPUT = ['EPUB', 'AZW3', 'MOBI', 'FB2', 'PDF', 'DJVU', 'CBZ', 'CBR', 'DOCX', 'RTF',
                 'TXT', 'HTML', 'ODT', 'AZW', 'PRC', 'LIT']


class ChooseFormat(unittest.TestCase):

    def c(self, fmts, always=False, conv=CALIBRE_INPUT):
        return choose_format(fmts, always, conv)

    def test_epub_wins(self):
        self.assertEqual(self.c(['PDF', 'MOBI', 'EPUB', 'AZW3']), Choice('EPUB'))
        self.assertEqual(self.c(['epub']), Choice('EPUB'))

    def test_order_after_epub(self):
        self.assertEqual(self.c(['FB2', 'MOBI', 'AZW3']), Choice('AZW3'))
        self.assertEqual(self.c(['FB2', 'MOBI']), Choice('MOBI'))
        self.assertEqual(self.c(['FB2', 'PDF']), Choice('FB2'))

    def test_fixed_layout_as_is(self):
        for f in ('PDF', 'DJVU', 'CBZ', 'CBR'):
            self.assertEqual(self.c([f]), Choice(f))
            # never converted, even with "always EPUB"
            self.assertEqual(self.c([f], always=True), Choice(f))

    def test_djv_maps_to_djvu(self):
        self.assertEqual(choose_format(['DJV']).server_format, 'djvu')

    def test_readable_format_beats_conversion(self):
        self.assertEqual(self.c(['DOCX', 'PDF']), Choice('PDF'))
        self.assertEqual(self.c(['DOCX', 'MOBI']), Choice('MOBI'))

    def test_converts_others(self):
        for f in ('DOCX', 'RTF', 'TXT', 'HTML', 'ODT', 'AZW', 'LIT'):
            self.assertEqual(self.c([f]), Choice('EPUB', convert=True))

    def test_always_epub(self):
        self.assertEqual(self.c(['AZW3'], always=True), Choice('EPUB', convert=True))
        self.assertEqual(self.c(['MOBI', 'PDF'], always=True), Choice('EPUB', convert=True))
        self.assertEqual(self.c(['EPUB', 'MOBI'], always=True), Choice('EPUB'))
        self.assertEqual(self.c(['PDF', 'CBZ'], always=True), Choice('PDF'))

    def test_comic_containers_are_never_sources(self):
        with self.assertRaises(NoUsableFormat):
            self.c(['CB7'], conv=CALIBRE_INPUT + ['CB7'])

    def test_unknown_format_without_converter(self):
        with self.assertRaises(NoUsableFormat):
            self.c(['KFX'])  # not in this Calibre's input formats
        self.assertEqual(self.c(['KFX'], conv=CALIBRE_INPUT + ['KFX']), Choice('EPUB', convert=True))

    def test_no_files(self):
        with self.assertRaises(NoUsableFormat) as cm:
            self.c([])
        self.assertIn('no files', str(cm.exception))

    def test_original_formats_ignored(self):
        self.assertEqual(self.c(['ORIGINAL_EPUB', 'MOBI']), Choice('MOBI'))

    def test_any_convertible_when_none(self):
        self.assertEqual(choose_format(['WEIRD'], convertible=None), Choice('EPUB', convert=True))

    def test_fbz_is_sent_as_fb2_zip(self):
        self.assertEqual(self.c(['FBZ', 'PDF']), Choice('FBZ'))
        self.assertEqual(Choice('FBZ').server_format, 'fb2.zip')
        self.assertEqual(self.c(['FBZ', 'FB2']), Choice('FB2'))

    def test_server_formats_are_canonical(self):
        from tokindle.filename import canonical_format
        from tokindle.formats import SERVER_FORMAT
        for calibre_fmt, server_fmt in SERVER_FORMAT.items():
            self.assertEqual(canonical_format(server_fmt), server_fmt, calibre_fmt)

    def test_server_format(self):
        self.assertEqual(Choice('AZW3').server_format, 'azw3')
        self.assertEqual(Choice('EPUB', True).server_format, 'epub')


class GuardConversion(unittest.TestCase):
    """I2: Calibre picks the conversion input; never let it be a PDF or comic."""

    def test_pdf_and_txt_with_always_epub(self):
        fmts = ['PDF', 'TXT']
        choice = choose_format(fmts, True, CALIBRE_INPUT)
        self.assertEqual(choice, Choice('EPUB', convert=True))
        # Calibre's default input_format_order picks PDF here: send the PDF.
        self.assertEqual(guard_conversion(choice, fmts, 'pdf'), Choice('PDF'))
        # If Calibre would read the TXT, the conversion is fine.
        self.assertEqual(guard_conversion(choice, fmts, 'txt'), choice)
        # Unknown input with a PDF present: play safe.
        self.assertEqual(guard_conversion(choice, fmts, None), Choice('PDF'))

    def test_docx_and_cbz(self):
        fmts = ['CBZ', 'DOCX']
        choice = choose_format(fmts, True, CALIBRE_INPUT)
        self.assertEqual(guard_conversion(choice, fmts, 'CBZ'), Choice('CBZ'))
        self.assertEqual(guard_conversion(choice, fmts, 'docx'), choice)

    def test_no_fixed_layout(self):
        choice = choose_format(['DOCX'], False, CALIBRE_INPUT)
        self.assertEqual(guard_conversion(choice, ['DOCX'], None), choice)
        self.assertEqual(guard_conversion(choice, ['DOCX'], 'docx'), choice)

    def test_comic_input_without_as_is_format(self):
        choice = Choice('EPUB', convert=True)
        with self.assertRaises(NoUsableFormat):
            guard_conversion(choice, ['CB7', 'TXT'], 'cb7')

    def test_no_conversion_untouched(self):
        self.assertEqual(guard_conversion(Choice('MOBI'), ['MOBI', 'PDF'], 'pdf'), Choice('MOBI'))


if __name__ == '__main__':
    unittest.main()
