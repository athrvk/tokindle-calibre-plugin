import unittest

import support  # noqa: F401
from tokindle import sentlog as S
from tokindle.sentcolumn import without_columns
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

    def test_columns(self):
        # (what it shows, the outbox items of one book, toKindle, Last sent)
        cases = [
            ('nothing sent', [], '', None),
            ('not sent yet, or failed', [item(1, state=FAILED, **KOBO)], '', None),
            ('emailed', [item(1, **KINDLE)], 'Kindle', 1),
            ('two places: by name, latest day', [item(1, **KINDLE), item(2, **KOBO)],
             'Kindle, Kobo', 2),
            ('the same in the other order', [item(1, **KOBO), item(2, **KINDLE)],
             'Kindle, Kobo', 2),
            ('sent again: the latest day', [item(1, **KOBO), item(3, **KOBO)], 'Kobo', 3),
            ('already there: nothing new was sent',
             [item(1, **KOBO), item(3, duplicate=True, **KOBO)], 'Kobo', 1),
            ('already there, first time seen', [item(3, duplicate=True, **KOBO)], 'Kobo', 3),
            ('no name from the server: the menu label',
             [item(1, device='k', label='KOReader: Kobo')], 'Kobo', 1),
        ]
        for what, items, where, when in cases:
            with self.subTest(what):
                record = {}
                for i in items + items:  # filling in twice changes nothing
                    record = S.add(record, i)
                self.assertEqual((S.places(record), S.last_sent(record)), (where, when))

    def test_names_as_on_the_account_now(self):
        record = S.add(S.add({}, item(1, **KOBO)), item(2, **KINDLE))
        for devices, name in (([{'id': 'k', 'name': 'My Libra'}], 'My Libra'),
                              ([{'id': 'other', 'name': 'X'}], 'Kobo'), (None, 'Kobo')):
            with self.subTest(name):
                self.assertEqual(S.places(S.renamed(record, devices)), 'Kindle, ' + name)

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
                self.assertEqual((S.places(bad), S.last_sent(bad)), ('', None))
                self.assertEqual(S.sent_before({1: bad}, 'k'), [])
                self.assertEqual(S.places(S.add(bad, item(1, **KOBO))), 'Kobo')

    def test_sent_copy_leaves_the_columns_out(self):
        class Book(object):
            columns = {'#tokindle': 'Kobo', '#tokindle_sent': 1, '#genre': 'Novel'}

            def get_all_user_metadata(self, make_copy):
                return self.columns

            def set_all_user_metadata(self, columns):
                self.columns = columns
        book = Book()
        without_columns(book)
        self.assertEqual(book.columns, {'#genre': 'Novel'})


if __name__ == '__main__':
    unittest.main()
