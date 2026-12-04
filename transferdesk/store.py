import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import date, timedelta
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCHEMA = """
CREATE TABLE IF NOT EXISTS plan (id INTEGER PRIMARY KEY CHECK (id = 1), version INTEGER NOT NULL,
  as_of TEXT NOT NULL, through TEXT NOT NULL, sku TEXT NOT NULL, item_name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS warehouses (id TEXT PRIMARY KEY, name TEXT NOT NULL, opening INTEGER NOT NULL, floor INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS demand (warehouse TEXT NOT NULL REFERENCES warehouses(id), day TEXT NOT NULL,
  quantity INTEGER NOT NULL, PRIMARY KEY (warehouse, day));
CREATE TABLE IF NOT EXISTS lanes (source TEXT NOT NULL REFERENCES warehouses(id), destination TEXT NOT NULL REFERENCES warehouses(id),
  lead_days INTEGER NOT NULL, unit_cents INTEGER NOT NULL, PRIMARY KEY (source, destination));
CREATE TABLE IF NOT EXISTS purchase_orders (id TEXT PRIMARY KEY, number TEXT NOT NULL, line TEXT NOT NULL, supplier TEXT NOT NULL,
  sku TEXT NOT NULL, warehouse TEXT NOT NULL REFERENCES warehouses(id), quantity INTEGER NOT NULL, eta TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS messages (id TEXT PRIMARY KEY, source_id TEXT NOT NULL UNIQUE, body TEXT NOT NULL,
  received_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS cases (id TEXT PRIMARY KEY, message_id TEXT NOT NULL UNIQUE REFERENCES messages(id),
  status TEXT NOT NULL, note TEXT, claim TEXT, trace TEXT NOT NULL DEFAULT '[]');
CREATE TABLE IF NOT EXISTS matches (id TEXT PRIMARY KEY, case_id TEXT NOT NULL UNIQUE REFERENCES cases(id), snapshot TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS scenarios (case_id TEXT PRIMARY KEY REFERENCES cases(id), result TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS proposals (id TEXT PRIMARY KEY, case_id TEXT NOT NULL UNIQUE REFERENCES cases(id),
  revision INTEGER NOT NULL, plan_version INTEGER NOT NULL, draft TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS transfers (id TEXT PRIMARY KEY, proposal_id TEXT NOT NULL UNIQUE REFERENCES proposals(id),
  po_line_id TEXT NOT NULL REFERENCES purchase_orders(id), sku TEXT NOT NULL, source TEXT NOT NULL REFERENCES warehouses(id),
  destination TEXT NOT NULL REFERENCES warehouses(id), quantity INTEGER NOT NULL CHECK (quantity > 0),
  ship_date TEXT NOT NULL, arrival_date TEXT NOT NULL, approved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
"""


class Store:
    def __init__(self, path):
        self.path = Path(path)

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA foreign_keys = ON')
            with db:
                yield db

    def setup(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute('PRAGMA journal_mode = WAL')
            db.executescript(SCHEMA)
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT id FROM plan').fetchone():
                return
            values = json.loads((ROOT / 'fixtures' / 'plan.json').read_text(encoding='utf-8'))
            db.execute('INSERT INTO plan VALUES (1, 1, ?, ?, ?, ?)', (
                values['as_of'], values['through'], values['item']['sku'], values['item']['name'],
            ))
            first, last = [date.fromisoformat(values[key]) for key in ('as_of', 'through')]
            for warehouse in values['warehouses']:
                db.execute('INSERT INTO warehouses VALUES (:id, :name, :opening, :floor)', warehouse)
                db.executemany('INSERT INTO demand VALUES (?, ?, ?)', (
                    (warehouse['id'], (first + timedelta(days=offset)).isoformat(), warehouse['daily_demand'])
                    for offset in range((last - first).days + 1)
                ))
            db.execute('INSERT INTO lanes VALUES (:source, :destination, :lead_days, :unit_cents)', values['lane'])
            db.executemany('INSERT INTO purchase_orders VALUES (:id, :number, :line, :supplier, :sku, :warehouse, :quantity, :eta)',
                           values['purchase_orders'])


def snapshot_for(db, purchase):
    plan = dict(db.execute('SELECT version, as_of, through, sku, item_name FROM plan').fetchone())
    demand = {}
    for row in db.execute('SELECT * FROM demand ORDER BY day'):
        demand.setdefault(row['warehouse'], {})[row['day']] = row['quantity']
    return {
        **plan, 'purchase_order': dict(purchase), 'demand': demand,
        'warehouses': [dict(row) for row in db.execute('SELECT * FROM warehouses ORDER BY id')],
        'lane': dict(db.execute('SELECT * FROM lanes WHERE destination = ?', (purchase['warehouse'],)).fetchone()),
        'transfers': [dict(row) for row in db.execute('SELECT * FROM transfers WHERE sku = ? ORDER BY ship_date, id', (purchase['sku'],))],
    }
