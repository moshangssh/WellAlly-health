"""只读查询化验原报告、全部明细或每日可比趋势。"""
import argparse
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from itertools import groupby
import json
from pathlib import Path

from lab_database import CONFIG, connection, read_json, sources
from lab_normalizer import LocalRules


@contextmanager
def open_labs(config_path=CONFIG):
    rules = read_json(config_path)
    with connection(config_path.parent / rules['database']) as (db, state):
        yield Labs(db, state, rules, config_path.parent)


def validate_abnormal_flags(path, doc):
    for index, item in enumerate(doc['items']):
        flag = item.get('is_abnormal')
        if flag is not None and type(flag) is not bool:
            raise ValueError(f'{path} items[{index}] is_abnormal 只允许布尔值或 null')


def report_snapshot(path, source_json, report_id, report_date):
    doc = json.loads(source_json)
    if doc['id'] != report_id:
        raise ValueError(f'{path} lab_reports report_id 与快照不符')
    if doc['date'] != report_date:
        raise ValueError(f'{path} lab_reports report_date 与快照不符')
    validate_abnormal_flags(path, doc)
    return doc


def verify_items(db, reports, local, *, absent=(), chunk_size=None):
    """在调用方的事务内，用原件和本地规则逐项核对两张明细表。"""
    paths = {doc['id']: path for path, doc in reports.items()}
    if chunk_size is None:
        queries = [('', ())]
    else:
        ids = sorted(paths)
        queries = [
            (' WHERE report_id IN (' + ','.join('?' for _ in chunk) + ')', chunk)
            for chunk in (ids[i:i + chunk_size] for i in range(0, len(ids), chunk_size))
        ]

    observations, standardized = {}, {}
    for doc in reports.values():
        for n, item in enumerate(doc['items']):
            key = doc['id'], n
            fields = local.fields(doc, item)
            observations[key] = dict(item, comparator=fields['comparator'],
                                     qualitative_result=fields['qualitative_result'])
            standardized[key] = fields

    for table, expected, columns in (
        ('lab_observations', observations, ('name', 'value', 'unit', 'min_ref', 'max_ref',
                                            'is_abnormal', 'comparator', 'qualitative_result')),
        ('lab_standardized', standardized, ('metric_key', 'standard_value', 'standard_unit', 'unit_kind',
                                            'comparable', 'min_ref', 'max_ref')),
    ):
        sql = f"SELECT report_id,item_index,{','.join(columns)} FROM {table}"
        for where, args in queries:
            for row in db.execute(sql + where, args):
                rid, n = row['report_id'], row['item_index']
                if rid in absent:
                    continue
                location = f'{paths.get(rid, rid)} items[{n}] {table}'
                if type(n) is not int or (rid, n) not in expected:
                    raise ValueError(f'{location} 项目多余或序号无效')
                item = expected.pop((rid, n))
                for field in columns:
                    value = item.get(field)
                    if value is not None and field not in ('is_abnormal', 'comparable'):
                        value = str(value)
                    if row[field] != value:
                        raise ValueError(f'{location} {field} 与原报告或规则不符')
        if expected:
            rid, n = min(expected)
            raise ValueError(f'{paths[rid]} items[{n}] {table} 缺失')


