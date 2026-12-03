"""Actual query Row -> JSON -> persistent wizard state, in an isolated schema."""
import os
from types import SimpleNamespace
import unittest

URL=os.environ.get('TEST_DATABASE_URL')
if URL:
    from tests import test_sheets_sync_postgres as fixtures
    from src.models import User, UserRole
    from src.services.contracts import ContractService
    from src.services.dialogs import DialogStore


@unittest.skipUnless(URL,'TEST_DATABASE_URL is not set; isolated PostgreSQL required')
class DialogChoicePostgresTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixtures.SheetsPostgresTests.asyncSetUp(self)
        self.contracts=ContractService(self.sessions,SimpleNamespace())
        self.store=DialogStore(self.sessions)
        async with self.sessions.begin() as session:
            session.add(User(telegram_id=901,full_name='Synthetic manager',role=UserRole.SALES))

    async def cleanup_database(self):
        await fixtures.SheetsPostgresTests.cleanup_database(self)

    async def test_existing_brand_query_can_be_saved_in_wizard(self):
        choices=await self.contracts.brands(100)
        self.assertTrue(choices)
        await self.store.write('synthetic-brand-dialog',100,private=True,data={'brand_choices':choices})
        _,data=await self.store.read('synthetic-brand-dialog',100,private=True)
        self.assertEqual(data['brand_choices'],[[key,label] for key,label in choices])

    async def test_manager_query_survives_persistent_checkpoint(self):
        choices=await self.contracts.sales_choices(100)
        self.assertEqual(choices,[(901,'Synthetic manager')])
        await self.store.write('synthetic-manager-dialog',100,private=True,
            state='ContractWizard:manager',change_state=True,
            data={'request_id':'synthetic-crm','manager_choices':choices})
        state,data=await DialogStore(self.sessions).read('synthetic-manager-dialog',100,private=True,saved=True)
        self.assertEqual(state,'ContractWizard:manager')
        self.assertEqual(data['manager_choices'],[[901,'Synthetic manager']])
