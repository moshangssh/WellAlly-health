"""化验派生库。建表和整批替换共用一个事务。"""
from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3

CONFIG = Path(__file__).resolve().parents[1] / 'lab_config.json'
SCHEMA_VERSION = 1
SCHEMA = """
CREATE TABLE IF NOT EXISTS lab_reports (
    report_id TEXT PRIMARY KEY NOT NULL, source_path TEXT NOT NULL UNIQUE,
    report_date TEXT NOT NULL, hospital TEXT, subtype TEXT, sample_time TEXT,
    exam_time TEXT, report_time TEXT, source_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lab_observations (
    report_id TEXT REFERENCES lab_reports ON DELETE CASCADE, item_index INTEGER,
    name TEXT NOT NULL, value TEXT, unit TEXT, min_ref TEXT, max_ref TEXT,
    is_abnormal INTEGER, comparator TEXT, qualitative_result TEXT,
    PRIMARY KEY(report_id, item_index)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS lab_standardized (
    report_id TEXT, item_index INTEGER, metric_key TEXT, standard_name TEXT,
    standard_value TEXT, standard_unit TEXT, min_ref TEXT, max_ref TEXT,
    loinc_code TEXT, ucum_unit TEXT, unit_kind TEXT NOT NULL,
    coding_status TEXT NOT NULL, reason TEXT, mapping_source TEXT, comparable INTEGER NOT NULL,
    PRIMARY KEY(report_id, item_index),
    FOREIGN KEY(report_id, item_index) REFERENCES lab_observations ON DELETE CASCADE
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS lab_sync_state (
    id INTEGER PRIMARY KEY CHECK(id=1), schema_version INTEGER NOT NULL,
    rules TEXT NOT NULL, versions TEXT NOT NULL, synced_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS lab_date ON lab_reports(report_date, report_id);
CREATE INDEX IF NOT EXISTS lab_history ON lab_standardized(metric_key, standard_unit, unit_kind, comparable, report_id);
CREATE INDEX IF NOT EXISTS lab_loinc ON lab_standardized(loinc_code);
CREATE INDEX IF NOT EXISTS lab_status ON lab_standardized(coding_status);
"""


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def sources(directory):
    return (str(p.relative_to(directory)) for p in sorted(directory.glob('*/*.json')))


@contextmanager
def connection(path, *, rebuild=False):
    if not rebuild and not path.is_file():
        raise FileNotFoundError(f'化验库不存在，请先同步 {path}')
    with closing(sqlite3.connect(path if rebuild else path.as_uri() + '?mode=ro', uri=not rebuild)) as db, db:
        db.row_factory = sqlite3.Row
        if rebuild:
            db.execute('PRAGMA foreign_keys=ON')
            db.executescript('BEGIN IMMEDIATE;\n' + SCHEMA)
        else:
            db.execute('BEGIN')
        state = db.execute('SELECT * FROM lab_sync_state').fetchone()
        if (state is None and not rebuild) or (state and state['schema_version'] != SCHEMA_VERSION):
            raise ValueError('化验库未同步或表结构版本不兼容')
        yield db, state
