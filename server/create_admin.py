"""Однократная локальная настройка первого администратора."""
import argparse
from getpass import getpass

from pydantic import ValidationError

import auth
import db
from errors import ApiError


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--login", required=True, help="Логин администратора")
    parser.add_argument("--name", required=True, help="Отображаемое имя")
    args = parser.parse_args()
    password = getpass("Пароль (от 10 до 256 символов): ")
    if password != getpass("Повторите пароль: "):
        parser.exit(1, "Пароли не совпадают\n")
    try:
        db.ensure()
        auth.create_admin(args.login, args.name, password)
    except ValidationError:
        parser.exit(1, "Проверьте длину полей: логин 1–64, имя 1–100, пароль 10–256 символов\n")
    except ApiError as exc:
        parser.exit(1, f"{exc.detail}\n")
    print("Учётная запись администратора создана")


if __name__ == "__main__":
    main()
