from sqlalchemy.dialects import postgresql

from src.models import User, UserRole
from src.services.access import visible_projects


def compiled(user: User):
    query = visible_projects(user)
    statement = query.compile(dialect=postgresql.dialect())
    return str(statement), statement.params


def test_sales_query_is_limited_to_assigned_projects() -> None:
    user = User(id=42, telegram_id=123456, full_name="Test Sales", role=UserRole.SALES, is_active=True)
    sql, params = compiled(user)
    assert "projects.assigned_sales_id" in sql
    assert 42 in params.values()


def test_blocked_user_has_empty_project_scope() -> None:
    user = User(id=42, telegram_id=123456, full_name="Test Owner", role=UserRole.OWNER, is_active=False)
    sql, _ = compiled(user)
    assert "WHERE false" in sql


def test_owner_can_query_all_projects() -> None:
    user = User(id=1, telegram_id=123456, full_name="Test Owner", role=UserRole.OWNER, is_active=True)
    sql, _ = compiled(user)
    assert " WHERE " not in sql
