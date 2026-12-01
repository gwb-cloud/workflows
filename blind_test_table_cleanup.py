# -*- coding: utf-8 -*-
"""
月度验收表双向对账脚本（手动触发）
盲测用例库增删用例之后，当月验收表不会自动跟着变，这个脚本把两张表对齐：
1. 删除：验收表里用例库已经没有的记录（不管有没有填过验收结果，一律删）
2. 补充：用例库有、验收表缺的用例，新增到验收表，验收人按当前分配条数最少的人补齐

判断规则：**按用例 ID 对账**——用例库的「主键」↔ 验收表的「目标」。
同一个 ID 在验收表有多条时，优先保留已填验收结果/已打抽检标记的，删没动过的。

⚠️ 2026-12-01 之前是按「目标」**文本**对账的，但 2026-11-09 起验收表的「目标」存的是
   用例 ID、描述挪到了「目标描述」，用例库的「目标」还是描述——两边的键永远对不上，
   每行都会被判成「要删」+「要加」。没闯祸是因为 MAX_DELETE=200 安全阀先把它拦住了，
   但从 11-09 起这个脚本实际上一直不能用。
   老格式的行（「目标」里还是描述，M11 有 3 条）按描述兜底匹配到 ID。

默认只打印对账结果，不改表（DRY RUN）。确认无误后再传 CONFIRM_DELETE=yes 真正执行。

需要 GitHub Actions Secrets：
- FEISHU_APP_ID_CLI / FEISHU_APP_SECRET_CLI（应用需是用例库和当月 Base 的协作者）
"""

import os
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone, timedelta

from blind_test_registry import LIB_BASE, LIB_TABLE, OPEN_API, api, api_ok, month_table

BEIJING_TZ = timezone(timedelta(hours=8))

FEISHU_APP_ID = os.environ["FEISHU_APP_ID_CLI"]
FEISHU_APP_SECRET = os.environ["FEISHU_APP_SECRET_CLI"]

# 用例库的列
SRC_ID = "主键"
SRC_DESC = "目标"
SRC_MODULE = "二级模块"

# 验收表的列（匹配时去空白，表里写成「iPhone 验收结果」也认）
FIELD_TARGET = "目标"          # 存用例 ID
FIELD_DESC = "目标描述"
FIELD_MODULE = "二级模块"
FIELD_OWNER = "验收人"
FIELD_IPHONE_RESULT = "iPhone验收结果"
FIELD_MAC_RESULT = "Mac验收结果"
FIELD_TAG = "本次抽检版本号"

# 新增用例时从用例库带过来的「事实判断」，跟月初建表同一套白名单。
# 不在 monthly_blind_test_setup 里 import：那个文件导入时会读一堆别的环境变量。
# ⚠️ 两边要一起改。
CARRY_SELECT = {"Mac是否通过": FIELD_MAC_RESULT, "iPhone是否通过": FIELD_IPHONE_RESULT}
CARRY_VALUE_MAP = {"不涉及或无此需求": "不涉及或无此需求", "免验收": "免验收"}

# 手动触发时的输入
TABLE_NAME = os.environ.get("TARGET_TABLE_NAME", "").strip()   # M12验收表 / 2026-12，留空=当月
CONFIRM_DELETE = os.environ.get("CONFIRM_DELETE", "").strip().lower() == "yes"
# 安全阀：一次最多删这么多条，超过就中止（防止源表读取异常导致误删一大片）
MAX_DELETE = int(os.environ.get("MAX_DELETE") or "200")
MAX_CREATE = int(os.environ.get("MAX_CREATE") or "200")


def get_tenant_token():
    d = api("POST", f"{OPEN_API}/auth/v3/tenant_access_token/internal",
            body={"app_id": FEISHU_APP_ID, "app_secret": FEISHU_APP_SECRET})
    if d.get("code") != 0:
        raise RuntimeError(f"获取 token 失败（检查 FEISHU_APP_ID_CLI / FEISHU_APP_SECRET_CLI）：{d}")
    return d["tenant_access_token"]