class Labs:
    VERIFY_CHUNK_SIZE = 500

    def __init__(self, db, state, rules, root):
        self.db = db
        self.state = state
        self.rules = rules
        self.root = root
        self.metric_keys = {m['key'].lower(): m['key'] for m in rules['metrics'].values() if m['key'].isascii()}
        self.local = LocalRules(rules)
        self.exclusions = self.local.excluded
        self.directory = root / rules['lab_dir']
        self.files = {}
        self.checked = {}

    def source(self, path):
        if path not in self.files:
            self.files[path] = read_json(self.directory / path)
        return self.files[path]

    def _check_report(self, path, row):
        if row is None:
            raise ValueError(f'化验报告尚未同步 {path}')
        doc = report_snapshot(path, row['source_json'], row['report_id'], row['report_date'])
        source = self.source(path)
        validate_abnormal_flags(path, source)
        if source != doc:
            raise ValueError(f'化验报告已变更，请重新同步 {path}')
        self.checked[path] = doc
        return doc

    def report(self, path):
        if path not in self.checked:
            row = self.db.execute('SELECT * FROM lab_reports WHERE source_path=?', (path,)).fetchone()
            self._check_report(path, row)
        return self.checked[path]

    def _verify_items(self, windowed, absent):
        verify_items(self.db, self.checked, self.local, absent=absent,
                     chunk_size=self.VERIFY_CHUNK_SIZE if windowed else None)

    def comparison(self, references):
        results = []
        for ref in references:
            path = ref['report']
            doc = self.report(path)
            item = next((i for i in doc['items'] if i['name'] == ref['item']), None)
            if item is None:
                raise ValueError(f"指定报告 {path} 找不到项目 {ref['item']}")
            results.append(dict(report=path, source_path=str(Path(self.rules['lab_dir']) / path),
                                date=doc['date'], item=item))
        return results

    def verify(self, today=None, settings=None):
        return self._verify(today, settings, {})

    def _verify(self, today, settings, references):
        if self.rules != json.loads(self.state['rules']):
            raise ValueError('化验规则已变更，请重新同步')
        self.files.clear()
        self.checked.clear()
        actual = {p: date.fromisoformat(self.source(p)['date']) for p in sources(self.directory)}
        reports = {r['source_path']: r for r in self.db.execute('SELECT * FROM lab_reports')}
        stored = {p: date.fromisoformat(r['report_date']) for p, r in reports.items()}
        window = None
        if today is None:
            paths = actual.keys() | stored.keys()
        else:
            # 以两边各自的最新检查日划窗，保留跨窗口移动的来源。
            paths = set()
            for dates in (stored, actual):
                latest = max((d for d in dates.values() if d <= today), default=None)
                if latest is not None:
                    first = latest - timedelta(days=settings['lab_compare_days'])
                    paths.update(p for p, d in dates.items() if first <= d <= latest)
                    if (today - latest).days <= settings['lab_lookback_days']:
                        window = first.isoformat(), latest.isoformat()
        absent = set()
        for path in sorted(paths):
            if path not in actual and path in references:
                row = reports[path]
                if (row['report_id'], row['report_date']) != references[path]:
                    raise ValueError(f'{path} 文件缺失且索引与快照身份或日期不符，无法确定排名')
                absent.add(row['report_id'])
                continue
            self._check_report(path, reports.get(path))
        self._verify_items(today is not None, absent)
        return window

    def _keys(self, metric):
        name = self.rules['aliases'].get(metric, metric)
        if name in self.rules['metrics']:
            key = self.rules['metrics'][name]['key']
        elif metric.isascii() and metric.lower() in self.metric_keys:
            key = self.metric_keys[metric.lower()]
        else:
            key = metric
        return key, 'unmapped:' + metric

    def _rows(self, *, keys=None, window=None, exact=False):
        sql = '''SELECT r.report_date AS date, r.source_path, s.*, o.name, o.value, o.unit,
                        o.min_ref AS raw_min, o.max_ref AS raw_max, o.is_abnormal,
                        o.comparator, o.qualitative_result
                 FROM lab_standardized s JOIN lab_reports r USING(report_id)
                 JOIN lab_observations o USING(report_id,item_index) WHERE 1'''
        args = []
        if keys is not None:
            sql += ' AND s.metric_key IN (' + ','.join('?' for _ in keys) + ')'
            args.extend(keys)
        if window:
            sql += ' AND r.report_date BETWEEN ? AND ?'
            args.extend(window)
        if exact:
            sql += ' AND s.comparable=1 AND o.comparator IS NULL'
        order = {'source_path': 'r.source_path', 'item_index': 's.item_index'}
        sql += ' ORDER BY r.report_date,' + ','.join(order[k] for k in self.rules['same_day'])
        return self.db.execute(sql, args)

    def history(self, metric=None, *, details=False):
        self.verify()
        rows = self._rows(keys=self._keys(metric) if metric is not None else None, exact=not details)
        return [dict(r, comparable=bool(r['comparable'])) for r in (rows if details else daily_points(rows))]

    def query(self, metrics):
        """一次只读事务内关联明细、原项、采样依据和每日可比点。"""
        self.verify()
        return self._collect(metrics)

    def _collect(self, metrics, selected=None):
        candidates = {metric: self._keys(metric) for metric in metrics}
        keys = {key for pair in candidates.values() for key in pair}
        known = {m['key'] for m in self.rules['metrics'].values()}
        details, reports = [], {}
        if selected is not None:
            reports = {path: self.checked[path] for path in selected if path in self.checked}
        for row in self._rows(keys=keys):
            path = row['source_path']
            if path not in self.checked:
                continue
            known.add(row['metric_key'])
            if selected is not None and path not in reports:
                continue
            doc = reports[path] = self.checked[path]
            item = doc['items'][row['item_index']]
            exclusion = self.exclusions.get((doc['id'], item['name'], item.get('value')))
            missing = all(v is None or not str(v).strip() for v in (item.get('value'), row['qualitative_result']))
            details.append(dict(row, comparable=bool(row['comparable']), item=item,
                                exclusion=exclusion, missing=missing))
        history = list(daily_points(r for r in details if r['comparable'] and r['comparator'] is None))
        for path, doc in reports.items():
            source = read_json(self.directory / path)
            validate_abnormal_flags(path, source)
            if source != doc:
                raise ValueError(f'查询期间报告已变更 {path}')
        matches = {metric: [key for key in pair if key in known] for metric, pair in candidates.items()}
        return dict(details=details, history=history, reports=reports, matches=matches)

    def recent(self, metrics, settings, *, limit=None, by_exam=False, start=None, end=None):
        """按原报告日期选份或选次。日期范围为 ISO 日期闭区间，缺失引用仍占位。"""
        index = self.root / settings['index_file']
        data = self.root / settings['data_dir']
        def candidates():
            return [r for r in read_json(index)['records'] if r['type'] == '生化检查']

        entries = candidates()
        directory = self.directory.resolve()
        references = {}
        for entry in entries:
            path = (data / entry['file_path']).resolve()
            if not path.is_relative_to(directory):
                raise ValueError(f'索引路径超出化验目录，身份不明 {path}')
            source = path.relative_to(directory).as_posix()
            if source in references:
                raise ValueError(f'{source} 索引路径重复，身份不明')
            references[source] = entry['id'], entry.get('date')
        self._verify(None, None, references)
        paths = {doc['id']: path for path, doc in self.checked.items()}
        seen, rows = set(), []
        for source, (rid, index_date) in references.items():
            doc = self.checked.get(source)
            if (not rid or rid in seen or paths.get(rid, source) != source
                    or doc is not None and doc['id'] != rid):
                raise ValueError(f'{source} 与索引 ID {rid} 身份不符，无法确定排名')
            seen.add(rid)
            if doc is None and (directory / source).exists():
                raise ValueError(f'化验报告尚未同步 {source}')
            day = doc['date'] if doc else index_date
            try:
                if date.fromisoformat(day).isoformat() != day:
                    raise ValueError
            except (TypeError, ValueError) as error:
                raise ValueError(f'{source} 日期无法核实，无法确定排名') from error
            if (start and day < start) or (end and day > end):
                continue
            rows.append(dict(id=rid, source_path=source, date=day, index_date=index_date,
                             missing=doc is None))
        selection = []
        rows.sort(key=lambda r: r['date'], reverse=True)
        for day, same_day in groupby(rows, key=lambda r: r['date']):
            if limit is not None and len(selection) >= limit:
                break
            group_rows = list(same_day)
            split_day = limit is not None and len(selection) + len(group_rows) > limit
            if len(group_rows) > 1 and (by_exam or split_day):
                groups = self._samples(day, group_rows)
            else:
                groups = [[row] for row in group_rows]
            for group in groups:
                if limit is not None and len(selection) == limit:
                    break
                if by_exam:
                    selection.append(group)
                elif limit is not None and len(selection) + len(group) > limit:
                    raise ValueError(f'{day} 同日同次多份，无法确定截取顺序')
                else:
                    selection.extend([row] for row in group)
        selected = [r['source_path'] for group in selection for r in group]
        result = self._collect(metrics, selected)
        if candidates() != entries:
            raise ValueError('查询期间化验索引发生变更，无法确定所选范围的排名')
        return dict(result, selection=selection)

    def _samples(self, day, rows):
        samples = {}
        for row in rows:
            doc = self.checked.get(row['source_path'], {})
            exam = doc.get('exam_time')
            sample = doc.get('sample_time') or (exam.get('sample_time') if isinstance(exam, dict) else None)
            if not isinstance(sample, str) or ':' not in sample:
                raise ValueError(f'{day} 同日采样依据不足，需核对检查编号或原报告')
            try:
                if sample[4:5] == '-':
                    stamp = datetime.fromisoformat(sample)
                    if stamp.date().isoformat() != day:
                        raise ValueError
                    clock = stamp.time()
                else:
                    clock = time.fromisoformat(sample)
            except ValueError as error:
                raise ValueError(f'{day} 同日采样时间无法核实 {sample}') from error
            samples.setdefault(clock, []).append(row)
        return [samples[t] for t in sorted(samples, reverse=True)]

    def daily(self, today, settings):
        window = self.verify(today, settings)
        if not window:
            return None
        latest = window[1]
        rows = list(self._rows(window=window))
        histories = {}
        for r in daily_points(r for r in rows if r['comparable'] and not r['comparator']):
            histories.setdefault(group(r), []).append(dict(date=r['date'], value=r['standard_value'],
                                                           unit=r['standard_unit']))
        items = []
        for r in daily_points(r for r in rows if r['date'] == latest and r['is_abnormal']):
            history = histories.get(group(r), []) if r['unit_kind'] != 'unknown' else []
            items.append(dict(name=r['name'], value=r['value'], unit=r['unit'], min_ref=r['raw_min'],
                              max_ref=r['raw_max'], history=history[-settings['lab_history_points']:]))
        return dict(date=latest, items=items[:settings['lab_items_limit']])


def group(row):
    return row['metric_key'], row['standard_unit']


def daily_points(rows):
    seen = set()
    for row in rows:
        key = row['date'], group(row)
        if key not in seen:
            seen.add(key)
            yield row


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=CONFIG)
    query = parser.add_mutually_exclusive_group(required=True)
    query.add_argument('--report', help='相对化验目录的原报告路径')
    query.add_argument('--history', help='本地指标标识或已配置的中文名')
    query.add_argument('--details', help='同一指标全部记录，含同日冲突及不可比项')
    args = parser.parse_args()
    with open_labs(args.config.resolve()) as labs:
        result = labs.report(args.report) if args.report else labs.history(
            args.history or args.details, details=args.details is not None)
        print(json.dumps(result, ensure_ascii=False, indent=2))
