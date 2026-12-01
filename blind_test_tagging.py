# -*- coding: utf-8 -*-
"""
发版抽检打标脚本
每天从"节点更新总表"找下一次发布（日期+版本号），取分工表里属于这次发布的需求，
用"二级模块"关键词匹配当月验收表里的用例，命中的行在"本次抽检版本号"字段打上版本号
（不新增记录、不重新分配验收人）。发布日期/需求归属规则跟 release_acceptance_summary.py 一致。

每次发布的抽检总量（已打标 + 关键词命中）不足200条时，才从未验证用例里随机补齐到200条，
所以每天重复运行不会让同一个版本的打标数量越来越多。

只在距离发布 ALERT_WINDOW_WORKDAYS 个工作日以内才干活，周末直接跳过，
避免每天空跑把整表读一遍、白白消耗飞书接口调用次数。

需要 GitHub Actions Secrets：
- FEISHU_APP_ID_CLI / FEISHU_APP_SECRET_CLI
（CLI 应用需要被添加为节点更新总表、分工表、盲测文档三个多维表格的协作者）
"""

import requests
import os
import random
import time
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from blind_test_registry import month_table

BEIJING_TZ = timezone(timedelta(hours=8))

FEISHU_APP_ID = os.environ["FEISHU_APP_ID_CLI"]
FEISHU_APP_SECRET = os.environ["FEISHU_APP_SECRET_CLI"]

# 节点更新总表：发布日期的唯一数据源
NODE_APP_TOKEN = "IC7ObBQ2ya2H4FsqT3ocPreYned"
NODE_TABLE_ID = "tblSDaRAkltfVtx6"
FIELD_NODE_VERSION = "版本号"
FIELD_NODE_RELEASE_DATE = "版本发布日期"

# 分工表（产品部项目管理）
RELEASE_APP_TOKEN = "VhZebH05uaUlEyscWfWc2mMvnhc"
RELEASE_TABLE_ID = "tbl1Gwx4r7oOcV8g"
FIELD_PROJECT_DESC = "项目说明"
FIELD_ONLINE_DATE = "上线日期"
FIELD_PLATFORM = "端"
SKIP_PLATFORM_VALUES = {"其他"}

# 盲测用例库所在文档
# 当月验收表所在的 Base，2026-12 起一个月一个，运行时从索引表取（见 blind_test_registry.py）。
# 不要再写死 token；main() 里 month_table() 赋值之后，下面的调用点照常用这个名字。
BLIND_TEST_APP_TOKEN = None
FIELD_MODULE = "二级模块"
FIELD_TAG = "本次抽检版本号"

# 一个月有多次发版，每次抽检的结果要分开记，所以按"本月第几次发版"建独立的结果列。
# 月度表每月新建，所以列名里不带月份；改这里的模板要同步改飞书表里已有的列名。
ROUND_MAC_FIELD = "第{n}次发版-Mac结果"
ROUND_IPHONE_FIELD = "第{n}次发版-iPhone结果"
# 结果填了通过/不通过就得配截图，校验见 blind_test_screenshot_check.py
ROUND_MAC_SHOT = "第{n}次发版-Mac截图"
ROUND_IPHONE_SHOT = "第{n}次发版-iPhone截图"
ROUND_RESULT_OPTIONS = [{"name": "待验收"}, {"name": "通过"}, {"name": "不通过"},
                        {"name": "不涉及或无此需求"}]

TARGET_DATE_STR = os.environ.get("TARGET_RELEASE_DATE", "")

# 关键词匹配数量不够时，从未验证用例里随机补齐到这个数
MIN_SAMPLE_SIZE = 200

# 距离发布几个工作日以内才开始打标（跟 release_acceptance_summary.py 保持一致）
ALERT_WINDOW_WORKDAYS = 5

FORCE_RUN = os.environ.get("FORCE_RUN", "").strip().lower() == "true"

# 飞书限流/系统繁忙这类错误，等一会儿重试通常就好了
RETRYABLE_CODES = {1254290, 1254291, 1254607, 1255001, 1255040, 99991400}


