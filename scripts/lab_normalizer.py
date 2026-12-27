"""查询与同步共用本地规则，仅同步时生成离线编码候选。"""
import re
from decimal import Context, Decimal


class Mirobody:
    def __init__(self, engine):
        import mirobody
        import numpy

        self.versions = {"mirobody": mirobody.__version__, "numpy": numpy.__version__,
                         "loinc": mirobody.BUNDLE_VERSION}
        if self.versions != engine["versions"]:
            raise ValueError(f"离线引擎或 LOINC 词库版本不符，请核对安装与规则：{self.versions}")
        mirobody.get_resolver()

    def candidate(self, name, text, unit, panel):
        from mirobody import resolve_reading
        from mirobody.standardize import code, name_key, parse_value, unit_key

        hit = resolve_reading(name, text, unit)
        parsed = parse_value(text, unit)
        key = name_key(name)
        result = code(name, name_key=key, local_key=f"{key}|{parsed.unit_ucum or unit_key(unit)}",
                      value_kind=parsed.value_kind, value_text=text, unit_text=unit,
                      unit_ucum=parsed.unit_ucum, value_num=parsed.value_num, panel_text=panel)
        reason = [result.rule, result.reason, hit.canonical, hit.rejected_reason]
        if result.code and result.code != hit.loinc:
            reason.append(f"编码判定 {result.code} {result.display}")
        return hit.loinc or None, parsed.unit_ucum or None, result.outcome, " · ".join(filter(None, reason))


NUMBER = re.compile(r"(<=|>=|[<>≤≥])?\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)")


def value_text(item):
    value = item.get("value")
    return "" if value is None else str(value).strip()


def convert_value(value, factor):
    if value is None:
        return None
    number = Decimal(str(value))
    # 乘积的有效位数至多为两因子位数之和，换算不受调用方精度影响。
    precision = len(number.as_tuple().digits) + len(factor.as_tuple().digits)
    return format(Context(prec=precision).multiply(number, factor), "f")


class LocalRules:
    def __init__(self, config):
        self.config = config
        self.excluded = {(row["report_id"], row["name"], row["value"]): row["reason"]
                         for row in config["exclusions"]}

    def fields(self, report, item):
        cfg = self.config
        raw_name = item["name"]
        name = cfg["aliases"].get(raw_name, raw_name)
        metric = cfg["metrics"].get(name)
        text = value_text(item)
        raw_unit = item.get("unit")
        reason = ""

        # Mirobody 的数值为 float。用原字符串保留精度，含比较符时只记录边界。
        match = NUMBER.fullmatch(text)
        comparator, value = match.groups() if match else (None, None)
        qualitative = item.get("qualitative_result")
        if not match and text and qualitative is None:
            qualitative = text
        low, high = item.get("min_ref"), item.get("max_ref")
        unit = cfg["unit_aliases"].get(raw_unit, raw_unit) or None
        conversion = cfg["conversions"].get(name, {}).get(unit)
        if conversion:
            factor = Decimal(conversion["factor"])
            value, low, high = (convert_value(x, factor) for x in (value, low, high))
            reason += f" · {unit} × {factor} → {conversion['to']}"
            unit = conversion["to"]
        if metric and unit in metric["units"]:
            kind = "known"
        elif metric and unit is None and name in cfg["dimensionless"]:
            kind = "dimensionless"
        else:
            kind = "unknown"
        exclusion = self.excluded.get((report["id"], raw_name, item.get("value")))
        if exclusion:
            reason += f" · {exclusion}"
        return {
            "metric_key": metric["key"] if metric else f"unmapped:{raw_name}",
            "standard_name": name, "standard_value": value, "standard_unit": unit,
            "min_ref": low, "max_ref": high, "comparator": comparator, "qualitative_result": qualitative,
            "reason": reason,
            "mapping_source": ("alias" if raw_name != name else "local") if metric else "unmapped",
            "unit_kind": kind,
            "comparable": value is not None and comparator is None and kind != "unknown" and exclusion is None,
        }


class Normalizer(LocalRules):
    def __init__(self, config):
        super().__init__(config)
        self.engine = Mirobody(config["engine"])
        self.versions = self.engine.versions

    def normalize(self, report, item):
        result = self.fields(report, item)
        candidate, ucum, status, reason = self.engine.candidate(
            item["name"], value_text(item), item.get("unit") or "", report.get("subtype") or "")
        review = self.config["candidate_review"].get(result["standard_name"], {}).get(candidate)
        if review:
            reason += f" · 待核对：{review}"
        result.update(loinc_code=candidate, ucum_unit=ucum, coding_status=status, reason=reason + result["reason"])
        return result
