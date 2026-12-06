"""Запуск отдельного склада для репетиции или защиты."""
import argparse
import os
from pathlib import Path
from tempfile import TemporaryDirectory

import uvicorn


def main() -> None:
    parser = argparse.ArgumentParser(description="Запустить новый демонстрационный склад с пустыми A-1-1 и A-1-2.")
    parser.add_argument("--host", default="127.0.0.1", help="Адрес прослушивания. Для телефона по Wi-Fi укажите 0.0.0.0.")
    parser.add_argument("--port", type=int, default=8010, help="Порт демонстрационного API (по умолчанию 8010).")
    args = parser.parse_args()
    with TemporaryDirectory(prefix="smartwh-demo-") as directory:
        os.environ["WMS_DB"] = str(Path(directory) / "warehouse.db")
        print(f"Демонстрационная база на время запуска: {os.environ['WMS_DB']}", flush=True)
        uvicorn.run("main:app", host=args.host, port=args.port)


if __name__ == "__main__":
    main()
