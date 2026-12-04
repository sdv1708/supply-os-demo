import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import date, timedelta
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TRANSFER_COLUMNS = '''id TEXT PRIMARY KEY, proposal_id TEXT UNIQUE REFERENCES proposals(id),
  po_line_id TEXT REFERENCES purchase_orders(id), sku TEXT NOT NULL, source TEXT NOT NULL REFERENCES warehouses(id),
  destination TEXT NOT NULL REFERENCES warehouses(id), quantity INTEGER NOT NULL CHECK (quantity > 0),
  ship_date TEXT NOT NULL, arrival_date TEXT NOT NULL, approved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  promotion_id TEXT UNIQUE REFERENCES promotion_scenarios(id),
  CHECK ((proposal_id IS NOT NULL AND po_line_id IS NOT NULL AND promotion_id IS NULL)
      OR (proposal_id IS NULL AND po_line_id IS NULL AND promotion_id IS NOT NULL))'''
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS plan (id INTEGER PRIMARY KEY CHECK (id = 1), version INTEGER NOT NULL,
  as_of TEXT NOT NULL, through TEXT NOT NULL, sku TEXT NOT NULL, item_name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS warehouses (id TEXT PRIMARY KEY, name TEXT NOT NULL, opening INTEGER NOT NULL, floor INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS demand (warehouse TEXT NOT NULL REFERENCES warehouses(id), day TEXT NOT NULL,
  quantity INTEGER NOT NULL, PRIMARY KEY (warehouse, day));
CREATE TABLE IF NOT EXISTS lanes (source TEXT NOT NULL REFERENCES warehouses(id), destination TEXT NOT NULL REFERENCES warehouses(id),
  lead_days INTEGER NOT NULL, unit_cents INTEGER NOT NULL, PRIMARY KEY (source, destination));
CREATE TABLE IF NOT EXISTS purchase_orders (id TEXT PRIMARY KEY, number TEXT NOT NULL, line TEXT NOT NULL, supplier TEXT NOT NULL,
  sku TEXT NOT NULL, warehouse TEXT NOT NULL REFERENCES warehouses(id), quantity INTEGER NOT NULL, eta TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS catalog (sku TEXT PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS catalog_aliases (sku TEXT NOT NULL REFERENCES catalog(sku), alias TEXT NOT NULL,
  PRIMARY KEY (sku, alias));
CREATE TABLE IF NOT EXISTS sku_stock (sku TEXT NOT NULL REFERENCES catalog(sku), warehouse TEXT NOT NULL REFERENCES warehouses(id),
  opening INTEGER NOT NULL, floor INTEGER NOT NULL, daily_demand INTEGER NOT NULL, PRIMARY KEY (sku, warehouse));
CREATE TABLE IF NOT EXISTS messages (id TEXT PRIMARY KEY, source_id TEXT NOT NULL UNIQUE, body TEXT NOT NULL,
  received_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS cases (id TEXT PRIMARY KEY, message_id TEXT NOT NULL UNIQUE REFERENCES messages(id),
  status TEXT NOT NULL, note TEXT, claim TEXT, trace TEXT NOT NULL DEFAULT '[]');
CREATE TABLE IF NOT EXISTS matches (id TEXT PRIMARY KEY, case_id TEXT NOT NULL UNIQUE REFERENCES cases(id), snapshot TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS scenarios (case_id TEXT PRIMARY KEY REFERENCES cases(id), result TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS proposals (id TEXT PRIMARY KEY, case_id TEXT NOT NULL UNIQUE REFERENCES cases(id),
  revision INTEGER NOT NULL, plan_version INTEGER NOT NULL, draft TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS transfers ({TRANSFER_COLUMNS});
CREATE TABLE IF NOT EXISTS dispatches (transfer_id TEXT PRIMARY KEY REFERENCES transfers(id),
  dispatched_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS supplier_mail (id TEXT PRIMARY KEY, sender TEXT NOT NULL, subject TEXT NOT NULL,
  body TEXT NOT NULL, received_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS case_mail_sources (case_id TEXT PRIMARY KEY REFERENCES cases(id),
  supplier_mail_id TEXT NOT NULL REFERENCES supplier_mail(id));
CREATE TABLE IF NOT EXISTS chat_threads (id TEXT PRIMARY KEY, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS chat_turns (id TEXT PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES chat_threads(id),
  message TEXT NOT NULL, reply TEXT, status TEXT NOT NULL, sources TEXT NOT NULL DEFAULT '[]',
  references_json TEXT NOT NULL DEFAULT '{{}}', activity TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE INDEX IF NOT EXISTS chat_turns_thread ON chat_turns(thread_id);
CREATE TABLE IF NOT EXISTS promotion_scenarios (id TEXT PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES chat_threads(id),
  turn_id TEXT NOT NULL REFERENCES chat_turns(id), snapshot_key TEXT NOT NULL, result TEXT NOT NULL,
  UNIQUE(turn_id, snapshot_key, result));
CREATE TABLE IF NOT EXISTS chat_actions (id TEXT PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES chat_threads(id),
  kind TEXT NOT NULL, action_key TEXT NOT NULL, payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', receipt TEXT,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE (thread_id, action_key));
CREATE TABLE IF NOT EXISTS supplier_outbox (id TEXT PRIMARY KEY, action_id TEXT NOT NULL UNIQUE REFERENCES chat_actions(id),
  message_id TEXT NOT NULL REFERENCES supplier_mail(id), recipient TEXT NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL,
  sent_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS llm_telemetry (id TEXT PRIMARY KEY, scope TEXT NOT NULL, ref_id TEXT, task TEXT NOT NULL,
  provider TEXT NOT NULL, model TEXT NOT NULL, latency_ms REAL NOT NULL, prompt_tokens INTEGER,
  completion_tokens INTEGER, total_tokens INTEGER, cost_usd REAL, outcome TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS operator_feedback (id TEXT PRIMARY KEY, ref_type TEXT NOT NULL, ref_id TEXT NOT NULL,
  verdict TEXT NOT NULL, reason TEXT, notes TEXT, payload TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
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
            migrate_transfers(db)
            db.execute('BEGIN IMMEDIATE')
            mailbox = json.loads((ROOT / 'fixtures' / 'mailbox.json').read_text(encoding='utf-8'))
            db.executemany('INSERT OR IGNORE INTO supplier_mail VALUES (:id, :sender, :subject, :body, :received_at)', mailbox)
            db.execute('''INSERT OR IGNORE INTO case_mail_sources SELECT cases.id, supplier_mail.id FROM cases
                       JOIN messages ON messages.id = cases.message_id JOIN supplier_mail ON supplier_mail.body = messages.body
                       WHERE messages.source_id LIKE 'chat:%' AND instr(messages.source_id, ':' || supplier_mail.id || ':v') > 0''')
            if db.execute('SELECT id FROM plan').fetchone():
                seed_catalog(db)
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
            seed_catalog(db)


def migrate_transfers(db):
    if any(row['name'] == 'promotion_id' for row in db.execute('PRAGMA table_info(transfers)')):
        return
    db.execute('PRAGMA foreign_keys = OFF')
    try:
        with db:
            db.execute('BEGIN IMMEDIATE')
            if any(row['name'] == 'promotion_id' for row in db.execute('PRAGMA table_info(transfers)')):
                return
            db.execute(f'CREATE TABLE transfers_new ({TRANSFER_COLUMNS})')
            columns = 'id, proposal_id, po_line_id, sku, source, destination, quantity, ship_date, arrival_date, approved_at'
            db.execute(f'INSERT INTO transfers_new ({columns}) SELECT {columns} FROM transfers')
            db.execute('DROP TABLE transfers')
            db.execute('ALTER TABLE transfers_new RENAME TO transfers')
            if db.execute('PRAGMA foreign_key_check').fetchone():
                raise RuntimeError('Transfer migration found an invalid workspace reference.')
    finally:
        db.execute('PRAGMA foreign_keys = ON')


def seed_catalog(db):
    values = json.loads((ROOT / 'fixtures' / 'catalog.json').read_text(encoding='utf-8'))
    for product in values:
        db.execute('INSERT OR IGNORE INTO catalog VALUES (:sku, :name)', product)
        db.executemany('INSERT OR IGNORE INTO catalog_aliases VALUES (?, ?)',
                       ((product['sku'], alias) for alias in product['aliases']))
        if 'purchase' not in product:
            continue
        db.executemany('INSERT OR IGNORE INTO sku_stock VALUES (:sku, :id, :opening, :floor, :daily_demand)',
                       ({**warehouse, 'sku': product['sku']} for warehouse in product['warehouses']))
        db.execute('''INSERT OR IGNORE INTO purchase_orders VALUES
                   (:id, :number, :line, :supplier, :sku, :warehouse, :quantity, :eta)''',
                   {**product['purchase'], 'sku': product['sku']})


def catalog_products(db, primary_sku):
    return [dict(row) for row in db.execute('SELECT * FROM catalog ORDER BY (sku = ?) DESC, name', (primary_sku,))]


def stock_locations(db, sku, primary_sku):
    if sku == primary_sku:
        return [dict(row) for row in db.execute('SELECT * FROM warehouses ORDER BY id')]
    return [dict(row) for row in db.execute('''SELECT warehouses.id, warehouses.name, sku_stock.opening, sku_stock.floor, sku_stock.daily_demand
                 FROM sku_stock JOIN warehouses ON warehouse = warehouses.id WHERE sku = ? ORDER BY warehouses.id''', (sku,))]


def planning_snapshot(db, sku):
    plan = dict(db.execute('SELECT version, as_of, through, sku, item_name FROM plan').fetchone())
    warehouses = stock_locations(db, sku, plan['sku'])
    demand = {}
    if sku == plan['sku']:
        for row in db.execute('SELECT * FROM demand ORDER BY day'):
            demand.setdefault(row['warehouse'], {})[row['day']] = row['quantity']
    else:
        product = db.execute('SELECT name FROM catalog WHERE sku = ?', (sku,)).fetchone()
        if not product:
            raise LookupError('Product was not found in the catalog.')
        plan.update(sku=sku, item_name=product['name'])
        first, last = (date.fromisoformat(plan[key]) for key in ('as_of', 'through'))
        for warehouse in warehouses:
            demand[warehouse['id']] = {(first + timedelta(days=offset)).isoformat(): warehouse['daily_demand']
                                       for offset in range((last - first).days + 1)}
    return {
        **plan, 'demand': demand, 'warehouses': warehouses,
        'transfers': [dict(row) for row in db.execute('SELECT * FROM transfers WHERE sku = ? ORDER BY ship_date, id', (sku,))],
    }


def snapshot_for(db, purchase):
    lane = db.execute('SELECT * FROM lanes WHERE destination = ?', (purchase['warehouse'],)).fetchone()
    return {**planning_snapshot(db, purchase['sku']), 'purchase_order': dict(purchase), 'lane': dict(lane) if lane else None}


def insert_transfer(db, draft, *, proposal_id=None, promotion_id=None):
    order_id = f'TO-{1001 + db.execute("SELECT COUNT(*) FROM transfers").fetchone()[0]}'
    db.execute('''INSERT INTO transfers (id, proposal_id, promotion_id, po_line_id, sku, source, destination, quantity, ship_date, arrival_date)
        VALUES (:id, :proposal_id, :promotion_id, :po_line_id, :sku, :source, :destination, :quantity, :ship_date, :arrival_date)''',
        {'po_line_id': None, **draft, 'id': order_id, 'proposal_id': proposal_id, 'promotion_id': promotion_id})
    db.execute('UPDATE plan SET version = version + 1 WHERE id = 1')
    return dict(db.execute('SELECT * FROM transfers WHERE id = ?', (order_id,)).fetchone())
