"""Aiogram storage adapter; keys isolate bot, user, chat, topic and destiny."""
from aiogram.fsm.state import State
from aiogram.fsm.storage.base import BaseStorage
from src.integrations.dialog_state import dialog_key


class PostgresDialogStorage(BaseStorage):
    def __init__(self, store):
        self.store = store

    @staticmethod
    def _key(key):
        return dialog_key(key.bot_id, key.chat_id, key.user_id, key.thread_id,
                          getattr(key, "business_connection_id", None), key.destiny)

    async def set_state(self, key, state=None):
        value = state.state if isinstance(state, State) else state
        await self.store.write(self._key(key), key.user_id, private=key.chat_id == key.user_id,
                               state=value, change_state=True)

    async def get_state(self, key):
        state, _ = await self.store.read(self._key(key), key.user_id, private=key.chat_id == key.user_id)
        return state

    async def set_data(self, key, data):
        await self.store.write(self._key(key), key.user_id, private=key.chat_id == key.user_id, data=data)

    async def get_data(self, key):
        _, data = await self.store.read(self._key(key), key.user_id, private=key.chat_id == key.user_id)
        return data

    async def update_data(self, key, data):
        return await self.store.write(self._key(key), key.user_id, private=key.chat_id == key.user_id,
                                      data=data, merge=True)

    async def saved_dialog(self, key):
        return await self.store.read(self._key(key), key.user_id, private=key.chat_id == key.user_id, saved=True)

    async def close(self):
        pass  # Engine lifetime belongs to bot.main.
