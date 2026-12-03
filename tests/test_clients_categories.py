"""Category planning with a local structural API simulator (no Google writes)."""
import unittest
from unittest.mock import AsyncMock

from src.integrations.clients_categories import category_layout_requests, service_category
from src.integrations.clients_overview import CLIENT_HEADERS, DB_KEY, OverviewSheet, _Plan, overview_requests
from src.integrations.google_sheets_adapter import GoogleSheetsAdapter
from tests.test_clients_overview import apply, owned, record, sheets

CELL = GoogleSheetsAdapter._cell


def grouped():
    sources = sheets()
    rows = [[] for _ in range(30)]
    rows[4] = [*CLIENT_HEADERS, 'Заметка', DB_KEY]
    rows[5] = ['ЭТАЛОН · геомаркетинг · договоров: 1']
    rows[6] = [1, 'Old Geo', 'Old company', 'Геомаркетинг']
    rows[10] = ['ЭТАЛОН · CRM · договоров: 1']
    rows[11] = [2, 'Old CRM', 'Old company', 'CRM']
    rows[15] = ['ЭТАЛОН · остальное: SEO, Директ, сайты · договоров: 1']
    rows[16] = [3, 'Old Site', 'Old company', 'Сайт']
    return [OverviewSheet(1, 'Клиенты', 30, len(rows[4]), rows), sources[1]]


def prepare(sources, data):
    for _ in range(6):
        requests = category_layout_requests(sources, data, CELL)
        if not requests:
            return sources
        sources = apply(sources, requests)
    raise AssertionError('Structure did not converge')


def sync(sources, records):
    data = {'Клиенты': records, 'Архив': []}
    sources = prepare(sources, data)
    return apply(sources, overview_requests(sources, data, CELL))


def position(sheet, key):
    return next(i for i, row in enumerate(sheet.values) if key in row)


class CategoriesTests(unittest.TestCase):
    def test_catalog_and_template_profiles(self):
        for name in ['Геомаркетинг', 'GEO', 'гео']:
            self.assertEqual(service_category(name), 'geo')
        self.assertEqual(service_category('CRM (разово)'), 'crm')
        self.assertEqual(service_category('Индивидуальная услуга', 'crm'), 'crm')
        self.assertEqual(service_category('Разработка сайта (разово)'), 'other')
        self.assertEqual(service_category('SEO'), 'other')

    def test_three_groups_and_retry(self):
        records = [record(id='service:1', service_name='Геомаркетинг'),
                   record(id='service:2', service_name='CRM'), record(id='service:3')]
        first = sync(grouped(), records)
        self.assertEqual([position(first[0], r['id']) for r in records], [7, 12, 17])
        second = sync(first, records)
        for r in records:
            self.assertEqual(sum(r['id'] in row for row in second[0].values), 1)
            self.assertEqual(position(first[0], r['id']), position(second[0], r['id']))
        self.assertEqual(second[0].row_count, 30)

    def test_full_group_inserts_before_next_header_and_preserves_rows(self):
        original = grouped()
        for index in range(7, 10):
            original[0].values[index] = [index, 'Existing', 'Existing company', 'Геомаркетинг']
        result = sync(original, [record(service_name='Геомаркетинг')])
        self.assertEqual(position(result[0], 'service:1'), 10)
        self.assertIn('CRM', result[0].values[11][0])
        self.assertEqual(result[0].values[12][1], 'Old CRM')
        self.assertEqual(result[0].row_count, 31)
        self.assertEqual(result[0].values[5][0], 'ЭТАЛОН · геомаркетинг · договоров: 5')

    def test_existing_footer_row_moves_with_unknown_notes(self):
        original = grouped()
        original[0].values[22] = ['Данные бота · источник PostgreSQL'] + [''] * 15 + ['__db_section__']
        original[0].values[23] = [4, 'Synthetic brand', 'Synthetic company', 'Сайт'] + [''] * 11 + ['Keep note', 'service:1']
        result = sync(original, [record()])
        self.assertEqual(position(result[0], 'service:1'), 17)
        self.assertEqual(owned(result[0])[15], 'Keep note')
        self.assertFalse(any('__db_section__' in row for row in result[0].values))
        self.assertFalse(any('service:1' in row for row in result[0].values[18:]))
        self.assertEqual(position(sync(result, [record()])[0], 'service:1'), 17)

    def test_change_category_moves_same_id(self):
        result = sync(grouped(), [record()])
        result = sync(result, [record(service_name='CRM')])
        self.assertEqual(position(result[0], 'service:1'), 12)
        self.assertEqual(sum('service:1' in row for row in result[0].values), 1)

    def test_user_note_reserves_empty_slot(self):
        original = grouped()
        original[0].values[17] = [''] * 15 + ['Manual note']
        result = sync(original, [record()])
        self.assertEqual(position(result[0], 'service:1'), 18)
        self.assertEqual(result[0].values[17][15], 'Manual note')

    def test_ambiguous_sections_fail(self):
        original = grouped()
        original[0].values[20] = ['Другой бренд CRM · договоров: 0']
        with self.assertRaisesRegex(ValueError, 'Несколько разделов'):
            prepare(original, {'Клиенты': [record()], 'Архив': []})

    def test_empty_layout_converges(self):
        original = [OverviewSheet(1, 'Клиенты', 20, 16, []),
                    OverviewSheet(2, 'Архив', 20, 16, [])]
        result = sync(original, [record(), record(id='service:2', service_name='CRM')])
        self.assertIsNotNone(owned(result[0]))
        self.assertIsNotNone(owned(result[0], 'service:2'))

    def test_lost_structural_response_reuses_inserted_capacity(self):
        original = grouped()
        for index in range(7, 10):
            original[0].values[index] = [index, 'Existing', 'Company', 'GEO']
        data = {'Клиенты': [record(service_name='GEO')], 'Архив': []}
        committed = apply(original, category_layout_requests(original, data, CELL))
        result = sync(committed, data['Клиенты'])
        self.assertEqual(result[0].row_count, 31)
        self.assertEqual(position(result[0], 'service:1'), 10)


class AdapterLayoutTests(unittest.IsolatedAsyncioTestCase):
    async def test_adapter_rereads_committed_structure(self):
        state = grouped()
        state[0].values[4] = state[0].values[4][:-1]  # New ID column needs persisting.
        book = AsyncMock()
        async def write(body):
            nonlocal state
            state = apply(state, body['requests'])
        book.batch_update.side_effect = write
        async def read():
            return book, state
        adapter = GoogleSheetsAdapter(spreadsheet_id='test', mock=False)
        adapter.mock = False
        adapter._read_overviews = AsyncMock(side_effect=read)
        await adapter.sync_overviews({'Клиенты': [record()], 'Архив': []})
        self.assertGreater(adapter._read_overviews.await_count, 1)
        self.assertEqual(position(state[0], 'service:1'), 17)
