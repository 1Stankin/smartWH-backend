import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError

import db


class CatalogAndQuantityTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(db, 'DB_PATH', Path(directory) / 'warehouse.db'))
        db.ensure()
        import main
        self.api = main

    def search(self, name):
        return self.api.products(q=name, in_stock=None, limit=100, offset=0)['products']

    def test_quantity_models_require_json_integers(self):
        for value in (True, False, '1', 1.0, 1.5, 0, -1, 100001):
            with self.subTest(value=value):
                with self.assertRaises(ValidationError):
                    self.api.TaskIn(type='place', to_address='A-1-1', sku='SKU-0001', qty=value)
                with self.assertRaises(ValidationError):
                    self.api.ConfirmIn(actual_qty=value)
        self.assertEqual(self.api.ConfirmIn(actual_qty=1).actual_qty, 1)

    def test_label_name_survives_export_import_and_reset(self):
        original = 'Сок яблочный 500 г'
        self.assertIn('SKU-0009', [p['sku'] for p in self.search(original.upper())])
        row = self.search('SKU-0009')[0]
        self.assertEqual((row['name'], row['source_name']), ('Сок яблочный 500 мл', original))
        dataset = json.loads(self.api.export_dataset().body)
        for product in dataset['products']:
            if product['sku'] == 'SKU-0009':
                product.update(name='Лимонад', source_name='Новая этикетка')
        self.api._import_dataset(json.dumps(dataset).encode(), 'application/json')
        db.reset_data()
        self.assertIn('SKU-0009', [p['sku'] for p in self.search('Новая этикетка')])
        self.assertNotIn('SKU-0009', [p['sku'] for p in self.search(original)])

    def test_v7_upgrade_preserves_tasks_and_matches_label_to_exact_product(self):
        with patch.object(db, "DB_PATH", db.DB_PATH.with_name("v7.db")):
            with closing(db.connect()) as con:
                con.executescript(db.SCHEMA)
                con.executescript(db.ACCOUNT_SCHEMA)
                con.execute("ALTER TABLE tasks ADD COLUMN confirmed_plan_qty INTEGER")
                con.execute("PRAGMA user_version = 7")
                for product in db._bundled_seed()["products"]:
                    barcode = "other" if product["sku"] == "SKU-0017" else product["barcode"]
                    con.execute("INSERT INTO products(sku,name,barcode) VALUES (?,?,?)",
                                (product["sku"], product["name"], barcode))
                con.execute("""INSERT INTO tasks(type, product_id, to_address, qty, created_at)
                               SELECT 'place', id, 'A-1-1', 2, '2026-01-01' FROM products WHERE sku='SKU-0009'""")
            db.ensure()
            task = self.api.get_task(1)
            self.assertEqual((task["sku"], task["qty"], task["to_address"]), ("SKU-0009", 2, "A-1-1"))
            self.assertEqual(self.search("SKU-0009")[0]["source_name"], "Сок яблочный 500 г")
            self.assertIsNone(self.search("SKU-0017")[0]["source_name"])
