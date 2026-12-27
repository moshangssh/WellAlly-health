"""离线同步全部化验。只写派生库，报告移除需逐个确认 ID。"""
import argparse
from datetime import date, datetime, timezone
import json
from pathlib import Path
import time

from lab_database import SCHEMA_VERSION, connection, read_json, sources
from lab_normalizer import LocalRules, Normalizer
from lab_query import report_snapshot, validate_abnormal_flags, verify_items


def changes(db, reports, directory, appointment, confirmed):
    old = {r['report_id']: r for r in db.execute('SELECT * FROM lab_reports')}
    paths = {doc['id']: path for path, doc in reports.items()}
    removed = old.keys() - paths.keys()
    if removed != set(confirmed):
        raise ValueError(f'待确认移除的报告 ID 与 --confirm-remove 不一致 {sorted(removed)}')
    moved = {old[k]['source_path']: paths[k] for k in paths.keys() & old.keys()
             if old[k]['source_path'] != paths[k]}
    if appointment:
        references = {r['report'] for r in appointment['comparison']}
        completed = {e['source_file'] for e in appointment.get('completion', {}).values()
                     if e and e['source'] == 'healthbase'}
        for path in [*moved, *(old[k]['source_path'] for k in removed)]:
            if path in references or str(Path(directory) / path) in completed:
                raise ValueError(f'请先核对复查引用和完成来源 {path} → {moved.get(path, "移除")}')
    return dict(added=sorted(paths.keys() - old.keys()), moved=moved, removed=sorted(removed),
                changed=[k for k, path in paths.items() if k in old and
                         reports[path] != json.loads(old[k]['source_json'])])


def insert_report(db, path, doc, normalizer):
    date.fromisoformat(doc['date'])
    exam = doc.get('exam_time')
    times = doc
    if isinstance(exam, dict):
        times, exam = exam, None
    db.execute('INSERT INTO lab_reports VALUES (?,?,?,?,?,?,?,?,?)', (
        doc['id'], path, doc['date'], doc.get('hospital'), doc.get('subtype'), times.get('sample_time'),
        exam, times.get('report_time'), json.dumps(doc, ensure_ascii=False)))
    for index, item in enumerate(doc['items']):
        result = normalizer.normalize(doc, item)
        db.execute('INSERT INTO lab_observations VALUES (?,?,?,?,?,?,?,?,?,?)', (
            doc['id'], index, item['name'], item.get('value'), item.get('unit'), item.get('min_ref'),
            item.get('max_ref'), item.get('is_abnormal'), result['comparator'], result['qualitative_result']))
        db.execute('''INSERT INTO lab_standardized VALUES (
            :report_id,:item_index,:metric_key,:standard_name,:standard_value,:standard_unit,
            :min_ref,:max_ref,:loinc_code,:ucum_unit,:unit_kind,:coding_status,:reason,:mapping_source,:comparable
        )''', dict(result, report_id=doc['id'], item_index=index))


def verify(db, reports):
    rows = db.execute('SELECT source_path,source_json,report_id,report_date FROM lab_reports')
    stored = {path: report_snapshot(path, doc, rid, day) for path, doc, rid, day in rows}
    count = db.execute('''SELECT count(*) FROM lab_observations
                          JOIN lab_standardized USING(report_id,item_index)''').fetchone()[0]
    if stored != reports or count != sum(len(r['items']) for r in reports.values()):
        raise ValueError('化验库快照或明细数量与档案不一致')
    return count


def source_changed(path, original):
    # Python 直接比较会把 true、1 和 1.0 视为相同。忽略 JSON 的键顺序和排版。
    return json.dumps(read_json(path), sort_keys=True) != json.dumps(original, sort_keys=True)


def verify_sources(config_path, rules, directory, reports):
    changed = set(sources(directory)) ^ reports.keys()
    if changed:
        raise ValueError(f'同步期间化验报告路径已变更 {sorted(changed)}')
    for path, doc in reports.items():
        if source_changed(directory / path, doc):
            raise ValueError(f'同步期间化验报告已变更 {path}')
    if source_changed(config_path, rules):
        raise ValueError(f'同步期间化验规则已变更 {config_path}')


def sync(config_path, appointment, confirmed=()):
    start = time.monotonic()
    phase = '化验同步在提交前失败'
    try:
        rules = read_json(config_path)
        directory = config_path.parent / rules['lab_dir']
        database = config_path.parent / rules['database']
        if not directory.is_dir():
            raise FileNotFoundError(directory)
        with connection(database, rebuild=True) as (db, state):
            reports = {p: read_json(directory / p) for p in sources(directory)}
            for path, doc in reports.items():
                validate_abnormal_flags(path, doc)
            diff = changes(db, reports, rules['lab_dir'], appointment, confirmed)
            normalizer = Normalizer(rules)
            db.execute('DELETE FROM lab_reports')
            for path, doc in reports.items():
                insert_report(db, path, doc, normalizer)
            verify(db, reports)
            verify_items(db, reports, LocalRules(rules))
            synced_at = datetime.now(timezone.utc).isoformat()
            db.execute('INSERT OR REPLACE INTO lab_sync_state VALUES(1,?,?,?,?)', (
                SCHEMA_VERSION, json.dumps(rules, ensure_ascii=False), json.dumps(normalizer.versions), synced_at))
            verify_sources(config_path, rules, directory, reports)
            phase = '化验同步退出写事务时失败，请核对提交状态'

        phase = '化验同步已提交，回读失败。请先只读核对当前状态，再确认剩余差异'
        with connection(database) as (db, state):
            versions = json.loads(state['versions'])
            if (state['synced_at'] != synced_at or json.loads(state['rules']) != rules
                    or versions != normalizer.versions):
                raise ValueError('化验同步状态已变更，本次结果无法核对')
            count = verify(db, reports)
            return dict(reports=len(reports), observations=count, versions=versions,
                        synced_at=state['synced_at'], seconds=round(time.monotonic() - start, 3), **diff)
    except (Exception, KeyboardInterrupt) as error:
        error.add_note(phase)
        raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace-config', type=Path, required=True)
    parser.add_argument('--confirm-remove', action='append', default=[], metavar='REPORT_ID')
    args = parser.parse_args()
    workspace = read_json(args.workspace_config)
    settings = workspace['healthbase']
    path = args.workspace_config.resolve().parent / settings['project_path'] / settings['lab_config_file']
    print(json.dumps(sync(path, workspace['checkup_reminders']['appointment'], args.confirm_remove),
                     ensure_ascii=False, indent=2))