def api(method, url, token=None, params=None, body=None, timeout=20, tries=4):
    """统一的飞书请求入口：网络抖动、HTTP 5xx/429、飞书限流码都自动退避重试"""
    headers = {"Authorization": f"Bearer {token}"} if token else None
    delay = 2
    for attempt in range(1, tries + 1):
        reason = None
        try:
            resp = requests.request(method, url, headers=headers, params=params, json=body, timeout=timeout)
            if resp.status_code in (429, 500, 502, 503, 504):
                reason = f"HTTP {resp.status_code}"
            else:
                data = resp.json()
                code = data.get("code")
                if code == 0:
                    return data
                if code in RETRYABLE_CODES:
                    reason = f"飞书 code={code} {data.get('msg')}"
                else:
                    return data   # 非限流类错误直接交给调用方判断，不重试
        except requests.RequestException as e:
            reason = f"请求异常 {e}"
        if attempt == tries:
            raise RuntimeError(f"请求失败（已重试{tries}次）：{url.split('/open-apis/')[-1]} → {reason}")
        print(f"⚠️ 第{attempt}次失败（{reason}），{delay}s 后重试")
        time.sleep(delay)
        delay *= 2


def get_tenant_token():
    data = api("POST", "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
               body={"app_id": FEISHU_APP_ID, "app_secret": FEISHU_APP_SECRET})
    if data.get("code") != 0:
        raise RuntimeError(f"获取 token 失败（检查 FEISHU_APP_ID_CLI / FEISHU_APP_SECRET_CLI）：{data}")
    return data["tenant_access_token"]


def get_all_records(token, app_token, table_id):
    records, page_token = [], None
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/records"
    while True:
        params = {"page_size": 500}
        if page_token:
            params["page_token"] = page_token
        data = api("GET", url, token=token, params=params)
        if data.get("code") != 0:
            raise RuntimeError(f"拉取记录失败：{data}")
        records.extend(data["data"]["items"])
        if not data["data"].get("has_more"):
            break
        page_token = data["data"].get("page_token")
    return records


def get_all_tables(token, app_token):
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{app_token}/tables"
    tables, page_token = [], None
    while True:
        params = {"page_size": 100}
        if page_token:
            params["page_token"] = page_token
        data = api("GET", url, token=token, params=params)
        if data.get("code") != 0:
            raise RuntimeError(f"拉取表列表失败：{data}")
        tables.extend(data["data"]["items"])
        if not data["data"].get("has_more"):
            break
        page_token = data["data"].get("page_token")
    return tables


def find_table_by_name(token, app_token, table_name):
    for t in get_all_tables(token, app_token):
        if t["name"] == table_name:
            return t["table_id"]
    return None


def batch_update(token, app_token, table_id, updates, chunk_size=450):
    """批量更新。以前是一条一条 PUT，200 条就是 200 次调用，又慢又容易被限流"""
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/records/batch_update"
    done = 0
    for i in range(0, len(updates), chunk_size):
        chunk = updates[i:i + chunk_size]
        data = api("POST", url, token=token, body={"records": chunk})
        if data.get("code") != 0:
            raise RuntimeError(f"批量更新失败（已更新 {done} 条）：{data}")
        done += len(chunk)
        print(f"已更新 {done}/{len(updates)} 条")
    return done


def parse_date(ms_timestamp):
    """飞书日期字段换算成北京时间后固定停在23:00，需要再加1小时才能拿到正确日期"""
    if not ms_timestamp:
        return None
    return datetime.fromtimestamp(ms_timestamp / 1000, tz=BEIJING_TZ) + timedelta(hours=1)


def get_text_value(fields, field_name):
    """兼容文本(字符串)、多行文本([{"text":...}])、单选({"text":...})三种返回格式"""
    value = fields.get(field_name)
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return value.get("text", "")
    if isinstance(value, list) and value:
        parts = []
        for v in value:
            parts.append(v.get("text", "") if isinstance(v, dict) else str(v))
        return "".join(parts)
    return ""


def get_select_value(fields, field_name):
    value = fields.get(field_name)
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return value.get("text", "")
    return ""


