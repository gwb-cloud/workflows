# -*- coding: utf-8 -*-
"""
盲测相关的 Base / 表定位，所有脚本共用。

2026-12 起结构变了：
  - 一个月一个 Base（「M{月}盲测验收表」）。原因是附件把老 Base 撑到 4.57G，
    每人上限 10G，不能再一张 Base 装所有月份。
  - 用例库搬到了长期存在的「盲测用例库」Base，不跟月份走。
  - 当月是哪个 Base / 哪张表，登记在用例库 Base 的「月度验收表索引」里，
    建表脚本写，其他脚本读。人也能在飞书里直接看、直接改。

⚠️ 不要再在脚本里硬编码 Base token，也不要按「M{月}验收表」去老 Base 里找表——
   12 月起老 Base 里根本没有当月表了。统一走 current_month_table()。
"""

import time

import requests

# ===== 长期存在的：盲测用例库 Base =====
LIB_BASE = "J995bXpJVaLkwascOwFc2l3vnxd"
LIB_TABLE = "tbltd5NQS954tqSU"            # 用例库（表名叫「数据表」）
REGISTRY_TABLE = "tblBQzBglQ1U1IKp"       # 月度验收表索引

# ===== 老 Base：M10 / M11 验收表 + 人员名单 =====
# 2026-11 及以前的月份表都在这里，按「M{月}验收表」的名字找。
# ⚠️ 人员名单还在这里。这个 Base 要是整个删掉腾空间，建表脚本的分人会断——
#    删之前先把人员名单挪走，再改 ROSTER_BASE。
LEGACY_BASE = "FnFab3FDKa0JU6sqa19cDVpHnM7"
ROSTER_BASE = LEGACY_BASE
ROSTER_TABLE = "tblbuVpl9xK3E0Rc"         # 人员名单

FEISHU_HOST = "https://pcnpuds47gj5.feishu.cn"
OPEN_API = "https://open.feishu.cn/open-apis"

RETRYABLE_CODES = {1254290, 1254291, 1254607, 1255001, 1255040, 99991400}


def api(method, url, token=None, params=None, body=None, timeout=20, tries=4):
    """跟其它脚本里的 api() 同一份：429/5xx 和飞书限流码退避重试，其余错误码原样返回。"""
    headers = {"Authorization": f"Bearer {token}"} if token else None
    delay = 2
    for attempt in range(1, tries + 1):
        reason = None
        try:
            resp = requests.request(method, url, headers=headers, params=params,
                                    json=body, timeout=timeout)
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
                    return data
        except requests.RequestException as e:
            reason = f"请求异常 {e}"
        if attempt == tries:
            raise RuntimeError(f"请求失败（已重试{tries}次）：{url.split('/open-apis/')[-1]} → {reason}")
        print(f"⚠️ 第{attempt}次失败（{reason}），{delay}s 后重试")
        time.sleep(delay)
        delay *= 2


def api_ok(method, url, token, what, **kw):
    """非 0 就抛，带上是哪一步。"""
    data = api(method, url, token, **kw)
    if data.get("code") != 0:
        raise RuntimeError(f"{what}失败：{data}")
    return data.get("data") or {}


def month_key(dt):
    """索引表「月份」列的写法：2026-12。"""
    return f"{dt.year}-{dt.month:02d}"


def prev_month_key(dt):
    """上个月。1 月要回到上一年 12 月。"""
    if dt.month == 1:
        return f"{dt.year - 1}-12"
    return f"{dt.year}-{dt.month - 1:02d}"


def base_url(base_token, table_id=None):
    url = f"{FEISHU_HOST}/base/{base_token}"
    return f"{url}?table={table_id}" if table_id else url


def _text(value):
    """文本列在 bitable/v1 里可能是 str，也可能是 [{"text": ...}]。"""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        return "".join(v.get("text", "") if isinstance(v, dict) else str(v)
                       for v in value).strip()
    return ""


def _get(token, url, params=None):
    return api_ok("GET", url, token, f"读 {url.split('/open-apis/')[-1]} ", params=params)


def read_registry(token):
    """{"2026-12": {"base_token", "table_id", "name", "record_id"}}。
    同一个月登记了两行就报错——那说明建表脚本跑了两次，得人来看是哪个。"""
    url = (f"{OPEN_API}/bitable/v1/apps/{LIB_BASE}"
           f"/tables/{REGISTRY_TABLE}/records")
    out, page_token = {}, None
    while True:
        params = {"page_size": 100}
        if page_token:
            params["page_token"] = page_token
        data = _get(token, url, params)
        for r in data.get("items") or []:
            f = r["fields"]
            key = _text(f.get("月份"))
            if not key:
                continue
            entry = {"base_token": _text(f.get("base_token")),
                     "table_id": _text(f.get("table_id")),
                     "name": _text(f.get("名称")),
                     "record_id": r["record_id"]}
            if key in out:
                raise RuntimeError(
                    f"月度验收表索引里 {key} 登记了两行（{out[key]['base_token']} / "
                    f"{entry['base_token']}），不知道该用哪个。去索引表删掉错的那行再跑。")
            out[key] = entry
        if not data.get("has_more"):
            break
        page_token = data.get("page_token")
    return out


def lookup_month(token, key):
    return read_registry(token).get(key)


def _legacy_table_id(token, month):
    """老 Base 里按名字找「M{月}验收表」。只给 2026-11 及以前的月份兜底。"""
    url = f"{OPEN_API}/bitable/v1/apps/{LEGACY_BASE}/tables"
    page_token = None
    while True:
        params = {"page_size": 100}
        if page_token:
            params["page_token"] = page_token
        data = _get(token, url, params)
        for t in data.get("items") or []:
            if t["name"] == f"M{month}验收表":
                return t["table_id"]
        if not data.get("has_more"):
            return None
        page_token = data.get("page_token")


def month_table(token, year, month):
    """某个月的验收表 → (base_token, table_id)；找不到返回 (None, None)。

    先查索引表；查不到再去老 Base 按名字找（M11 及以前没登记过）。
    """
    entry = read_registry(token).get(f"{year}-{month:02d}")
    if entry and entry["base_token"] and entry["table_id"]:
        return entry["base_token"], entry["table_id"]
    table_id = _legacy_table_id(token, month)
    if table_id:
        return LEGACY_BASE, table_id
    return None, None


def current_month_table(token, now):
    return month_table(token, now.year, now.month)


def register_month(token, key, base_token, table_id, name, note=""):
    """登记一个月。已经登记过就报错，不覆盖——覆盖等于把上一次建的 Base 弄丢。"""
    if lookup_month(token, key):
        raise RuntimeError(f"{key} 已经登记过了，不重复登记")
    url = (f"{OPEN_API}/bitable/v1/apps/{LIB_BASE}"
           f"/tables/{REGISTRY_TABLE}/records")
    body = {"fields": {"月份": key, "base_token": base_token, "table_id": table_id,
                       "名称": name, "链接": base_url(base_token, table_id),
                       "备注": note}}
    return api_ok("POST", url, token, "登记索引", body=body)["record"]["record_id"]


def update_registry(token, record_id, fields):
    url = (f"{OPEN_API}/bitable/v1/apps/{LIB_BASE}"
           f"/tables/{REGISTRY_TABLE}/records/{record_id}")
    api_ok("PUT", url, token, "更新索引", body={"fields": fields})