def get_all_records(token, app_token, table_id):
    url = f"{OPEN_API}/bitable/v1/apps/{app_token}/tables/{table_id}/records"
    records, page_token = [], None
    while True:
        params = {"page_size": 500}
        if page_token:
            params["page_token"] = page_token
        data = api_ok("GET", url, token, "拉取记录", params=params)
        records.extend(data.get("items") or [])
        if not data.get("has_more"):
            return records
        page_token = data.get("page_token")


def get_fields(token, app_token, table_id):
    url = f"{OPEN_API}/bitable/v1/apps/{app_token}/tables/{table_id}/fields"
    items, page_token = [], None
    while True:
        params = {"page_size": 100}
        if page_token:
            params["page_token"] = page_token
        data = api_ok("GET", url, token, "拉取字段", params=params)
        items.extend(data.get("items") or [])
        if not data.get("has_more"):
            return items
        page_token = data.get("page_token")


def batch_delete(token, app_token, table_id, record_ids, chunk_size=450):
    url = f"{OPEN_API}/bitable/v1/apps/{app_token}/tables/{table_id}/records/batch_delete"
    done = 0
    for i in range(0, len(record_ids), chunk_size):
        chunk = record_ids[i:i + chunk_size]
        api_ok("POST", url, token, f"批量删除（第{i}条起）", body={"records": chunk}, timeout=60)
        done += len(chunk)
    return done


def batch_create(token, app_token, table_id, rows, chunk_size=450):
    url = f"{OPEN_API}/bitable/v1/apps/{app_token}/tables/{table_id}/records/batch_create"
    done = 0
    for i in range(0, len(rows), chunk_size):
        chunk = rows[i:i + chunk_size]
        api_ok("POST", url, token, f"批量新增（第{i}条起）",
               body={"records": [{"fields": r} for r in chunk]}, timeout=60)
        done += len(chunk)
    return done


def norm(name):
    return "".join(name.split())


def get_text_value(fields, field_name):
    value = fields.get(field_name)
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, dict):
        return value.get("text", "")
    if isinstance(value, list) and value:
        return "".join(v.get("text", "") if isinstance(v, dict) else str(v) for v in value)
    return ""


def get_select_value(fields, field_name):
    """str / dict / list 三种都认。原来漏了 list，会静默返回空串（这是第三份踩中的复制版本）。"""
    value = fields.get(field_name)
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return value.get("text", "")
    if isinstance(value, list) and value:
        first = value[0]
        return first.get("text", "") if isinstance(first, dict) else str(first)
    return ""


def get_person_value(fields, field_name):
    """人员字段的原始值，用于原样写回新记录"""
    value = fields.get(field_name)
    return value if isinstance(value, list) and value else None


def get_person_name(fields, field_name):
    value = fields.get(field_name)
    if isinstance(value, list) and value and isinstance(value[0], dict):
        return value[0].get("name", "")
    return ""


def clean(s):
    return s.replace("　", " ").strip()


def resolve_table(token, now):
    """TARGET_TABLE_NAME 可以填「M12验收表」「M12盲测验收表」「2026-12」或留空。"""
    if not TABLE_NAME:
        return month_table(token, now.year, now.month), f"{now:%Y-%m}"
    m = re.fullmatch(r"(\d{4})-(\d{1,2})", TABLE_NAME)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
        return month_table(token, y, mo), f"{y}-{mo:02d}"
    m = re.fullmatch(r"M(\d{1,2})(?:盲测)?验收表", TABLE_NAME)
    if m:
        mo = int(m.group(1))
        # 月份比现在大说明是去年的（12 月里查 M1 不该是明年）
        y = now.year if mo <= now.month else now.year - 1
        return month_table(token, y, mo), f"{y}-{mo:02d}"
    raise RuntimeError(f"table_name 看不懂：「{TABLE_NAME}」，填 M12验收表 或 2026-12")