def list_fields(token, app_token, table_id):
    """字段列表。飞书只有「列出字段」这一个读接口，没有 GET /fields/{field_id}——
    2026-11-20 踩过：按 field_id 单独 GET 返回的不是 JSON，被当成网络异常重试 4 次后报
    「Extra data: line 1 column 5」，看起来像限流，其实是接口根本不存在。"""
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/fields"
    items, page_token = [], None
    while True:
        params = {"page_size": 100}
        if page_token:
            params["page_token"] = page_token
        data = api("GET", url, token=token, params=params)
        if data.get("code") != 0:
            raise RuntimeError(f"拉取字段失败：{data}")
        items += data["data"].get("items", [])
        page_token = data["data"].get("page_token")
        if not data["data"].get("has_more"):
            return items


def get_field_type(token, app_token, table_id, field_name):
    for f in list_fields(token, app_token, table_id):
        if f["field_name"] == field_name:
            return f["type"], f.get("field_id")
    return None, None


def ensure_multi_select_option(token, app_token, table_id, field_id, option_name):
    """多选字段写入前，确认这个选项存在，不存在就先加上。
    选项只能从字段列表里读（见 list_fields 的注释），再整体 PUT 回去——
    PUT 是全量覆盖，漏掉已有选项会把历史版本号清空，所以下面必须带上原有 options。"""
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/fields/{field_id}"
    field = next((f for f in list_fields(token, app_token, table_id)
                  if f.get("field_id") == field_id), None)
    if field is None:
        raise RuntimeError(f"字段列表里找不到 field_id={field_id}")
    options = field.get("property", {}).get("options", [])
    if any(o["name"] == option_name for o in options):
        return
    options = [{"name": o["name"]} for o in options] + [{"name": option_name}]
    data = api("PUT", url, token=token,
               body={"field_name": field["field_name"], "type": 4, "property": {"options": options}})
    if data.get("code") != 0:
        raise RuntimeError(f"新增多选选项失败：{data}")
    print(f"已给「{FIELD_TAG}」补充选项：{option_name}")


def get_multi_select_values(fields, field_name):
    value = fields.get(field_name)
    if not isinstance(value, list):
        return []
    result = []
    for v in value:
        result.append(v.get("text", "") if isinstance(v, dict) else str(v))
    return result


def is_case_done(fields):
    iphone = get_select_value(fields, "iPhone验收结果")
    mac = get_select_value(fields, "Mac验收结果")
    return iphone in {"通过", "不通过"} and mac in {"通过", "不通过"}


def get_releases(token):
    """读节点更新总表，返回 {发布日期: [版本号, ...]}，没填发布日期的行跳过"""
    releases = defaultdict(list)
    for r in get_all_records(token, NODE_APP_TOKEN, NODE_TABLE_ID):
        fields = r.get("fields", {})
        release_date = parse_date(fields.get(FIELD_NODE_RELEASE_DATE))
        if not release_date:
            continue
        version = fields.get(FIELD_NODE_VERSION)
        version = str(version) if isinstance(version, (int, float)) else get_text_value(fields, FIELD_NODE_VERSION)
        if version:
            releases[release_date.date()].append(version)
    return releases


def find_next_release_date(releases, today):
    """节点更新总表里最近的即将到来的发布日期（今天或之后，允许1天宽限兼容发布日刚过的过渡态）。
    跟 release_acceptance_summary.py 里的同名函数保持一致，保证两边算出来的是同一次发布。"""
    candidates = [d for d in releases if d >= today - timedelta(days=1)]
    return min(candidates) if candidates else None


def find_previous_release_date(releases, target_date):
    earlier = [d for d in releases if d < target_date]
    return max(earlier) if earlier else None


def belongs_to_release(online_date, prev_release_date, target_date):
    """需求上线日期落在（上一次发布, 本次发布] 区间内就算本次发布的需求；
    节点更新总表里没有更早的发布记录时，退化成上线日期=本次发布日期"""
    if prev_release_date is None:
        return online_date == target_date
    return prev_release_date < online_date <= target_date


def release_round(releases, target_date):
    """本月第几次发版：当月所有发布日期排序后的序号（11/12→1，11/26→2）"""
    same_month = sorted(d for d in releases
                        if d.year == target_date.year and d.month == target_date.month)
    return same_month.index(target_date) + 1 if target_date in same_month else 1


