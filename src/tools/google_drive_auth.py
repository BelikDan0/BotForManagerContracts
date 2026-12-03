"""Run once on the Windows PC running the bot: python -m src.tools.google_drive_auth."""
import argparse
from pathlib import Path
import os

from src.integrations.google_drive_auth import DriveAuthError, load_user_credentials, login

ROOT = Path(__file__).resolve().parents[2]


def configured_path(name, default):
    value = Path(os.environ.get(name) or default)
    return value if value.is_absolute() else ROOT / value


def main():
    parser = argparse.ArgumentParser(description='Подключить личный Google Drive для бота через браузер.')
    parser.add_argument('--reauthorize', action='store_true', help='Повторить вход и заменить сохранённый OAuth-токен.')
    args = parser.parse_args()
    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / '.env')
        client = configured_path('GOOGLE_DRIVE_OAUTH_CLIENT_FILE', 'secrets/google-drive-oauth-client.json')
        token = configured_path('GOOGLE_DRIVE_OAUTH_TOKEN_FILE', 'secrets/google-drive-token.json')
        if token.exists() and not args.reauthorize:
            load_user_credentials(token)
            print('OAuth-токен уже готов. Для входа другим аккаунтом добавьте --reauthorize.')
        else:
            print('Откроется браузер. Выберите Google-аккаунт владельца папки и разрешите доступ к Google Drive.')
            print('Запрашивается доступ к Drive для работы с существующей папкой и документами; он не ограничен одной папкой.')
            login(client, token)
            print('Вход выполнен. Токен сохранён локально. Теперь запустите бот и выполните /google_status.')
        print('Настройка в .env: GOOGLE_DRIVE_AUTH_MODE=oauth')
    except DriveAuthError as error:
        raise SystemExit(str(error)) from None
    except ImportError:
        raise SystemExit('Установите зависимости: python -m pip install -r requirements.txt') from None
    except Exception:
        raise SystemExit('Не удалось выполнить настройку OAuth. Проверьте файлы, права и подключение. Секреты в консоль не выводятся.') from None


if __name__ == '__main__':
    main()
