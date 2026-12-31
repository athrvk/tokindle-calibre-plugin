import unittest

import support  # noqa: F401
from tokindle import sentlog as S
from tokindle.sentcolumn import without_column
from tokindle.kindlemail import KINDLE_EMAIL
from tokindle.outbox import FAILED, SENT


def item(at, device=None, name=None, state=SENT, dest=None, duplicate=False, label=''):
    return {'state': state, 'finished': at, 'dest': dest, 'device_id': None, 'label': label,
            'result': {'device_id': device, 'device_name': name, 'duplicate': duplicate}}


def day(at):
    return 'day %d' % at


KINDLE = dict(dest=KINDLE_EMAIL, label='Kindle (email)')
KOBO = dict(device='k', name='Kobo')


class SentLog(unittest.TestCase):

    def test_column_text(self):
        # (what it shows, the outbox items of one book, the column's text)
        cases = [
            ('nothing sent', [], ''),
            ('not sent yet, or failed', [item(1, state=FAILED, **KOBO)], ''),
            ('emailed, never "delivered"', [item(1, **KINDLE)], 'Kindle: emailed day 1'),
            ('newest place first', [item(1, **KOBO), item(2, **KINDLE)],
             'Kindle: emailed day 2; Kobo: sent day 1'),
            ('again: the latest day', [item(1, **KOBO), item(3, **KOBO)], 'Kobo: sent day 3'),
            ('already there: nothing new was sent',
             [item(1, **KOBO), item(3, duplicate=True, **KOBO)], 'Kobo: sent day 1'),
            ('already there, first time seen', [item(3, duplicate=True, **KOBO)],
             'Kobo: sent day 3'),
            ('a renamed e-reader', [item(1, **KOBO), item(2, device='k', name='Libra')],
             'Libra: sent day 2'),
            ('no name from the server: the menu label',
             [item(1, device='k', label='KOReader: Kobo')], 'Kobo: sent day 1'),
        ]
        for what, items, text in cases:
            with self.subTest(what):
                record = {}
                for i in items:
                    record = S.add(record, i)
                self.assertEqual(S.column_text(record, day), text)
                # Filling in from the same outbox again changes nothing.
                for i in items:
                    record = S.add(record, i)
                self.assertEqual(S.column_text(record, day), text)

    def test_names_as_on_the_account_now(self):
        record = S.add(S.add({}, item(1, **KOBO)), item(2, **KINDLE))
        for devices, name in (([{'id': 'k', 'name': 'My Libra'}], 'My Libra'),
                              ([{'id': 'other', 'name': 'X'}], 'Kobo'), (None, 'Kobo')):
            with self.subTest(name):
                self.assertEqual(S.column_text(S.renamed(record, devices), day),
                                 'Kindle: emailed day 2; %s: sent day 1' % name)

    def test_question_before_sending_again(self):
        kobo = S.add({}, item(1, **KOBO))
        mail = S.add({}, item(2, **KINDLE))
        # (selected books' records, destination, books sent there, question)
        cases = [
            ([{}, None], 'k', [], None),
            ([kobo], KINDLE_EMAIL, [], None),
            ([kobo], None, [], None),
            ([kobo], 'k', [0], 'You sent this book to Kobo on day 1. Send it again?'),
            ([mail], KINDLE_EMAIL, [0],
             'You emailed this book to your Kindle on day 2. Send it again?'),
            ([kobo, kobo], 'k', [0, 1],
             'You already sent these 2 books to Kobo. Send them again?'),
            ([{}, mail, {}], KINDLE_EMAIL, [1],
             'You already emailed 1 of these 3 books to your Kindle.'),
        ]
        for records, key, sent, question in cases:
            with self.subTest(question):
                records = dict(enumerate(records))
                self.assertEqual(S.sent_before(records, key), sent)
                self.assertEqual(S.question(records, key, len(records), day), question)

    def test_damaged_record(self):
        for bad in (None, 'x', [], {'k': 1}, {'k': {'at': 'x'}}, {'k': {'name': 'Kobo'}}):
            with self.subTest(bad):
                self.assertEqual(S.column_text(bad, day), '')
                self.assertEqual(S.sent_before({1: bad}, 'k'), [])
                self.assertEqual(S.column_text(S.add(bad, item(1, **KOBO)), day),
                                 'Kobo: sent day 1')

    def test_sent_copy_leaves_the_column_out(self):
        class Book(object):
            columns = {'#tokindle': 'Kobo: sent', '#genre': 'Novel'}

            def get_all_user_metadata(self, make_copy):
                return self.columns

            def set_all_user_metadata(self, columns):
                self.columns = columns
        book = Book()
        without_column(book)
        self.assertEqual(book.columns, {'#genre': 'Novel'})


if __name__ == '__main__':
    unittest.main()