def get_fields(token, app_token, table_id):
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/fields"
    data = api("GET", url, token=token, params={"page_size": 100})
    if data.get("code") != 0:
        raise RuntimeError(f"拉取字段失败：{data}")
    return data["data"]["items"]


def create_field(token, app_token, table_id, field_name, field_type, property_=None):
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/fields"
    body = {"field_name": field_name, "type": field_type}
    if property_:
        body["property"] = property_
    data = api("POST", url, token=token, body=body)
    if data.get("code") != 0:
        raise RuntimeError(f"创建字段「{field_name}」失败：{data}")
    print(f"已创建本轮结果列「{field_name}」")


def ensure_round_fields(token, app_token, table_id, round_no):
    """确保"第N次发版"的结果列和截图列都存在，没有就建。
    列名匹配去掉空白，飞书里手建的列名经常多一个空格（"Mac 截图"），不能当成缺列又建一遍"""
    results = [ROUND_MAC_FIELD.format(n=round_no), ROUND_IPHONE_FIELD.format(n=round_no)]
    shots = [ROUND_MAC_SHOT.format(n=round_no), ROUND_IPHONE_SHOT.format(n=round_no)]
    existing = {"".join(f["field_name"].split()) for f in get_fields(token, app_token, table_id)}
    for name in results:
        if "".join(name.split()) not in existing:
            create_field(token, app_token, table_id, name, 3, {"options": ROUND_RESULT_OPTIONS})
    for name in shots:
        if "".join(name.split()) not in existing:
            create_field(token, app_token, table_id, name, 17)   # 17=附件
    return results


def workdays_between(start_date, end_date):
    """start_date 到 end_date（含首尾）之间有几个工作日"""
    if end_date < start_date:
        return None
    days, d = 0, start_date
    while d <= end_date:
        if d.weekday() < 5:
            days += 1
        d += timedelta(days=1)
    return days


def get_existing_tags(fields, field_type):
    if field_type == 4:  # 多选
        return set(get_multi_select_values(fields, FIELD_TAG))
    return set(t.strip() for t in get_text_value(fields, FIELD_TAG).split(",") if t.strip())