def main():
    token = get_tenant_token()
    now = datetime.now(BEIJING_TZ)

    (base, table_id), label = resolve_table(token, now)
    if not table_id:
        raise RuntimeError(f"没找到 {label} 的验收表：索引表里没登记，老 Base 里也没有")
    print(f"目标表：{label}（base {base} / table {table_id}）")

    # 列名以表里的为准（可能带空格）
    real = {norm(f["field_name"]): f["field_name"] for f in get_fields(token, base, table_id)}
    col = lambda n: real.get(norm(n), n)
    missing_cols = [n for n in (FIELD_TARGET, FIELD_OWNER) if norm(n) not in real]
    if missing_cols:
        raise RuntimeError(f"验收表缺列 {missing_cols}，现有列：{sorted(real.values())}")

    source_records = get_all_records(token, LIB_BASE, LIB_TABLE)
    target_records = get_all_records(token, base, table_id)
    print(f"用例库 {len(source_records)} 条，{label} 验收表 {len(target_records)} 条，"
          f"差 {len(target_records) - len(source_records)} 条")

    # ===== 用例库：按 ID 建索引；描述 → ID 用来兜底老格式的行 =====
    source_by_id = defaultdict(list)
    desc_to_id = {}
    no_id = []
    for r in source_records:
        cid = clean(get_text_value(r["fields"], SRC_ID))
        if not cid:
            no_id.append(clean(get_text_value(r["fields"], SRC_DESC))[:40])
            continue
        source_by_id[cid].append(r)
        desc_to_id.setdefault(clean(get_text_value(r["fields"], SRC_DESC)), cid)
    if no_id:
        # 没 ID 的用例没法对账；直接停，不然它们会被判成「验收表缺、要新增」然后写出断链的行
        raise RuntimeError(f"用例库有 {len(no_id)} 条没有「{SRC_ID}」，先补齐再跑。样例：{no_id[:5]}")

    def has_data(fields):
        """这条记录有没有人动过：填了任一端验收结果，或被打过抽检标记"""
        for c in (FIELD_IPHONE_RESULT, FIELD_MAC_RESULT):
            if get_select_value(fields, col(c)).strip() not in ("", "待验收"):
                return True
        return bool(fields.get(col(FIELD_TAG)))

    legacy = 0

    def target_key(fields):
        nonlocal legacy
        v = clean(get_text_value(fields, col(FIELD_TARGET)))
        if v in source_by_id:
            return v
        if v in desc_to_id:            # 老格式：「目标」里还是描述
            legacy += 1
            return desc_to_id[v]
        return f"__孤儿__{v}"

    target_by_id = defaultdict(list)
    for r in target_records:
        target_by_id[target_key(r["fields"])].append(r)
    if legacy:
        print(f"（有 {legacy} 行「目标」里还是描述，按描述匹配到了 ID）")

    # 逐个 ID 配对：验收表多的删掉，少的补上
    to_delete, to_create, kept = [], [], []
    for key in set(source_by_id) | set(target_by_id):
        src_rows = source_by_id.get(key, [])
        tgt_rows = sorted(target_by_id.get(key, []), key=lambda r: not has_data(r["fields"]))
        pair = min(len(src_rows), len(tgt_rows))
        kept.extend(tgt_rows[:pair])
        to_delete.extend(tgt_rows[pair:])
        to_create.extend(src_rows[pair:])

    def show(f, is_src):
        if is_src:
            return (f"[{get_select_value(f, SRC_MODULE)}] {get_text_value(f, SRC_ID)} "
                    f"{clean(get_text_value(f, SRC_DESC))[:60]}")
        return (f"[{get_select_value(f, col(FIELD_MODULE))}] {get_text_value(f, col(FIELD_TARGET))} "
                f"{clean(get_text_value(f, col(FIELD_DESC)))[:60]}")

    dirty = [r for r in to_delete if has_data(r["fields"])]
    print(f"\n【对账结果】保留 {len(kept)} 条 ｜ 待删除 {len(to_delete)} 条 ｜ 待新增 {len(to_create)} 条")
    if dirty:
        print(f"（待删除里有 {len(dirty)} 条填过验收结果/打过抽检标记，按要求一并删除）")
    if to_delete:
        print("\n待删除（最多列 50 条）：")
        for r in to_delete[:50]:
            print(f"   - {show(r['fields'], False)}{' ⚠️有数据' if has_data(r['fields']) else ''}")
    if to_create:
        print("\n待新增（最多列 50 条）：")
        for r in to_create[:50]:
            print(f"   - {show(r['fields'], True)}")

    if not to_delete and not to_create:
        print("\n✅ 两张表已经对上，无需处理")
        return

    if len(to_delete) > MAX_DELETE:
        raise RuntimeError(f"待删除 {len(to_delete)} 条超过安全阀 MAX_DELETE={MAX_DELETE}，已中止。"
                           f"确认结果合理的话，手动触发时把 max_delete 调大再跑。")
    if len(to_create) > MAX_CREATE:
        raise RuntimeError(f"待新增 {len(to_create)} 条超过安全阀 MAX_CREATE={MAX_CREATE}，已中止。"
                           f"确认结果合理的话，手动触发时把 max_create 调大再跑。")

    # ===== 新增记录：验收人从当前表里已有的人中，挑分配条数最少的补齐 =====
    new_rows = []
    if to_create:
        owner_values, owner_counts = {}, Counter()
        for r in kept:
            name = get_person_name(r["fields"], col(FIELD_OWNER))
            if not name:
                continue
            owner_counts[name] += 1
            owner_values.setdefault(name, get_person_value(r["fields"], col(FIELD_OWNER)))
        if not owner_counts:
            raise RuntimeError(f"{label} 验收表里读不到任何验收人，无法给新增用例分配，请先确认表结构")

        # 二级模块不再先补选项：现在是选项动态引用字段，OpenAPI 加选项会被**静默丢弃**
        # （返回成功、实际没加），而不在选项里的值照样能写进去。2026-12-01 实测。
        assigned = Counter()
        for r in sorted(to_create, key=lambda r: get_text_value(r["fields"], SRC_ID)):
            src = r["fields"]
            name = min(owner_counts, key=lambda n: (owner_counts[n], n))
            owner_counts[name] += 1
            assigned[name] += 1
            fields = {col(FIELD_TARGET): clean(get_text_value(src, SRC_ID)),
                      col(FIELD_OWNER): owner_values[name]}
            if norm(FIELD_DESC) in real:
                fields[col(FIELD_DESC)] = get_text_value(src, SRC_DESC)
            module = get_select_value(src, SRC_MODULE)
            if module and norm(FIELD_MODULE) in real:
                fields[col(FIELD_MODULE)] = module
            for src_col, dst_col in CARRY_SELECT.items():
                mapped = CARRY_VALUE_MAP.get(get_select_value(src, src_col).strip())
                if mapped and norm(dst_col) in real:
                    fields[col(dst_col)] = mapped
            new_rows.append(fields)
        print("\n新增用例的验收人分配：" + "、".join(f"{n} {c}条" for n, c in sorted(assigned.items())))

    if not CONFIRM_DELETE:
        print(f"\n🔍 当前是预演模式（DRY RUN），没有改动表。"
              f"确认以上 删除{len(to_delete)}条 / 新增{len(to_create)}条 无误后，再用 confirm=yes 重新触发一次。")
        return

    deleted = created = 0
    if to_delete:
        print(f"\n开始删除 {len(to_delete)} 条…")
        deleted = batch_delete(token, base, table_id, [r["record_id"] for r in to_delete])
    if new_rows:
        print(f"开始新增 {len(new_rows)} 条…")
        created = batch_create(token, base, table_id, new_rows)
    print(f"\n✅ 完成：删除 {deleted} 条，新增 {created} 条，"
          f"{label} 验收表现在共 {len(target_records) - deleted + created} 条（用例库 {len(source_records)} 条）")


if __name__ == "__main__":
    main()
