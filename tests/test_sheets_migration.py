"""Compile migration SQL with the production dialect without a running DB."""
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

HAS_SQL_DEPS = bool(importlib.util.find_spec("sqlalchemy") and importlib.util.find_spec("alembic"))


@unittest.skipUnless(HAS_SQL_DEPS, "SQLAlchemy and Alembic must be installed")
class SheetsMigrationTests(unittest.TestCase):
    def test_function_literal_does_not_become_a_bound_parameter(self):
        import sqlalchemy as sa
        from sqlalchemy.dialects.postgresql.asyncpg import dialect

        path = Path(__file__).resolve().parents[1] / "migrations/versions/0003_sheets_outbox.py"
        spec = importlib.util.spec_from_file_location("sheets_outbox_migration", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        operation = Mock()
        with patch.object(module, "op", operation):
            module.upgrade()

        functions = []
        for call in operation.execute.call_args_list:
            statement = call.args[0]
            if isinstance(statement, str):
                statement = sa.text(statement)
            compiled = statement.compile(dialect=dialect())
            self.assertFalse(getattr(compiled, "binds", {}), "Migration SQL must not require runtime bind parameters")
            rendered = str(compiled)
            if "CREATE FUNCTION" in rendered:
                functions.append(rendered)
        self.assertEqual(len(functions), 1)
        self.assertIn("TG_TABLE_NAME || ':version=' || generation::text", functions[0])


if __name__ == "__main__":
    unittest.main()