def main():
    global BLIND_TEST_APP_TOKEN
    now = datetime.now(BEIJING_TZ)
    if now.weekday() >= 5 and not FORCE_RUN and not TARGET_DATE_STR:
        print(f"今天是{'周六' if now.weekday() == 5 else '周日'}（北京时间 {now:%Y-%m-%d}），跳过打标。"
              f"需要强制执行时，手动触发并把 force_run 设为 true")
        return

    token = get_tenant_token()

    # 发布日期和版本号都以节点更新总表为准，不能直接用运行当天，
    # 否则连续巡检多天会打出多个不同的标签，同一次发布被拆成好几份
    releases = get_releases(token)

    if TARGET_DATE_STR:
        target_date = datetime.strptime(TARGET_DATE_STR, "%Y-%m-%d").date()
        print(f"手动指定目标日期: {target_date}")
        if target_date not in releases:
            raise RuntimeError(f"节点更新总表里没有发布日期为 {target_date} 且填了版本号的记录")
    else:
        target_date = find_next_release_date(releases, now.date())
        if target_date is None:
            print("节点更新总表里没有找到任何即将到来的发布日期，跳过")
            return
        # 离发布还早的话什么都不做，省掉每天把整张验收表读一遍的开销
        wd = workdays_between(now.date(), target_date)
        if wd is not None and wd > ALERT_WINDOW_WORKDAYS and not FORCE_RUN:
            print(f"下一次发布 {target_date} 还有 {wd} 个工作日，"
                  f"未进入提前{ALERT_WINDOW_WORKDAYS}个工作日的打标窗口，跳过")
            return

    tag_value = "/".join(releases[target_date])
    prev_release_date = find_previous_release_date(releases, target_date)
    round_no = release_round(releases, target_date)
    print(f"目标发布：{tag_value}（{target_date}），本月第 {round_no} 次发版，"
          f"上一次发布：{prev_release_date or '无'}")

    target_table_name = f"M{now.month}验收表"
    BLIND_TEST_APP_TOKEN, blind_table_id = month_table(token, now.year, now.month)
    if not blind_table_id:
        raise RuntimeError(f"没找到 {target_table_name}，请确认本月验收表已经建好")

    # 拿这次发布包含的需求
    features = []
    for r in get_all_records(token, RELEASE_APP_TOKEN, RELEASE_TABLE_ID):
        fields = r["fields"]
        online_date = parse_date(fields.get(FIELD_ONLINE_DATE))
        if not online_date or not belongs_to_release(online_date.date(), prev_release_date, target_date):
            continue
        platform_value = get_select_value(fields, FIELD_PLATFORM)
        if platform_value in SKIP_PLATFORM_VALUES:
            continue
        desc = fields.get(FIELD_PROJECT_DESC, "")
        if desc:
            features.append(desc)

    if not features:
        print(f"{tag_value}（{target_date}）没有匹配到需要上线的需求，跳过打标")
        return

    print(f"本次发布涉及 {len(features)} 个需求")

    # 检查"本次抽检版本号"字段的实际类型，文本/多选两种写法不同
    field_type, field_id = get_field_type(token, BLIND_TEST_APP_TOKEN, blind_table_id, FIELD_TAG)
    if field_type is None:
        raise RuntimeError(f"没找到字段 {FIELD_TAG}")

    # 拿当月验收表所有用例，按"二级模块"关键词匹配需求描述
    blind_records = get_all_records(token, BLIND_TEST_APP_TOKEN, blind_table_id)
    records_by_id = {r["record_id"]: r["fields"] for r in blind_records}

    already_tagged = {r["record_id"] for r in blind_records
                      if tag_value in get_existing_tags(r["fields"], field_type)}
    matched = set()
    for r in blind_records:
        module = get_text_value(r["fields"], FIELD_MODULE)
        if module and any(module in desc for desc in features):
            matched.add(r["record_id"])

    print(f"之前已打标 {len(already_tagged)} 条，本次关键词匹配到 {len(matched)} 条")

    selected = already_tagged | matched
    if len(selected) < MIN_SAMPLE_SIZE:
        # 从未验证过、且还没选中的用例里随机补齐，已打标的也算进总数，重复运行不会越补越多
        pool = [r["record_id"] for r in blind_records
                if r["record_id"] not in selected and not is_case_done(r["fields"])]
        need_more = MIN_SAMPLE_SIZE - len(selected)
        supplement = random.sample(pool, min(need_more, len(pool)))
        selected.update(supplement)
        print(f"数量不足{MIN_SAMPLE_SIZE}条，从未验证用例里随机补充 {len(supplement)} 条")
        if len(pool) < need_more:
            print(f"⚠️ 未验证用例池只剩 {len(pool)} 条，本次实际总数不足{MIN_SAMPLE_SIZE}条")

    to_tag = selected - already_tagged
    if not to_tag:
        print(f"没有需要新打标的用例，{tag_value} 已累计抽检 {len(selected)} 条")
        return

    if field_type == 4:
        ensure_multi_select_option(token, BLIND_TEST_APP_TOKEN, blind_table_id, field_id, tag_value)

    # 本轮专属的结果列，抽中的行先置为"待验收"，验收人一眼看出本轮要验哪些
    mac_field, iphone_field = ensure_round_fields(token, BLIND_TEST_APP_TOKEN, blind_table_id, round_no)

    updates = []
    for record_id in sorted(to_tag):
        fields = records_by_id[record_id]
        tags = get_existing_tags(fields, field_type)
        tags.add(tag_value)
        to_write = {FIELD_TAG: sorted(tags) if field_type == 4 else ",".join(sorted(tags))}
        for name in (mac_field, iphone_field):
            if not get_select_value(fields, name).strip():
                to_write[name] = "待验收"
        updates.append({"record_id": record_id, "fields": to_write})

    batch_update(token, BLIND_TEST_APP_TOKEN, blind_table_id, updates)
    print(f"本次新打标 {len(to_tag)} 条，{tag_value}（第{round_no}次发版）累计抽检 {len(selected)} 条，"
          f"结果填在「{mac_field}」「{iphone_field}」两列")


if __name__ == "__main__":
    main()