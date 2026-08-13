#!/usr/bin/env python3
"""Safe CTC invoice-draft helper.

Read commands are side-effect free. The only mutating command is ``save`` and
it requires the caller to repeat the source application code explicitly.
"""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import decimal
import getpass
import json
import os
import pathlib
import hashlib
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Iterable, List, Mapping, MutableMapping, Optional, Sequence, Tuple


DEFAULT_BASE_URL = "http://10.0.5.246:10100"
DEFAULT_USERNAME = "dstest"
KEYCHAIN_SERVICE = "ctc-invoice-skill"
PROPOSAL_SCHEMA = "ctc-invoice-draft-proposal/v1"
DUPLICATE_WINDOW_SECONDS = 300

# Stable state-machine values are intentionally simple.  The skill is executed
# by a small local model, so every command says whether it is safe to continue
# and names exactly one next action.
ACTION_ASK_CONTRACT = "ASK_CONTRACT_NO"
ACTION_SELECT_SOURCE = "ASK_USER_TO_SELECT_SOURCE_INVOICE"
ACTION_CONFIRM_OPTIONS = "ASK_USER_TO_CONFIRM_INVOICE_OPTIONS"
ACTION_CONFIRM_SAVE = "ASK_USER_TO_CONFIRM_SAVE"
ACTION_STOP = "STOP"
FINAL_CONFIRMATION_TEXT = "确认保存草稿"

BILLING_TYPE_LABELS = {
    "Z": "纸质专票",
    "P": "纸质普票",
    "A": "电子专票",
    "E": "电子普票",
    "X": "形式发票",
}

INVOICE_MODE_LABELS = {
    "CONVENTION": "常规",
    "PRE_OPENING": "预开",
    "PRE_OPENING_CONFIRMED_RECEIPT": "预开补确收",
    "DELAYED_INVOICING": "延开",
    "DELAYED_REPAIR_INVOICING": "延开补开票",
    "DELAYED_REPAIR_INVOICING_PRE_OPENING": "延开补开票&预开",
    "PRE_OPENING_CONFIRMED_RECEIPT_DELAYED_INVOICING": "预开补确收&延开",
}

STATUS_LABELS = {
    "DRAFT": "草稿",
    "REJECTED": "已驳回",
    "EFFECTIVE": "已生效",
    "UNDER_APPROVAL": "审批中",
    "UNDER_APPROVAL_HANG": "审批中（挂起）",
    "UNDER_APPROVAL_REVERSAL": "冲红中",
    "EFFECTIVE_REVERSAL": "已冲红",
    "UNDER_BILLING": "开票中",
}

MONEY = decimal.Decimal("0.01")
UNIT_PRICE = decimal.Decimal("0.00000001")


class CTCError(RuntimeError):
    pass


def to_decimal(value: Any, *, field: str = "金额") -> decimal.Decimal:
    if value is None or value == "":
        return decimal.Decimal("0")
    try:
        result = decimal.Decimal(str(value))
    except decimal.InvalidOperation as exc:
        raise CTCError(f"{field}不是有效数字：{value!r}") from exc
    if not result.is_finite():
        raise CTCError(f"{field}不是有限数字：{value!r}")
    return result


def money(value: Any) -> decimal.Decimal:
    return to_decimal(value).quantize(MONEY, rounding=decimal.ROUND_HALF_UP)


def is_missing(value: Any) -> bool:
    """Values which may be filled by a lower-priority source."""
    return value is None or value == "" or value == [] or value == {}


def fill_missing(target: MutableMapping[str, Any], source: Mapping[str, Any]) -> None:
    """Fill only empty target fields; existing higher-priority values win."""
    for key, value in source.items():
        if key not in target or is_missing(target.get(key)):
            target[key] = copy.deepcopy(value)


def json_number(value: decimal.Decimal, quantum: decimal.Decimal = MONEY) -> float:
    return float(value.quantize(quantum, rounding=decimal.ROUND_HALF_UP))


def compact_money(value: Any) -> str:
    return format(money(value), "f")


def read_keychain_password(username: str) -> Optional[str]:
    if sys.platform != "darwin":
        return None
    try:
        completed = subprocess.run(
            [
                "security",
                "find-generic-password",
                "-s",
                KEYCHAIN_SERVICE,
                "-a",
                username,
                "-w",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode == 0 and completed.stdout.strip():
        return completed.stdout.strip()
    return None


def resolve_password(username: str) -> str:
    password = os.environ.get("CTC_INVOICE_PASSWORD")
    if password:
        return password
    password = read_keychain_password(username)
    if password:
        return password
    allow_prompt = os.environ.get("CTC_INVOICE_ALLOW_PASSWORD_PROMPT", "").strip().lower()
    if allow_prompt in {"1", "true", "yes"} and sys.stdin.isatty():
        return getpass.getpass(f"CTC password for {username}: ")
    raise CTCError(
        "身份凭证未配置：多用户运行时请由可信执行环境注入短期 CTC_INVOICE_TOKEN；"
        "测试环境可设置 CTC_INVOICE_PASSWORD，或在 macOS 钥匙串中保存 "
        f"service={KEYCHAIN_SERVICE!r}, account={username!r}。"
        "只有人工终端需要密码提示时，才同时设置 CTC_INVOICE_ALLOW_PASSWORD_PROMPT=1"
    )


class CTCClient:
    def __init__(
        self,
        base_url: str,
        username: str,
        password: Optional[str],
        timeout: float,
        *,
        token: Optional[str] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.timeout = timeout
        self.token = token or None

    def login(self) -> None:
        if self.token:
            return
        if not self.password:
            raise CTCError("身份凭证未配置：缺少短期 CTC token 或登录密码")
        data = self._request(
            "POST",
            "/ssp-api/base/login",
            body={"itcode": self.username, "password": self.password},
            authenticated=False,
        )
        token = data.get("token") if isinstance(data, Mapping) else None
        if not token:
            raise CTCError("登录成功响应中没有 token")
        self.token = str(token)

    def get(self, path: str, params: Optional[Mapping[str, Any]] = None) -> Any:
        return self._request("GET", path, params=params)

    def post(self, path: str, body: Mapping[str, Any]) -> Any:
        return self._request("POST", path, body=body)

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Mapping[str, Any]] = None,
        body: Optional[Mapping[str, Any]] = None,
        authenticated: bool = True,
    ) -> Any:
        if authenticated and not self.token:
            self.login()
        query = ""
        if params:
            query = "?" + urllib.parse.urlencode(params, doseq=True)
        url = self.base_url + "/" + path.lstrip("/") + query
        payload = None
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "systemCode": "CTC",
        }
        if authenticated and self.token:
            headers["token"] = self.token
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        request = urllib.request.Request(url, data=payload, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:1000]
            raise CTCError(f"HTTP {exc.code} {method} {path}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise CTCError(f"无法访问 CTC：{exc.reason}") from exc
        try:
            envelope = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CTCError(f"接口未返回 JSON：{method} {path}") from exc
        if not isinstance(envelope, Mapping):
            raise CTCError(f"接口响应格式异常：{method} {path}")
        code = str(envelope.get("code", ""))
        if code != "000":
            message = envelope.get("message") or envelope.get("msg") or "未知错误"
            raise CTCError(f"CTC {code}: {message}")
        return envelope.get("data")


def exact_contracts(client: CTCClient, contract_no: str) -> List[Dict[str, Any]]:
    if not contract_no.strip():
        raise CTCError("合同号不能为空")
    data = client.post(
        "/admin-api/contract/contractInvoiceList",
        {
            "current": 1,
            "size": 100,
            "queryType": "contract",
            "queryValue": contract_no,
        },
    ) or {}
    rows = data.get("result", []) if isinstance(data, Mapping) else []
    return [dict(row) for row in rows if str(row.get("contractNo", "")).strip() == contract_no.strip()]


def list_invoice_rows(client: CTCClient, contract_no: str) -> List[Dict[str, Any]]:
    if not contract_no.strip():
        raise CTCError("合同号不能为空")
    page = 1
    size = 100
    rows: List[Dict[str, Any]] = []
    while True:
        data = client.post(
            "/admin-api/invoice/list",
            {
                "current": page,
                "size": size,
                "invoiceFilterType": "all",
                "queryType": "contract",
                "queryValue": contract_no,
                "applyType": ["INVOICING"],
            },
        ) or {}
        result = data.get("result", []) if isinstance(data, Mapping) else []
        rows.extend(dict(row) for row in result)
        total = int(data.get("total", len(rows))) if isinstance(data, Mapping) else len(rows)
        if not result or len(rows) >= total:
            break
        page += 1
        if page > 100:
            raise CTCError("发票列表分页超过 100 页，已停止")
    return [
        row
        for row in rows
        if str(row.get("contractNo", "")).strip() == contract_no.strip()
        and row.get("applicationType") == "INVOICING"
    ]


def candidate_view(row: Mapping[str, Any]) -> Dict[str, Any]:
    mode = row.get("invoiceType")
    status = row.get("invoiceStatus")
    return {
        "applicationCode": row.get("applicationCode"),
        "applicationTitle": row.get("applicationTitle"),
        "status": status,
        "statusLabel": STATUS_LABELS.get(str(status), status),
        "invoiceMode": mode,
        "invoiceModeLabel": INVOICE_MODE_LABELS.get(str(mode), mode),
        "amount": row.get("applicationAmount"),
        "currency": row.get("currency"),
        "applicationTime": row.get("applicationTime"),
        "salesman": row.get("salesmanName"),
    }


def contract_view(row: Mapping[str, Any]) -> Dict[str, Any]:
    keys = (
        "contractNo",
        "contractTitle",
        "customerName",
        "contractTotalAmount",
        "invoiceAmountRemain",
        "receiveAmountRemain",
    )
    return {key: row.get(key) for key in keys}


def legal_billing_types(client: CTCClient, self_legal_code: str) -> List[str]:
    values = client.get(
        "/ssp-api/thirdpart/oa/invoiceType", {"keyWord": self_legal_code}
    ) or []
    return [str(value) for value in values]


def source_bundle(client: CTCClient, application_code: str) -> Dict[str, Any]:
    if not application_code.strip():
        raise CTCError("源发票申请编号不能为空")
    edit = client.get(
        "/admin-api/invoice/editData", {"applicationCode": application_code}
    ) or {}
    # editData is the authoritative cloning source and works for non-drafts.
    # Some CTC deployments reject /detail for non-draft applications, so that
    # supplementary view must never block cloning.
    try:
        detail = client.get(
            "/admin-api/invoice/detail", {"applicationCode": application_code}
        ) or {}
    except CTCError:
        detail = {}
    basic = edit.get("basicRespDTO") or {}
    main = edit.get("mainRespDTO") or {}
    if not basic or not main:
        raise CTCError(f"发票 {application_code} 缺少可编辑数据")
    actual_code = str(basic.get("applicationCode") or "")
    if actual_code and actual_code != application_code:
        raise CTCError("详情返回的申请编号与所选编号不一致")
    contract_no = str(basic.get("contractNo") or "")
    contracts = exact_contracts(client, contract_no)
    if not contracts:
        raise CTCError(f"合同不存在或当前已不可开票：{contract_no}")
    allowed = legal_billing_types(client, str(basic.get("selfLegalCode") or ""))
    return {
        "applicationCode": application_code,
        "edit": edit,
        "detail": detail,
        "basic": basic,
        "main": main,
        "orderItems": edit.get("editOrderItemDTOList") or [],
        "files": edit.get("fileList") or [],
        "contract": contracts[0],
        "allowedBillingTypes": allowed,
    }


def contract_trade_info(client: CTCClient, contract_no: str) -> Dict[str, Any]:
    """读取合同交易信息(法人体/币种/税率/平台/客户),用于无源发票时的基础字段填充。"""
    if not contract_no.strip():
        raise CTCError("合同号不能为空")
    data = client.get(
        "/admin-api/contract/contractInvoiceTradeInfo", {"contractNo": contract_no}
    ) or {}
    return dict(data)


def contract_invoice_check(
    client: CTCClient, contract_no: str
) -> Dict[str, Any]:
    """调用新建前的合同校验接口。返回 {success:1, message:null} 表示可开票。"""
    if not contract_no.strip():
        raise CTCError("合同号不能为空")
    data = client.post(
        "/admin-api/order/invoiceCheck",
        {
            "applyType": "INVOICING",
            "contractNo": contract_no,
            "time": int(dt.datetime.now().timestamp() * 1000),
        },
    ) or {}
    return dict(data)


def contract_order_invoice_list(
    client: CTCClient, contract_no: str
) -> List[Dict[str, Any]]:
    """拉取合同下的销售信息列表,用于无源场景填充订单明细。"""
    if not contract_no.strip():
        raise CTCError("合同号不能为空")
    data = client.post(
        "/admin-api/order/orderInvoiceList",
        {
            "contractNo": contract_no,
            "saleInfoNumberInput": "",
            "invoiceApplyType": "INVOICING",
            "time": int(dt.datetime.now().timestamp() * 1000),
        },
    ) or []
    return [dict(row) for row in data]


def latest_non_draft_invoice(
    client: CTCClient, contract_no: str
) -> Optional[Dict[str, Any]]:
    """在合同的开票列表里选最新一张已生效(EFFECTIVE)发票作为复用模板；
    无已生效发票时退回选最新非草稿发票；无结果返回 None。"""
    rows = list_invoice_rows(client, contract_no)
    effective = [row for row in rows if str(row.get("invoiceStatus") or "") == "EFFECTIVE"]
    pool = effective if effective else [row for row in rows if str(row.get("invoiceStatus") or "") != "DRAFT"]
    if not pool:
        return None
    pool.sort(
        key=lambda row: str(row.get("applicationTime") or ""),
        reverse=True,
    )
    return pool[0]


def order_item_details(
    client: CTCClient, sale_info_numbers: Sequence[str]
) -> Dict[str, Dict[str, Any]]:
    """按销售信息编号拉取订单明细(含 id/itemId/productId/contractTaxAmount 等)。"""
    numbers = [n for n in (str(n).strip() for n in sale_info_numbers) if n]
    if not numbers:
        return {}
    data = client.post(
        "/admin-api/order/orderItemInvoiceList",
        {
            "saleInfoNumber": numbers,
            "saleInfoNumberInput": "",
            "invoiceApplyType": "INVOICING",
        },
    ) or []
    return {str(row.get("saleInfoNumber") or ""): dict(row) for row in data}


def build_order_items(
    sale_rows: Sequence[Mapping[str, Any]],
    details: Mapping[str, Mapping[str, Any]],
) -> List[Dict[str, Any]]:
    """把 orderInvoiceList + orderItemInvoiceList 的结果合并成保存所需订单明细。
    每条默认不开票(本次开票金额=0),仅作为占位以便后端接受保存。
    字段命名/id 风格与前端 invoiceCreate 一致。"""
    items: List[Dict[str, Any]] = []
    for row in sale_rows:
        sale_info_number = str(row.get("saleInfoNumber") or "")
        if not sale_info_number:
            continue
        detail = details.get(sale_info_number) or {}
        item: Dict[str, Any] = {
            "id": str(detail.get("id") or ""),
            "itemId": str(detail.get("id") or detail.get("itemId") or ""),
            "saleInfoNumber": sale_info_number,
            "productName": detail.get("productName"),
            "createTime": detail.get("createTime"),
            "taxRate": detail.get("taxRate") or row.get("taxRate"),
            "contractTaxAmount": detail.get("contractTaxAmount") or row.get("orderMoney"),
            "makeInvoice": detail.get("makeInvoice") or row.get("makeInvoice") or 0,
            "confirmIncome": detail.get("confirmIncome") or row.get("confirmIncome") or 0,
            "waitMakeInvoice": detail.get("waitMakeInvoice") or row.get("waitMakeInvoice"),
            "waitConfirmIncome": detail.get("waitConfirmIncome") or row.get("waitConfirmIncome"),
            "productId": str(detail.get("productId") or ""),
            "ifAutoConfirmReceipt": detail.get("ifAutoConfirmReceipt") or 0,
            "productCategoryTwoName": detail.get("productCategoryTwoName") or "",
            "invoicingAmount": "0",
            "selected": False,
        }
        items.append(item)
    return items


def default_basic_req(contract: Mapping[str, Any], trade: Mapping[str, Any]) -> Dict[str, Any]:
    """前端 invoiceCreate 实际发送的 basicReqDTO 全字段集合。
    字段名来自浏览器抓包的真实 save 请求体。"""
    return {
        "applicationTitle": "",
        "billingType": "",
        "contractNo": str(contract.get("contractNo") or ""),
        "contractName": contract.get("contractTitle") or "",
        "applicationTime": dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S"),
        "salesmanItcode": "",
        "salesmanName": "",
        "ifOaFlow": 0,
        "ifMixedInvoicing": None,
        "ebDbNumber": "",
        "selfLegalName": trade.get("selfLegalName") or "",
        "selfLegalCode": trade.get("selfLegalCode") or "",
        "customerNo": trade.get("customerNo") or "",
        "customerName": trade.get("customerName") or contract.get("customerName") or "",
        "selfLegalPlatform": trade.get("selfLegalPlatform") or "",
        "selfLegalPlatformName": trade.get("selfLegalPlatformName") or "",
        "partner": trade.get("partner") or "",
        "partnerName": trade.get("partnerName") or "",
        "platform": trade.get("platformCode") or trade.get("platform") or "",
        "platformName": trade.get("platformName") or "",
        "currency": trade.get("currency") or "CNY",
        "taxRate": trade.get("taxRate") or "",
        "exchangeRate": trade.get("exchangeRate") or 1,
        "applicantItcode": "",
        "applicantName": "",
        "ebDbNumberUsed": None,
        "disEditInvoiceSystem": False,
        "salesInfoServerSystems": [],
        "territorialityType": "境内",
        "invoiceSystem": trade.get("invoiceSystem") or "CTC",
    }


def default_main_req(tax_rate: str = "") -> Dict[str, Any]:
    """前端 invoiceCreate 实际发送的 mainReqDTO 全字段集合。"""
    return {
        "financialTitle": "",
        "headingType": "单位",
        "invoiceTitle": "",
        "creditCode": "",
        "accountBankNo": "",
        "accountBank": "",
        "address": "",
        "tel": "",
        "invoiceTaxRate": None,
        "invoiceEmail": "",
        "invoiceTaxAmount": None,
        "postAddress": "",
        "ifSelfCollection": 1,
        "invoicingDate": "",
        "billingType": "",
        "invoicingAmount": "0.00",
        "accountPeriod": "",
        "invoiceOutsideNumber": "",
        "invoiceNumber": "",
        "note": "",
        "customerAddress": "",
        "invoiceNote": "",
        "mailingLinkman": "",
        "mailingPhone": "",
        "mailingAddress": "",
        "mailingExpressDelivery": "",
        "invoiceApplyItemSaveList": [
            {
                "productId": "",
                "invoiceProductName": "",
                "productType": "",
                "productUnit": "",
                "productNumber": 0,
                "taxRate": tax_rate,
                "unitPrice": 0,
                "totalAmount": 0,
            }
        ],
        "ifConfirmedReceipt": 1,
        "confirmedReceiptAmount": None,
        "ifPreOpeningClause": None,
        "preOpeningReason": "",
        "hasPreOpeningAmount": 0,
        "splitItemList": [],
        "salesInfoServerSystems": [],
    }


def new_draft_from_contract(
    client: CTCClient, contract_no: str
) -> Dict[str, Any]:
    """按合同号一键新建草稿:
    1) 校验合同可开票(invoiceCheck)
    2) 找最新非草稿发票作为模板;无则仅保留合同基础字段 + 拉取销售信息作为订单明细占位
    3) 直接调用 /admin-api/invoice/save 落库
    返回 stage=DRAFT_SAVED 并附草稿链接。"""
    if not contract_no.strip():
        raise CTCError("合同号不能为空")
    contracts = exact_contracts(client, contract_no)
    if not contracts:
        raise CTCError(f"合同不存在或当前已不可开票:{contract_no}")
    check = contract_invoice_check(client, contract_no)
    if int(check.get("success") or 0) != 1:
        raise CTCError(
            f"合同不可新建开票申请:{check.get('message') or 'invoiceCheck 未通过'}"
        )
    contract = contracts[0]
    latest = latest_non_draft_invoice(client, contract_no)
    base_url = client.base_url
    menu_url = f"{base_url}/#/invoice?contractNo={urllib.parse.quote(contract_no)}"
    if latest is None:
        # 无源发票:仅保留合同基础字段;订单明细从该合同下的销售信息列表拉取占位
        trade = contract_trade_info(client, contract_no)
        sale_rows = contract_order_invoice_list(client, contract_no)
        sale_numbers = [
            str(row.get("saleInfoNumber") or "")
            for row in sale_rows
            if row.get("saleInfoNumber")
        ]
        details = order_item_details(client, sale_numbers)
        order_items = build_order_items(sale_rows, details)
        basic = default_basic_req(contract, trade)
        main = default_main_req(str(trade.get("taxRate") or ""))
        current = current_user(client)
        basic["applicantItcode"] = current["itcode"]
        basic["applicantName"] = current["realName"]
        basic["salesmanItcode"] = current["itcode"]
        basic["salesmanName"] = current["realName"]
        payload = build_save_payload(basic, main, order_items)
    else:
        # 有源发票:复用完整 editData 的 basic+main+销售明细结构,清空实例/ID/时间戳
        source_code = str(latest.get("applicationCode") or "")
        if not source_code:
            raise CTCError("最新非草稿发票缺少 applicationCode")
        bundle = source_bundle(client, source_code)
        basic = copy.deepcopy(dict(bundle["basic"]))
        main = copy.deepcopy(dict(bundle["main"]))
        for key in ("applicationCode", "id", "instanceId"):
            basic.pop(key, None)
        for key in (
            "applicationCode",
            "id",
            "instanceId",
            "invoiceReturnAmount",
            "invoiceUrl",
            "preSystemInvoiceCode",
            "systemInvoiceCode",
        ):
            main.pop(key, None)
        current = current_user(client)
        basic["applicantItcode"] = current["itcode"]
        basic["applicantName"] = current["realName"]
        basic["salesmanItcode"] = current["itcode"]
        basic["salesmanName"] = current["realName"]
        basic["applicationTime"] = dt.datetime.now().astimezone().strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        # 主表金额置 0,所有发票回执字段清空(让前端后续在草稿箱补齐)
        # 申请名称留空(后端要求全租户唯一),避免复用源发票名称触发"已存在"错误
        basic["applicationTitle"] = ""
        main["invoicingDate"] = ""
        main["invoiceOutsideNumber"] = ""
        main["invoiceNumber"] = ""
        main["mailingExpressDelivery"] = ""
        main["billingType"] = ""
        main["invoicingAmount"] = "0.00"
        # 销售明细原样复用,清空 id/选中态由 source 决定
        selected: List[Dict[str, Any]] = []
        for item in bundle["orderItems"]:
            cloned = copy.deepcopy(dict(item))
            cloned.pop("id", None)
            cloned["selected"] = True
            cloned["invoicingAmount"] = "0"
            selected.append(cloned)
        payload = build_save_payload(basic, main, selected)

    payload["time"] = int(dt.datetime.now().timestamp() * 1000)
    new_code = client.post("/admin-api/invoice/save", payload)
    if not new_code:
        raise CTCError("保存接口未返回新申请编号")
    return {
        "ok": True,
        "stage": "DRAFT_SAVED",
        "canProceed": False,
        "nextAction": ACTION_STOP,
        "instruction": "草稿已保存。报告新申请编号、DRAFT 状态和草稿链接,然后停止;不要提交审批。",
        "applicationCode": str(new_code),
        "status": "DRAFT",
        "statusLabel": "草稿",
        "contractNo": contract_no,
        "sourceApplicationCode": (
            str(latest.get("applicationCode") or "") if latest else ""
        ),
        "draftUrl": (
            f"{menu_url}&applicationCode={urllib.parse.quote(str(new_code))}"
        ),
        "sourceInvoiceFound": bool(latest),
    }


def build_save_payload(
    basic: Mapping[str, Any],
    main: Mapping[str, Any],
    order_items: Sequence[Mapping[str, Any]],
) -> Dict[str, Any]:
    """构造 /admin-api/invoice/save 的请求体(顶层壳)。"""
    return {
        "invoiceApplySaveOrderItemDTOList": [dict(item) for item in order_items],
        "invoiceApplySaveBasicReqDTO": dict(basic),
        "invoiceApplySaveMainReqDTO": dict(main),
        "invoiceSaveFileReqDTOList": [],
        "invoiceScanFiles": [],
        "invoiceRelatedFiles": [],
        "deliverFiles": [],
        "deliverRelatedFiles": [],
        "preOpeningFiles": [],
        "applicationCode": "",
    }


def suggested_amounts(order_items: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    suggestions: List[Dict[str, Any]] = []
    for item in order_items:
        source_amount = money(item.get("invoicingAmount"))
        remaining = money(item.get("waitMakeInvoice"))
        suggestion = max(decimal.Decimal("0"), min(source_amount, remaining))
        suggestions.append(
            {
                "itemId": str(item.get("itemId") or item.get("id") or ""),
                "saleInfoNumber": item.get("saleInfoNumber"),
                "productName": item.get("productName"),
                "serverSystem": item.get("serverSystem"),
                "taxRate": item.get("taxRate"),
                "sourceAmount": json_number(source_amount),
                "waitMakeInvoice": item.get("waitMakeInvoice"),
                "waitConfirmIncome": item.get("waitConfirmIncome"),
                "suggestedAmount": json_number(suggestion),
            }
        )
    return suggestions


def source_modes(bundle: Mapping[str, Any]) -> List[str]:
    detail = bundle.get("detail") or {}
    info = detail.get("invoiceApplyDetailInfo") or {}
    modes: List[str] = []
    for item in info.get("splitItemRespDTOList") or []:
        value = item.get("invoiceType")
        if value and value not in modes:
            modes.append(str(value))
    value = info.get("invoiceType")
    if value and value not in modes:
        modes.append(str(value))
    return modes


def inspect_view(bundle: Mapping[str, Any]) -> Dict[str, Any]:
    basic = bundle["basic"]
    main = bundle["main"]
    allowed = bundle["allowedBillingTypes"]
    modes = source_modes(bundle)
    warnings: List[str] = []
    blockers: List[str] = []
    line_items = main.get("invoiceApplyItemList") or main.get("invoiceApplyItemSaveList") or []
    if not line_items or money(sum(to_decimal(x.get("totalAmount")) for x in line_items)) <= 0:
        blockers.append("源发票缺少有效商品/服务行；请让用户改选信息完整的源发票。")
    if bundle.get("files"):
        warnings.append(f"源发票有 {len(bundle['files'])} 个附件；新草稿默认不复制。")
    if not allowed:
        blockers.append("合法票种接口未返回可选项；不得继续。")
    order_items = suggested_amounts(bundle["orderItems"])
    if not any(money(item.get("suggestedAmount")) > 0 for item in order_items):
        blockers.append("所有销售明细的建议开票金额均为 0；请改选源发票或停止。")
    can_proceed = not blockers
    return {
        "ok": True,
        "stage": "SOURCE_READY" if can_proceed else "SOURCE_BLOCKED",
        "canProceed": can_proceed,
        "nextAction": ACTION_CONFIRM_OPTIONS if can_proceed else ACTION_STOP,
        "instruction": (
            "只向用户确认 requiredUserInputs 中的项目；不得猜值。"
            if can_proceed
            else "向用户说明 blockers，然后停止；不得执行 prepare 或 save。"
        ),
        "source": {
            "applicationCode": bundle["applicationCode"],
            "contractNo": basic.get("contractNo"),
            "contractName": basic.get("contractName"),
            "applicationTitle": basic.get("applicationTitle"),
            "billingType": basic.get("billingType"),
            "billingTypeLabel": BILLING_TYPE_LABELS.get(str(basic.get("billingType"))),
            "invoiceModes": [
                {"code": mode, "label": INVOICE_MODE_LABELS.get(mode, mode)} for mode in modes
            ],
            "invoiceSystem": basic.get("invoiceSystem"),
            "currency": basic.get("currency"),
            "taxRate": basic.get("taxRate"),
            "salesmanItcode": basic.get("salesmanItcode"),
            "salesmanName": basic.get("salesmanName"),
            "invoicingAmount": main.get("invoicingAmount"),
            "invoiceTitle": main.get("invoiceTitle"),
            "headingType": main.get("headingType"),
            "ifConfirmedReceipt": main.get("ifConfirmedReceipt"),
            "invoiceLineCount": len(line_items),
            "sourceAttachmentCount": len(bundle.get("files") or []),
        },
        "contract": contract_view(bundle["contract"]),
        "allowedBillingTypes": [
            {"code": code, "label": BILLING_TYPE_LABELS.get(code, code)} for code in allowed
        ],
        "orderItems": order_items,
        "adjustable": {
            "applicationTitle": basic.get("applicationTitle"),
            "salesman": {
                "itcode": basic.get("salesmanItcode"),
                "name": basic.get("salesmanName"),
            },
            "invoiceHeader": {
                key: main.get(key)
                for key in (
                    "headingType",
                    "invoiceTitle",
                    "creditCode",
                    "accountBank",
                    "accountBankNo",
                    "address",
                    "tel",
                )
            },
            "delivery": {
                key: main.get(key)
                for key in (
                    "customerEmail",
                    "ifSelfCollection",
                    "mailingLinkman",
                    "mailingPhone",
                    "mailingAddress",
                )
            },
            "notes": {
                "invoiceNote": main.get("invoiceNote"),
                "note": main.get("note"),
            },
            "invoiceItems": line_items,
        },
        "requiredUserInputs": [
            {
                "field": "billingType",
                "question": "请选择票种代码。",
                "allowedValues": allowed,
            },
            {
                "field": "amounts",
                "question": "请确认每条销售明细的本次开票金额，或明确接受全部 suggestedAmount。",
            },
            {
                "field": "confirmReceipt",
                "question": "是否同步确收？只接受 yes 或 no。",
                "allowedValues": ["yes", "no"],
            },
            {
                "field": "applicationTitle",
                "question": "请确认新申请名称。",
            },
            {
                "field": "salesman",
                "question": "销售员沿用源单还是改为当前账号？",
                "allowedValues": ["source", "current"],
            },
            {
                "field": "adjustments",
                "question": "抬头、税号/银行、地址电话、收件信息、商品行、备注、系统或附件是否调整？",
            },
        ],
        "blockers": blockers,
        "warnings": warnings,
    }


def current_user(client: CTCClient) -> Dict[str, Any]:
    data = client.get("/ssp-api/base/user/detail", {"itcode": client.username}) or {}
    return {
        "itcode": data.get("itcode") or client.username,
        "realName": data.get("realName") or client.username,
    }


def parse_amount_arguments(values: Sequence[str]) -> Dict[str, decimal.Decimal]:
    result: Dict[str, decimal.Decimal] = {}
    for value in values:
        if "=" not in value:
            raise CTCError(f"金额参数应为 ITEM_ID=金额：{value}")
        item_id, raw_amount = value.split("=", 1)
        item_id = item_id.strip()
        amount = money(raw_amount)
        if not item_id or amount <= 0:
            raise CTCError(f"销售明细 ID 和金额必须有效且大于 0：{value}")
        if item_id in result:
            raise CTCError(f"销售明细金额重复：{item_id}")
        result[item_id] = amount
    return result


def choose_order_items(
    order_items: Sequence[Mapping[str, Any]],
    explicit: Mapping[str, decimal.Decimal],
    use_suggested: bool,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    source_by_id: Dict[str, Mapping[str, Any]] = {}
    for item in order_items:
        item_id = str(item.get("itemId") or item.get("id") or "")
        if item_id:
            source_by_id[item_id] = item
    amounts: Dict[str, decimal.Decimal] = dict(explicit)
    if use_suggested:
        if amounts:
            raise CTCError("--use-suggested-amounts 不能和 --amount 同时使用")
        for suggestion in suggested_amounts(order_items):
            amount = money(suggestion["suggestedAmount"])
            if amount > 0:
                amounts[str(suggestion["itemId"])] = amount
    if not amounts:
        raise CTCError("必须提供至少一个 --amount，或使用 --use-suggested-amounts")
    unknown = sorted(set(amounts) - set(source_by_id))
    if unknown:
        raise CTCError("源发票中不存在销售明细：" + ", ".join(unknown))
    selected: List[Dict[str, Any]] = []
    warnings: List[str] = []
    for item_id, amount in amounts.items():
        source = source_by_id[item_id]
        remaining = money(source.get("waitMakeInvoice"))
        if amount > remaining:
            raise CTCError(
                f"销售明细 {item_id} 金额 {amount} 超过剩余开票额度 {remaining}"
            )
        cloned = copy.deepcopy(dict(source))
        cloned["itemId"] = item_id
        cloned.pop("id", None)
        cloned["invoicingAmount"] = json_number(amount)
        cloned["selected"] = True
        selected.append(cloned)
        source_amount = money(source.get("invoicingAmount"))
        if amount != source_amount:
            warnings.append(
                f"销售明细 {item_id} 金额由源单 {source_amount} 调整为 {amount}。"
            )
    return selected, warnings


def scale_invoice_lines(
    source_lines: Sequence[Mapping[str, Any]], target_total: decimal.Decimal
) -> Tuple[List[Dict[str, Any]], Optional[decimal.Decimal]]:
    if target_total <= 0:
        raise CTCError("新开票总额必须大于 0")
    if not source_lines:
        raise CTCError("源发票没有商品/服务行，不能自动生成完整草稿")
    source_total = sum((money(line.get("totalAmount")) for line in source_lines), decimal.Decimal("0"))
    if source_total <= 0:
        raise CTCError("源发票商品/服务行金额为 0，不能自动缩放")
    ratio = target_total / source_total
    result: List[Dict[str, Any]] = []
    allocated = decimal.Decimal("0")
    for index, source_line in enumerate(source_lines):
        line = copy.deepcopy(dict(source_line))
        if index == len(source_lines) - 1:
            line_total = target_total - allocated
        else:
            line_total = (money(source_line.get("totalAmount")) * ratio).quantize(
                MONEY, rounding=decimal.ROUND_HALF_UP
            )
            allocated += line_total
        line["totalAmount"] = json_number(line_total)
        quantity = to_decimal(line.get("productNumber"))
        if quantity > 0:
            line["unitPrice"] = json_number(line_total / quantity, UNIT_PRICE)
        result.append(line)
    return result, ratio if ratio != decimal.Decimal("1") else None


def compute_split(
    client: CTCClient,
    order_items: Sequence[Mapping[str, Any]],
    confirm_receipt: bool,
    total: decimal.Decimal,
) -> Dict[str, Any]:
    data = client.post(
        "/admin-api/invoice/split",
        {
            "ifConfirmedReceipt": 1 if confirm_receipt else 0,
            "confirmedReceiptAmount": json_number(total) if confirm_receipt else None,
            "invoiceApplySaveOrderItemDTOList": list(order_items),
            "originApplicationCode": "",
        },
    ) or {}
    split_items = data.get("splitItemList") or []
    if not split_items:
        raise CTCError("系统拆分接口未返回开票类型")
    split_total = sum((money(item.get("itemAmount")) for item in split_items), decimal.Decimal("0"))
    if split_total != total:
        raise CTCError(f"系统拆分金额 {split_total} 与开票总额 {total} 不一致")
    return dict(data)


def normalize_split_items(
    split_items: Sequence[Mapping[str, Any]], application_code: str = ""
) -> List[Dict[str, Any]]:
    result: List[Dict[str, Any]] = []
    pre_opening_marked = False
    for source in split_items:
        item = copy.deepcopy(dict(source))
        for key in (
            "id",
            "originId",
            "contractVersionId",
            "newSystemInvoiceCode",
            "reversalSystemInvoiceCode",
            "relateSystemInvoiceCode",
        ):
            item.pop(key, None)
        item["applicationCode"] = application_code
        item["totalAmount"] = item.get("itemAmount")
        item["isFirst"] = True
        if item.get("invoiceType") == "PRE_OPENING" and not pre_opening_marked:
            item["showExtra"] = True
            pre_opening_marked = True
        result.append(item)
    return result


def parse_override(raw: str) -> Tuple[str, Any]:
    if "=" not in raw:
        raise CTCError(f"--set 应为 路径=JSON值：{raw}")
    path, value_text = raw.split("=", 1)
    path = path.strip()
    if not path:
        raise CTCError("--set 路径不能为空")
    try:
        value = json.loads(value_text)
    except json.JSONDecodeError:
        value = value_text
    return path, value


BLOCKED_OVERRIDE_TREES = (
    "applicationCode",
    "invoiceApplySaveOrderItemDTOList",
    "invoiceSaveFileReqDTOList",
    "invoiceScanFiles",
    "invoiceRelatedFiles",
    "deliverFiles",
    "deliverRelatedFiles",
    "preOpeningFiles",
)

# These are field-name stems, not object paths.  For example, ``contract``
# deliberately blocks contractNo, contractName and contractId.
BLOCKED_OVERRIDE_STEMS = (
    "invoiceApplySaveBasicReqDTO.applicationCode",
    "invoiceApplySaveBasicReqDTO.id",
    "invoiceApplySaveBasicReqDTO.instanceId",
    "invoiceApplySaveBasicReqDTO.applicationTime",
    "invoiceApplySaveBasicReqDTO.applicant",
    "invoiceApplySaveBasicReqDTO.billingType",
    "invoiceApplySaveBasicReqDTO.contract",
    "invoiceApplySaveBasicReqDTO.currency",
    "invoiceApplySaveBasicReqDTO.selfLegal",
    "invoiceApplySaveMainReqDTO.applicationCode",
    "invoiceApplySaveMainReqDTO.id",
    "invoiceApplySaveMainReqDTO.instanceId",
    "invoiceApplySaveMainReqDTO.billingType",
    "invoiceApplySaveMainReqDTO.invoicingAmount",
    "invoiceApplySaveMainReqDTO.invoicingDate",
    "invoiceApplySaveMainReqDTO.invoiceOutsideNumber",
    "invoiceApplySaveMainReqDTO.invoiceNumber",
    "invoiceApplySaveMainReqDTO.mailingExpressDelivery",
    "invoiceApplySaveMainReqDTO.invoiceReturnAmount",
    "invoiceApplySaveMainReqDTO.invoiceUrl",
    "invoiceApplySaveMainReqDTO.preSystemInvoiceCode",
    "invoiceApplySaveMainReqDTO.systemInvoiceCode",
    "invoiceApplySaveMainReqDTO.ifConfirmedReceipt",
    "invoiceApplySaveMainReqDTO.confirmedReceiptAmount",
    "invoiceApplySaveMainReqDTO.splitItemList",
)


def set_path(document: MutableMapping[str, Any], path: str, value: Any) -> None:
    blocked_tree = any(
        path == prefix or path.startswith(prefix + ".") for prefix in BLOCKED_OVERRIDE_TREES
    )
    blocked_stem = any(path.startswith(prefix) for prefix in BLOCKED_OVERRIDE_STEMS)
    if blocked_tree or blocked_stem:
        raise CTCError(f"禁止通过 --set 修改关键字段：{path}")
    parts = path.split(".")
    current: Any = document
    for part in parts[:-1]:
        if isinstance(current, list):
            if not part.isdigit() or int(part) >= len(current):
                raise CTCError(f"无效列表路径：{path}")
            current = current[int(part)]
        elif isinstance(current, MutableMapping):
            if part not in current:
                current[part] = {}
            current = current[part]
        else:
            raise CTCError(f"无法设置路径：{path}")
    last = parts[-1]
    if isinstance(current, list):
        if not last.isdigit() or int(last) >= len(current):
            raise CTCError(f"无效列表路径：{path}")
        current[int(last)] = value
    elif isinstance(current, MutableMapping):
        current[last] = value
    else:
        raise CTCError(f"无法设置路径：{path}")


def validate_payload(payload: Mapping[str, Any], allowed_billing: Sequence[str]) -> None:
    if payload.get("applicationCode"):
        raise CTCError("新草稿 applicationCode 必须为空")
    basic = payload.get("invoiceApplySaveBasicReqDTO") or {}
    main = payload.get("invoiceApplySaveMainReqDTO") or {}
    orders = payload.get("invoiceApplySaveOrderItemDTOList") or []
    billing = str(basic.get("billingType") or "")
    if billing not in allowed_billing:
        raise CTCError(f"票种 {billing!r} 不在合法票种列表中")
    if main.get("billingType") != billing:
        raise CTCError("basic 与 main 的 billingType 不一致")
    if billing == "X" and basic.get("currency") == "CNY":
        raise CTCError("人民币业务不能选择形式发票")
    if not orders:
        raise CTCError("至少选择一条销售明细")
    order_total = sum((money(item.get("invoicingAmount")) for item in orders), decimal.Decimal("0"))
    total = money(main.get("invoicingAmount"))
    if total <= 0 or order_total != total:
        raise CTCError(f"销售明细合计 {order_total} 与开票总额 {total} 不一致")
    lines = main.get("invoiceApplyItemSaveList") or []
    line_total = sum((money(item.get("totalAmount")) for item in lines), decimal.Decimal("0"))
    if line_total != total:
        raise CTCError(f"商品/服务行合计 {line_total} 与开票总额 {total} 不一致")
    split_items = main.get("splitItemList") or []
    split_total = sum((money(item.get("itemAmount")) for item in split_items), decimal.Decimal("0"))
    if split_total != total:
        raise CTCError(f"系统拆分合计 {split_total} 与开票总额 {total} 不一致")
    if int(main.get("ifConfirmedReceipt") or 0) == 1:
        confirmed = money(main.get("confirmedReceiptAmount"))
        available = sum((money(item.get("waitConfirmIncome")) for item in orders), decimal.Decimal("0"))
        if confirmed != total:
            raise CTCError("同步确收时，确收金额必须等于开票总额")
        if confirmed > available:
            raise CTCError(f"确收金额 {confirmed} 超过剩余确收额度 {available}")


def completion_warnings(payload: Mapping[str, Any]) -> List[str]:
    """Return submit-time gaps that are acceptable in a saved draft."""
    basic = payload.get("invoiceApplySaveBasicReqDTO") or {}
    main = payload.get("invoiceApplySaveMainReqDTO") or {}
    warnings: List[str] = []
    billing = basic.get("billingType")
    if not main.get("invoiceTitle"):
        warnings.append("发票抬头为空；提交审批前必须补齐。")
    if billing in ("A", "E") and not main.get("customerEmail"):
        warnings.append("电子票客户邮箱为空；提交审批前必须补齐。")
    if (
        billing in ("Z", "P")
        and basic.get("platformName") == "北京"
        and int(main.get("ifSelfCollection") or 0) == 0
    ):
        missing = [
            label
            for key, label in (
                ("mailingLinkman", "联系人"),
                ("mailingPhone", "联系方式"),
                ("mailingAddress", "寄送地址"),
            )
            if not main.get(key)
        ]
        if missing:
            warnings.append("纸票寄送信息缺少：" + "、".join(missing) + "。")
    modes = {item.get("invoiceType") for item in main.get("splitItemList") or []}
    if "PRE_OPENING" in modes:
        if main.get("ifPreOpeningClause") not in (0, 1):
            warnings.append("系统拆分包含预开，但尚未确认合同是否含预开条款。")
        if not main.get("preOpeningReason"):
            warnings.append("系统拆分包含预开，但预开原因为空。")
    incomplete_lines: List[str] = []
    for index, item in enumerate(main.get("invoiceApplyItemSaveList") or [], start=1):
        if billing == "X":
            incomplete = not item.get("description") or money(item.get("totalAmount")) <= 0
        else:
            incomplete = (
                not item.get("invoiceProductName")
                or to_decimal(item.get("productNumber")) <= 0
                or money(item.get("totalAmount")) <= 0
            )
        if incomplete:
            incomplete_lines.append(str(index))
    if incomplete_lines:
        warnings.append("商品/服务行信息不完整：第 " + "、".join(incomplete_lines) + " 行。")
    return warnings


def build_proposal(client: CTCClient, args: argparse.Namespace) -> Dict[str, Any]:
    bundle = source_bundle(client, args.application_code)
    allowed = bundle["allowedBillingTypes"]
    if args.billing_type not in allowed:
        labels = ", ".join(f"{code}({BILLING_TYPE_LABELS.get(code, code)})" for code in allowed)
        raise CTCError(f"票种 {args.billing_type} 不合法；当前可选：{labels or '无'}")
    if args.billing_type == "X" and bundle["basic"].get("currency") == "CNY":
        raise CTCError("人民币业务不能选择形式发票")
    explicit = parse_amount_arguments(args.amount or [])
    selected, warnings = choose_order_items(
        bundle["orderItems"], explicit, args.use_suggested_amounts
    )
    total = sum((money(item.get("invoicingAmount")) for item in selected), decimal.Decimal("0"))
    contract_remaining = money(bundle["contract"].get("invoiceAmountRemain"))
    if total > contract_remaining:
        raise CTCError(f"开票总额 {total} 超过合同剩余开票额度 {contract_remaining}")
    confirm_receipt = args.confirm_receipt == "yes"
    if confirm_receipt:
        confirm_remaining = sum(
            (money(item.get("waitConfirmIncome")) for item in selected), decimal.Decimal("0")
        )
        if total > confirm_remaining:
            raise CTCError(f"开票总额 {total} 超过所选明细剩余确收额度 {confirm_remaining}")

    basic = copy.deepcopy(dict(bundle["basic"]))
    main = copy.deepcopy(dict(bundle["main"]))
    for key in ("applicationCode", "id", "instanceId"):
        basic.pop(key, None)
    current = current_user(client)
    basic["applicationTitle"] = args.title
    basic["billingType"] = args.billing_type
    basic["applicationTime"] = dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
    basic["applicantItcode"] = current["itcode"]
    basic["applicantName"] = current["realName"]
    if args.salesman == "current":
        basic["salesmanItcode"] = current["itcode"]
        basic["salesmanName"] = current["realName"]

    source_lines = main.pop("invoiceApplyItemList", None)
    if source_lines is None:
        source_lines = main.get("invoiceApplyItemSaveList") or []
    scaled_lines, ratio = scale_invoice_lines(source_lines, total)
    if ratio is not None:
        warnings.append(f"商品/服务行按比例 {ratio:.8f} 缩放到新总额 {total}。")

    for key in (
        "applicationCode",
        "id",
        "instanceId",
        "invoiceReturnAmount",
        "invoiceUrl",
        "preSystemInvoiceCode",
        "systemInvoiceCode",
    ):
        main.pop(key, None)
    main["invoicingDate"] = None
    main["invoiceOutsideNumber"] = ""
    main["invoiceNumber"] = ""
    main["mailingExpressDelivery"] = ""
    main["billingType"] = args.billing_type
    main["invoicingAmount"] = json_number(total)
    main["ifConfirmedReceipt"] = 1 if confirm_receipt else 0
    main["confirmedReceiptAmount"] = json_number(total) if confirm_receipt else None
    main["invoiceApplyItemSaveList"] = scaled_lines
    main["salesInfoServerSystems"] = sorted(
        {str(item.get("serverSystem")) for item in selected if item.get("serverSystem")}
    )

    split = compute_split(client, selected, confirm_receipt, total)
    normalized_split = normalize_split_items(split.get("splitItemList") or [])
    main["splitItemList"] = normalized_split
    main["hasPreOpeningAmount"] = 1 if money(split.get("preOpeningAmount")) > 0 else 0

    payload: Dict[str, Any] = {
        "invoiceApplySaveOrderItemDTOList": selected,
        "invoiceApplySaveBasicReqDTO": basic,
        "invoiceApplySaveMainReqDTO": main,
        "invoiceSaveFileReqDTOList": [],
        "invoiceScanFiles": [],
        "invoiceRelatedFiles": [],
        "deliverFiles": [],
        "deliverRelatedFiles": [],
        "preOpeningFiles": [],
        "applicationCode": "",
    }
    for raw in args.set_values or []:
        path, value = parse_override(raw)
        set_path(payload, path, value)
    validate_payload(payload, allowed)
    warnings.extend(completion_warnings(payload))

    modes: List[str] = []
    for item in normalized_split:
        value = item.get("invoiceType")
        if value and value not in modes:
            modes.append(str(value))
    warnings.append("源附件未复制；如需附件，请在新草稿中重新确认并上传。")
    proposal = {
        "ok": True,
        "stage": "PROPOSAL_READY",
        "canProceed": True,
        "nextAction": ACTION_CONFIRM_SAVE,
        "instruction": (
            f"完整展示 preview、warnings 和清空/附件说明；只有用户原样回复“{FINAL_CONFIRMATION_TEXT}”后才能执行 save。"
        ),
        "schema": PROPOSAL_SCHEMA,
        "createdAt": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "baseUrl": client.base_url,
        "sourceApplicationCode": bundle["applicationCode"],
        "contractNo": basic.get("contractNo"),
        "allowedBillingTypesAtPrepare": allowed,
        "preview": {
            "applicationTitle": basic.get("applicationTitle"),
            "billingType": args.billing_type,
            "billingTypeLabel": BILLING_TYPE_LABELS.get(args.billing_type, args.billing_type),
            "totalAmount": json_number(total),
            "currency": basic.get("currency"),
            "ifConfirmedReceipt": main.get("ifConfirmedReceipt"),
            "salesman": {
                "itcode": basic.get("salesmanItcode"),
                "name": basic.get("salesmanName"),
            },
            "invoiceModes": [
                {"code": mode, "label": INVOICE_MODE_LABELS.get(mode, mode)} for mode in modes
            ],
            "orderItems": [
                {
                    "itemId": item.get("itemId"),
                    "saleInfoNumber": item.get("saleInfoNumber"),
                    "amount": item.get("invoicingAmount"),
                    "waitMakeInvoiceAtPrepare": item.get("waitMakeInvoice"),
                    "waitConfirmIncomeAtPrepare": item.get("waitConfirmIncome"),
                }
                for item in selected
            ],
            "invoiceItems": scaled_lines,
            "sourceAttachmentCount": len(bundle.get("files") or []),
            "copiedAttachmentCount": 0,
        },
        "warnings": warnings,
        "requiresFinalConfirmation": True,
        "requiredConfirmationText": FINAL_CONFIRMATION_TEXT,
        "payload": payload,
    }
    return proposal


def write_secure_json(path: pathlib.Path, value: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags, 0o600)
    except OSError as exc:
        raise CTCError(f"无法安全写入提案文件：{path}") from exc
    with os.fdopen(fd, "wb") as handle:
        handle.write(encoded)
    os.chmod(path, 0o600)


def read_proposal(path: pathlib.Path) -> Dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CTCError(f"无法读取提案文件：{path}") from exc
    if not isinstance(value, dict) or value.get("schema") != PROPOSAL_SCHEMA:
        raise CTCError("提案文件 schema 不匹配")
    return value


def refresh_selected_items(client: CTCClient, orders: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    sale_numbers = sorted({str(item.get("saleInfoNumber")) for item in orders if item.get("saleInfoNumber")})
    current = client.post(
        "/admin-api/order/orderItemInvoiceList",
        {
            "saleInfoNumber": sale_numbers,
            "saleInfoNumberInput": "",
            "invoiceApplyType": "INVOICING",
        },
    ) or []
    current_by_id = {
        str(item.get("id") or item.get("itemId")): item
        for item in current
        if item.get("id") or item.get("itemId")
    }
    refreshed: List[Dict[str, Any]] = []
    for old in orders:
        item_id = str(old.get("itemId") or "")
        latest = current_by_id.get(item_id)
        if not latest:
            raise CTCError(f"保存前找不到销售明细：{item_id}")
        amount = money(old.get("invoicingAmount"))
        remaining = money(latest.get("waitMakeInvoice"))
        if amount > remaining:
            raise CTCError(
                f"销售明细 {item_id} 当前剩余额度为 {remaining}，低于提案金额 {amount}；请重新生成提案"
            )
        item = copy.deepcopy(dict(latest))
        item["itemId"] = str(item.pop("id", item_id))
        item["invoicingAmount"] = json_number(amount)
        item["selected"] = True
        refreshed.append(item)
    return refreshed


def split_signature(items: Sequence[Mapping[str, Any]]) -> List[Tuple[str, str, str]]:
    signature = [
        (
            str(item.get("saleInfoNumber") or ""),
            str(item.get("invoiceType") or ""),
            compact_money(item.get("itemAmount")),
        )
        for item in items
    ]
    return sorted(signature)


def save_proposal(client: CTCClient, proposal: Mapping[str, Any], confirm_source: str) -> Dict[str, Any]:
    source_code = str(proposal.get("sourceApplicationCode") or "")
    if not source_code or confirm_source != source_code:
        raise CTCError("--confirm-source 必须与提案中的源申请编号完全一致")
    if proposal.get("baseUrl") != client.base_url:
        raise CTCError("提案环境与当前 CTC_INVOICE_BASE_URL 不一致")
    payload = copy.deepcopy(proposal.get("payload") or {})
    basic = payload.get("invoiceApplySaveBasicReqDTO") or {}
    main = payload.get("invoiceApplySaveMainReqDTO") or {}
    if not basic or not main:
        raise CTCError("提案缺少保存载荷")
    if basic.get("contractNo") != proposal.get("contractNo"):
        raise CTCError("提案合同号不一致")
    source = source_bundle(client, source_code)
    if source["basic"].get("contractNo") != basic.get("contractNo"):
        raise CTCError("源发票合同号已变化")
    allowed = legal_billing_types(client, str(basic.get("selfLegalCode") or ""))
    if basic.get("billingType") not in allowed:
        raise CTCError("保存前合法票种已变化，请重新生成提案")
    contracts = exact_contracts(client, str(basic.get("contractNo") or ""))
    if not contracts:
        raise CTCError("保存前合同已不可开票")
    total = money(main.get("invoicingAmount"))
    if total > money(contracts[0].get("invoiceAmountRemain")):
        raise CTCError("保存前合同剩余开票额度不足，请重新生成提案")

    refreshed = refresh_selected_items(client, payload.get("invoiceApplySaveOrderItemDTOList") or [])
    payload["invoiceApplySaveOrderItemDTOList"] = refreshed
    confirm_receipt = int(main.get("ifConfirmedReceipt") or 0) == 1
    recalculated = compute_split(client, refreshed, confirm_receipt, total)
    old_split = main.get("splitItemList") or []
    new_split = recalculated.get("splitItemList") or []
    if split_signature(old_split) != split_signature(new_split):
        raise CTCError("保存前系统拆分结果已变化，请重新生成提案并让用户再次确认")
    validate_payload(payload, allowed)
    application_code = client.post("/admin-api/invoice/save", payload)
    if not application_code:
        raise CTCError("保存接口未返回新申请编号")
    if str(application_code) == source_code:
        raise CTCError("保存接口返回了源申请编号，已停止")
    return {
        "ok": True,
        "stage": "DRAFT_SAVED",
        "canProceed": False,
        "nextAction": ACTION_STOP,
        "instruction": "草稿已保存。报告新申请编号和 DRAFT 状态，然后停止；不要提交审批。",
        "applicationCode": application_code,
        "status": "DRAFT",
        "statusLabel": "草稿",
        "contractNo": basic.get("contractNo"),
        "sourceApplicationCode": source_code,
    }


def build_clone_payload(
    client: CTCClient,
    bundle: Mapping[str, Any],
    contract: Mapping[str, Any],
    current: Mapping[str, Any],
) -> Tuple[Dict[str, Any], str]:
    """Clone source invoice into a new draft payload with suggested amounts."""
    basic = copy.deepcopy(dict(bundle["basic"]))
    main = copy.deepcopy(dict(bundle["main"]))
    allowed = bundle["allowedBillingTypes"]

    billing_type = str(basic.get("billingType") or "P")
    if billing_type not in allowed:
        billing_type = allowed[0] if allowed else "P"

    for key in ("applicationCode", "id", "instanceId"):
        basic.pop(key, None)

    contract_title = str(contract.get("contractTitle") or "")
    billing_label = BILLING_TYPE_LABELS.get(billing_type, billing_type)
    date_str = dt.datetime.now().strftime("%Y%m%d")
    application_title = f"{contract_title}-{billing_label}-{date_str}"

    basic["applicationTitle"] = application_title
    basic["billingType"] = billing_type
    basic["applicationTime"] = dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
    basic["applicantItcode"] = current["itcode"]
    basic["applicantName"] = current["realName"]

    remaining = money(contract.get("invoiceAmountRemain"))
    selected: List[Dict[str, Any]] = []
    for item in bundle["orderItems"]:
        suggestion = min(money(item.get("invoicingAmount")), money(item.get("waitMakeInvoice")))
        if suggestion > 0:
            cloned = copy.deepcopy(dict(item))
            cloned["invoicingAmount"] = json_number(suggestion)
            cloned["selected"] = True
            selected.append(cloned)

    if not selected:
        raise CTCError("源发票销售明细建议金额均为 0,无法克隆")

    total = sum((money(item.get("invoicingAmount")) for item in selected), decimal.Decimal("0"))
    if total > remaining:
        ratio = remaining / total
        for item in selected:
            item["invoicingAmount"] = json_number(money(item.get("invoicingAmount")) * ratio)
        total = remaining

    source_lines = main.pop("invoiceApplyItemList", None)
    if source_lines is None:
        source_lines = main.get("invoiceApplyItemSaveList") or []
    scaled_lines, _ = scale_invoice_lines(source_lines, total)

    for key in (
        "applicationCode", "id", "instanceId", "invoiceReturnAmount", "invoiceUrl",
        "preSystemInvoiceCode", "systemInvoiceCode",
    ):
        main.pop(key, None)
    main["invoicingDate"] = None
    main["invoiceOutsideNumber"] = ""
    main["invoiceNumber"] = ""
    main["mailingExpressDelivery"] = ""
    main["billingType"] = billing_type
    main["invoicingAmount"] = json_number(total)
    main["ifConfirmedReceipt"] = 0
    main["confirmedReceiptAmount"] = None
    main["invoiceApplyItemSaveList"] = scaled_lines
    main["salesInfoServerSystems"] = sorted(
        {str(item.get("serverSystem")) for item in selected if item.get("serverSystem")}
    )

    split = compute_split(client, selected, False, total)
    normalized_split = normalize_split_items(split.get("splitItemList") or [])
    main["splitItemList"] = normalized_split
    main["hasPreOpeningAmount"] = 1 if money(split.get("preOpeningAmount")) > 0 else 0

    payload: Dict[str, Any] = {
        "invoiceApplySaveOrderItemDTOList": selected,
        "invoiceApplySaveBasicReqDTO": basic,
        "invoiceApplySaveMainReqDTO": main,
        "invoiceSaveFileReqDTOList": [],
        "invoiceScanFiles": [],
        "invoiceRelatedFiles": [],
        "deliverFiles": [],
        "deliverRelatedFiles": [],
        "preOpeningFiles": [],
        "applicationCode": "",
    }
    return payload, application_title


def build_minimal_payload(
    client: CTCClient,
    contract_no: str,
    contract: Mapping[str, Any],
    current: Mapping[str, Any],
) -> Tuple[Dict[str, Any], str]:
    """Build a draft payload from contract trade info when no source invoice exists."""
    trade = client.get(
        "/admin-api/contract/contractInvoiceTradeInfo", {"contractNo": contract_no}
    ) or {}

    self_legal = str(trade.get("selfLegalCode") or "")
    allowed = legal_billing_types(client, self_legal) if self_legal else []
    billing_type = allowed[0] if allowed else "P"

    contract_title = str(
        contract.get("contractTitle") or trade.get("contractTitle") or ""
    )
    billing_label = BILLING_TYPE_LABELS.get(billing_type, billing_type)
    date_str = dt.datetime.now().strftime("%Y%m%d")
    application_title = f"{contract_title}-{billing_label}-{date_str}"

    basic: Dict[str, Any] = {
        "contractNo": contract_no,
        "contractName": contract_title,
        "applicationTitle": application_title,
        "billingType": billing_type,
        "applicationTime": dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S"),
        "applicantItcode": current["itcode"],
        "applicantName": current["realName"],
        "currency": trade.get("currency") or "CNY",
        "taxRate": trade.get("taxRate") or "TAX_6",
        "selfLegalCode": self_legal,
        "selfLegalName": trade.get("selfLegalName"),
        "customerNo": trade.get("customerNo"),
        "customerName": trade.get("customerName") or contract.get("customerName"),
        "salesmanItcode": current["itcode"],
        "salesmanName": current["realName"],
        "invoiceSystem": "CTC",
    }
    for key in ("platformName", "platformCode", "exchangeRate"):
        if trade.get(key):
            basic[key] = trade[key]

    orders = client.post(
        "/admin-api/order/orderInvoiceList",
        {"contractNo": contract_no, "current": 1, "size": 100},
    ) or []
    sale_numbers = [str(o.get("saleInfoNumber")) for o in orders if o.get("saleInfoNumber")]
    if not sale_numbers:
        raise CTCError("合同下没有可开票的销售明细")

    items = client.post(
        "/admin-api/order/orderItemInvoiceList",
        {
            "saleInfoNumber": sale_numbers,
            "saleInfoNumberInput": "",
            "invoiceApplyType": "INVOICING",
        },
    ) or []

    remaining = money(contract.get("invoiceAmountRemain"))
    selected: List[Dict[str, Any]] = []
    for item in items:
        wait = money(item.get("waitMakeInvoice"))
        if wait > 0:
            cloned = copy.deepcopy(dict(item))
            item_id = str(item.get("id") or item.get("itemId") or "")
            cloned["itemId"] = item_id
            cloned.pop("id", None)
            cloned["invoicingAmount"] = json_number(min(wait, remaining))
            cloned["selected"] = True
            selected.append(cloned)

    if not selected:
        raise CTCError("合同下销售明细剩余开票额度均为 0")

    total = sum(
        (money(item.get("invoicingAmount")) for item in selected), decimal.Decimal("0")
    )
    if total > remaining:
        ratio = remaining / total
        for item in selected:
            item["invoicingAmount"] = json_number(money(item.get("invoicingAmount")) * ratio)
        total = remaining

    invoice_item: Dict[str, Any] = {
        "invoiceProductName": "服务费",
        "productNumber": 1,
        "productUnit": "项",
        "taxRate": basic.get("taxRate"),
        "totalAmount": json_number(total),
        "description": application_title,
    }

    split = compute_split(client, selected, False, total)
    normalized_split = normalize_split_items(split.get("splitItemList") or [])

    main: Dict[str, Any] = {
        "billingType": billing_type,
        "invoicingAmount": json_number(total),
        "ifConfirmedReceipt": 0,
        "confirmedReceiptAmount": None,
        "invoicingDate": None,
        "invoiceOutsideNumber": "",
        "invoiceNumber": "",
        "mailingExpressDelivery": "",
        "invoiceTitle": trade.get("customerName") or contract.get("customerName") or "",
        "headingType": "单位",
        "invoiceApplyItemSaveList": [invoice_item],
        "splitItemList": normalized_split,
        "hasPreOpeningAmount": 1 if money(split.get("preOpeningAmount")) > 0 else 0,
        "salesInfoServerSystems": sorted(
            {str(item.get("serverSystem")) for item in selected if item.get("serverSystem")}
        ),
    }

    payload: Dict[str, Any] = {
        "invoiceApplySaveOrderItemDTOList": selected,
        "invoiceApplySaveBasicReqDTO": basic,
        "invoiceApplySaveMainReqDTO": main,
        "invoiceSaveFileReqDTOList": [],
        "invoiceScanFiles": [],
        "invoiceRelatedFiles": [],
        "deliverFiles": [],
        "deliverRelatedFiles": [],
        "preOpeningFiles": [],
        "applicationCode": "",
    }
    return payload, application_title


def choose_total_amount_item(
    order_items: Sequence[Mapping[str, Any]], total: decimal.Decimal,
    selected_item_id: str = "",
) -> List[Dict[str, Any]]:
    """Apply a user total only when the destination sales detail is unambiguous."""
    available = [
        copy.deepcopy(dict(item))
        for item in order_items
        if money(item.get("waitMakeInvoice")) > 0
    ]
    if total <= 0:
        result: List[Dict[str, Any]] = []
        for item in order_items:
            cloned = copy.deepcopy(dict(item))
            cloned["invoicingAmount"] = "0"
            cloned["selected"] = False
            result.append(cloned)
        return result
    if not available:
        raise CTCError("合同下没有剩余开票额度大于 0 的销售明细")
    if selected_item_id:
        matched = [
            item for item in available
            if str(item.get("itemId") or item.get("id") or "") == selected_item_id
        ]
        if not matched:
            raise CTCError(f"指定的销售明细不存在或当前不可开票：{selected_item_id}")
        available = matched
    if len(available) > 1:
        choices = [
            {
                "itemId": str(item.get("itemId") or item.get("id") or ""),
                "saleInfoNumber": item.get("saleInfoNumber"),
                "productName": item.get("productName"),
                "waitMakeInvoice": item.get("waitMakeInvoice"),
            }
            for item in available
        ]
        raise CTCError(
            "合同存在多条可开票销售明细，不能自行分配总金额；请指定销售明细："
            + json.dumps(choices, ensure_ascii=False)
        )
    selected = available[0]
    remaining = money(selected.get("waitMakeInvoice"))
    if total > remaining:
        raise CTCError(f"本次开票金额 {total} 超过销售明细剩余开票额度 {remaining}")
    selected["itemId"] = str(selected.get("itemId") or selected.get("id") or "")
    selected["invoicingAmount"] = json_number(total)
    selected["selected"] = True
    return [selected]


def parse_ctc_time(value: Any) -> Optional[dt.datetime]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return dt.datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=dt.datetime.now().astimezone().tzinfo
        )
    except ValueError:
        return None


def recent_duplicate_draft(
    client: CTCClient,
    contract_no: str,
    total: decimal.Decimal,
    billing_type: str,
    current_itcode: str,
    user_fields: Mapping[str, Any],
    *,
    window_seconds: int = DUPLICATE_WINDOW_SECONDS,
) -> Optional[Dict[str, Any]]:
    """Return a recent equivalent draft to prevent repeated conversational saves."""
    now = dt.datetime.now().astimezone()
    for row in list_invoice_rows(client, contract_no):
        if str(row.get("invoiceStatus") or "") != "DRAFT":
            continue
        created = parse_ctc_time(row.get("applicationTime"))
        if created is None or abs((now - created).total_seconds()) > window_seconds:
            continue
        if money(row.get("applicationAmount")) != total:
            continue
        code = str(row.get("applicationCode") or "")
        if not code:
            continue
        try:
            edit = client.get("/admin-api/invoice/editData", {"applicationCode": code}) or {}
        except CTCError:
            continue
        basic = edit.get("basicRespDTO") or {}
        main = edit.get("mainRespDTO") or {}
        applicant = str(basic.get("applicantItcode") or "")
        actual_billing = str(basic.get("billingType") or main.get("billingType") or "")
        explicit_matches = all(
            (basic if name in {"applicationTitle", "salesmanItcode", "salesmanName"} else main).get(name)
            == value
            for name, value in user_fields.items()
        )
        if applicant == current_itcode and actual_billing == billing_type and explicit_matches:
            return dict(row)
    return None


def request_fingerprint(
    user_id: str, contract_no: str, total: decimal.Decimal, billing_type: str,
    user_fields: Mapping[str, Any]
) -> str:
    normalized = json.dumps(
        {
            "user": user_id,
            "contractNo": contract_no,
            "totalAmount": compact_money(total),
            "billingType": billing_type,
            "fields": user_fields,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def build_conversation_payload(
    client: CTCClient,
    contract_no: str,
    contract: Mapping[str, Any],
    current: Mapping[str, Any],
    source: Optional[Mapping[str, Any]],
    *,
    total: decimal.Decimal,
    billing_type: str,
    user_fields: Mapping[str, Any],
    sales_item_id: str = "",
) -> Tuple[Dict[str, Any], str, List[str]]:
    """Merge fields using user > contract > defaults > latest history."""
    trade = contract_trade_info(client, contract_no)
    basic = default_basic_req(contract, trade)
    main = default_main_req(str(trade.get("taxRate") or ""))

    allowed = legal_billing_types(client, str(basic.get("selfLegalCode") or ""))
    if allowed:
        # A deterministic system default outranks the historical template.
        basic["billingType"] = allowed[0]
        main["billingType"] = allowed[0]

    # System defaults are already present. History is deliberately the lowest
    # priority and therefore fills only fields still empty after contract data.
    if source:
        fill_missing(basic, source.get("basic") or {})
        # 申请名称后端要求全租户唯一，绝不能复用源发票名称（否则触发"已存在"错误）。
        # 强制清空，由下方时间戳命名逻辑生成全新名称。
        basic["applicationTitle"] = ""
        source_main = copy.deepcopy(dict(source.get("main") or {}))
        # editData 的历史字段名是 invoiceApplyItemList，保存请求字段名是 invoiceApplyItemSaveList。
        # 必须“改名”而非“新增”：pop 掉源字段，避免旧商品行残留进最终 payload 导致重复/错配。
        if "invoiceApplyItemList" in source_main:
            if "invoiceApplyItemSaveList" not in source_main:
                source_main["invoiceApplyItemSaveList"] = source_main.pop("invoiceApplyItemList")
            else:
                source_main.pop("invoiceApplyItemList", None)
        fill_missing(main, source_main)
        # 双重保险：最终 main 里不允许残留历史字段 invoiceApplyItemList。
        main.pop("invoiceApplyItemList", None)

    if billing_type and billing_type not in allowed:
        labels = ", ".join(f"{x}({BILLING_TYPE_LABELS.get(x, x)})" for x in allowed)
        raise CTCError(f"开票类型 {billing_type} 不合法；当前合同可选：{labels or '无'}")
    selected_billing = billing_type or str(basic.get("billingType") or "")
    if not selected_billing and allowed:
        selected_billing = allowed[0]
    if selected_billing == "X" and basic.get("currency") == "CNY":
        raise CTCError("人民币业务不能选择形式发票")

    current_itcode = str(current.get("itcode") or "")
    basic.update(
        {
            "contractNo": contract_no,
            "contractName": contract.get("contractTitle") or basic.get("contractName") or "",
            "billingType": selected_billing,
            "applicationTime": dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S"),
            "applicantItcode": current_itcode,
            "applicantName": current.get("realName") or "",
        }
    )
    main["billingType"] = selected_billing
    main["invoicingAmount"] = json_number(total)
    main["ifConfirmedReceipt"] = 0
    main["confirmedReceiptAmount"] = None

    field_map = {
        "applicationTitle": (basic, "applicationTitle"),
        "salesmanItcode": (basic, "salesmanItcode"),
        "salesmanName": (basic, "salesmanName"),
        "invoiceTitle": (main, "invoiceTitle"),
        "financialTitle": (main, "financialTitle"),
        "creditCode": (main, "creditCode"),
        "accountBank": (main, "accountBank"),
        "accountBankNo": (main, "accountBankNo"),
        "address": (main, "address"),
        "tel": (main, "tel"),
        "customerEmail": (main, "customerEmail"),
        "invoiceEmail": (main, "invoiceEmail"),
        "note": (main, "note"),
        "invoiceNote": (main, "invoiceNote"),
        "mailingLinkman": (main, "mailingLinkman"),
        "mailingPhone": (main, "mailingPhone"),
        "mailingAddress": (main, "mailingAddress"),
    }
    unknown = sorted(set(user_fields) - set(field_map))
    if unknown:
        raise CTCError("不支持的用户字段：" + ", ".join(unknown))
    for name, value in user_fields.items():
        container, key = field_map[name]
        container[key] = value

    if not basic.get("applicationTitle"):
        stamp = dt.datetime.now().strftime("%Y%m%d%H%M%S")
        label = BILLING_TYPE_LABELS.get(selected_billing, selected_billing or "待补充票种")
        basic["applicationTitle"] = f"{basic.get('contractName') or contract_no}-{label}-{stamp}"

    sale_rows = contract_order_invoice_list(client, contract_no)
    sale_numbers = [str(row.get("saleInfoNumber")) for row in sale_rows if row.get("saleInfoNumber")]
    # 合同交易信息可能不带税率(如“无案例编制”类合同 taxRate 为空)，导致后续保存接口 NPE 报 CTC 999。
    # 税率兜底：合同交易信息为空时，回退取销售信息列表里任一条明细的 taxRate(税码,如 TAX_6)。
    # 注意：main.invoiceTaxRate 是 BigDecimal 数值税率字段，不可填入税码字符串，保持 None 即可。
    if not basic.get("taxRate"):
        for row in sale_rows:
            if row.get("taxRate"):
                basic["taxRate"] = str(row["taxRate"])
                for line in main.get("invoiceApplyItemSaveList") or []:
                    line["taxRate"] = str(row["taxRate"])
                break
    details = order_item_details(client, sale_numbers)
    fresh_items = build_order_items(sale_rows, details)
    selected = choose_total_amount_item(fresh_items, total, sales_item_id)

    warnings: List[str] = []
    if total > 0:
        source_lines = []
        if source:
            source_main = source.get("main") or {}
            source_lines = source_main.get("invoiceApplyItemList") or source_main.get("invoiceApplyItemSaveList") or []
        if source_lines:
            lines, ratio = scale_invoice_lines(source_lines, total)
            if ratio is not None:
                warnings.append(f"历史商品/服务行已按比例 {ratio:.8f} 缩放到 {total}。")
        else:
            lines = [{
                "productId": "",
                "invoiceProductName": "",
                "productType": "",
                "productUnit": "",
                "productNumber": 0,
                "taxRate": basic.get("taxRate"),
                "unitPrice": 0,
                "totalAmount": json_number(total),
            }]
            warnings.append("没有可复用的历史商品/服务行，请打开草稿补充开票内容。")
        main["invoiceApplyItemSaveList"] = lines
        split = compute_split(client, selected, False, total)
        main["splitItemList"] = normalize_split_items(split.get("splitItemList") or [])
        main["hasPreOpeningAmount"] = 1 if money(split.get("preOpeningAmount")) > 0 else 0
    else:
        main["invoiceApplyItemSaveList"] = main.get("invoiceApplyItemSaveList") or []
        main["splitItemList"] = []
        warnings.append("未提供开票金额，已创建待补充的空壳草稿。")

    for key in ("applicationCode", "id", "instanceId"):
        basic.pop(key, None)
        main.pop(key, None)
    for key in (
        "invoicingDate", "invoiceOutsideNumber", "invoiceNumber",
        "mailingExpressDelivery", "invoiceReturnAmount", "invoiceUrl",
        "preSystemInvoiceCode", "systemInvoiceCode",
    ):
        main[key] = "" if key not in ("invoiceReturnAmount",) else None

    payload = build_save_payload(basic, main, selected)
    payload["time"] = int(dt.datetime.now().timestamp() * 1000)
    if total > 0:
        validate_payload(payload, allowed)
    return payload, str(basic["applicationTitle"]), warnings


def new_draft(
    client: CTCClient,
    contract_no: str,
    *,
    total_amount: Any = None,
    billing_type: str = "",
    user_fields: Optional[Mapping[str, Any]] = None,
    sales_item_id: str = "",
    duplicate_window: int = DUPLICATE_WINDOW_SECONDS,
) -> Dict[str, Any]:
    """Create one conversational draft with explicit user fields taking priority."""
    if not contract_no.strip():
        raise CTCError("合同号不能为空")

    contracts = exact_contracts(client, contract_no)
    if not contracts:
        raise CTCError(f"合同 {contract_no} 不存在或当前不可开票")
    contract = contracts[0]
    check = contract_invoice_check(client, contract_no)
    if int(check.get("success") or 0) != 1:
        raise CTCError(
            f"合同不可新建开票申请：{check.get('message') or 'invoiceCheck 未通过'}"
        )
    remaining = money(contract.get("invoiceAmountRemain"))
    total = money(total_amount)
    if remaining <= 0:
        raise CTCError(f"合同 {contract_no} 剩余开票额度为 0")
    if total < 0:
        raise CTCError("本次开票金额不能小于 0")
    if total > remaining:
        raise CTCError(f"本次开票金额 {total} 超过合同剩余开票额度 {remaining}")

    current = current_user(client)

    rows = list_invoice_rows(client, contract_no)
    effective = [r for r in rows if r.get("invoiceStatus") == "EFFECTIVE"]
    latest = effective if effective else [r for r in rows if r.get("invoiceStatus") != "DRAFT"]
    latest.sort(key=lambda r: r.get("applicationTime", ""), reverse=True)

    source_code = str(latest[0].get("applicationCode") or "") if latest else ""
    bundle = source_bundle(client, source_code) if source_code else None
    fields = dict(user_fields or {})
    payload, application_title, warnings = build_conversation_payload(
        client,
        contract_no,
        contract,
        current,
        bundle,
        total=total,
        billing_type=billing_type,
        user_fields=fields,
        sales_item_id=sales_item_id,
    )
    actual_billing = str(payload["invoiceApplySaveBasicReqDTO"].get("billingType") or "")
    duplicate = recent_duplicate_draft(
        client,
        contract_no,
        total,
        actual_billing,
        str(current.get("itcode") or ""),
        fields,
        window_seconds=duplicate_window,
    )
    if duplicate:
        code = str(duplicate.get("applicationCode") or "")
        return {
            "ok": True,
            "stage": "DUPLICATE_DRAFT_REUSED",
            "canProceed": False,
            "nextAction": ACTION_STOP,
            "instruction": "检测到短时间内相同草稿，未重复创建；返回已有草稿链接。",
            "applicationCode": code,
            "applicationTitle": duplicate.get("applicationTitle"),
            "status": "DRAFT",
            "statusLabel": "草稿",
            "contractNo": contract_no,
            "sourceApplicationCode": source_code or None,
            "sourceInvoiceFound": bool(source_code),
            "duplicatePrevented": True,
            "draftUrl": f"{client.base_url}/#/invoice/invoiceDetail?applicationCode={urllib.parse.quote(code)}&type=detail",
        }

    application_code = client.post("/admin-api/invoice/save", payload)
    if not application_code:
        raise CTCError("保存接口未返回新申请编号")

    draft_url = (
        f"{client.base_url}/#/invoice/invoiceDetail"
        f"?applicationCode={application_code}&type=detail"
    )

    return {
        "ok": True,
        "stage": "DRAFT_SAVED",
        "canProceed": False,
        "nextAction": ACTION_STOP,
        "instruction": "草稿已保存。展示可点击的发票编号链接和发票名称,然后停止。",
        "applicationCode": application_code,
        "applicationTitle": application_title,
        "status": "DRAFT",
        "statusLabel": "草稿",
        "contractNo": contract_no,
        "sourceApplicationCode": source_code or None,
        "sourceInvoiceFound": bool(source_code),
        "draftUrl": draft_url,
        "warnings": warnings + ([] if source_code else ["未找到历史非草稿发票，请打开链接补充并核对草稿信息。"]),
        "duplicatePrevented": False,
        "requestFingerprint": request_fingerprint(
            str(current.get("itcode") or ""), contract_no, total, actual_billing, fields
        ),
    }


def print_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="CTC 历史发票克隆草稿助手")
    parser.add_argument(
        "--base-url",
        default=os.environ.get("CTC_INVOICE_BASE_URL", DEFAULT_BASE_URL),
    )
    parser.add_argument(
        "--username",
        default=os.environ.get("CTC_INVOICE_USERNAME", DEFAULT_USERNAME),
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=float(os.environ.get("CTC_INVOICE_TIMEOUT", "20")),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("check", help="验证登录并输出脱敏用户信息")

    contracts = subparsers.add_parser("contracts", help="按合同号查询可开票合同")
    contracts.add_argument("contract_no")

    invoices = subparsers.add_parser("invoices", help="按合同号查询全部开票单据")
    invoices.add_argument("contract_no")

    new_cmd = subparsers.add_parser(
        "new", help="按合同号一键新建开票草稿(自动选最新非草稿发票作模板)"
    )
    new_cmd.add_argument("contract_no")
    new_cmd.add_argument("--total-amount", help="用户明确给出的本次开票总金额；未提供则创建待补充草稿")
    new_cmd.add_argument("--billing-type", choices=sorted(BILLING_TYPE_LABELS), default="")
    new_cmd.add_argument("--sales-item-id", default="", help="多条可开票销售明细时由用户明确选择的明细ID")
    new_cmd.add_argument(
        "--field", action="append", default=[], metavar="NAME=JSON",
        help="用户明确字段；可重复，例如 invoiceTitle=\"客户抬头\"",
    )
    new_cmd.add_argument("--duplicate-window", type=int, default=DUPLICATE_WINDOW_SECONDS)

    inspect = subparsers.add_parser("inspect", help="读取源发票、合法票种和额度")
    inspect.add_argument("application_code")

    prepare = subparsers.add_parser("prepare", help="生成待最终确认的草稿提案")
    prepare.add_argument("application_code")
    prepare.add_argument("--billing-type", required=True, choices=sorted(BILLING_TYPE_LABELS))
    prepare.add_argument("--amount", action="append", default=[], metavar="ITEM_ID=AMOUNT")
    prepare.add_argument("--use-suggested-amounts", action="store_true")
    prepare.add_argument("--confirm-receipt", required=True, choices=("yes", "no"))
    prepare.add_argument("--title", required=True)
    prepare.add_argument("--salesman", choices=("source", "current"), default="source")
    prepare.add_argument("--set", dest="set_values", action="append", default=[], metavar="PATH=JSON")
    prepare.add_argument("--output", type=pathlib.Path)

    save = subparsers.add_parser("save", help="最终复核后保存草稿（唯一写操作）")
    save.add_argument("proposal", type=pathlib.Path)
    save.add_argument("--confirm-source", required=True)
    return parser


def dispatch(client: CTCClient, args: argparse.Namespace) -> Any:
    if args.command == "check":
        user = current_user(client)
        return {
            "ok": True,
            "stage": "CHECK_OK",
            "canProceed": True,
            "nextAction": ACTION_ASK_CONTRACT,
            "instruction": "如果用户尚未提供合同号，只询问合同号；不要猜合同号。",
            "baseUrl": client.base_url,
            "username": user["itcode"],
            "displayName": user["realName"],
            "menu": "#/invoice",
        }
    if args.command == "contracts":
        rows = exact_contracts(client, args.contract_no)
        found = bool(rows)
        return {
            "ok": True,
            "stage": "CONTRACT_FOUND" if found else "CONTRACT_NOT_FOUND",
            "canProceed": found,
            "nextAction": "RUN_INVOICES" if found else ACTION_STOP,
            "instruction": (
                "继续按相同合同号执行 invoices。"
                if found
                else "告诉用户没有找到精确合同号，然后停止；不要模糊匹配。"
            ),
            "contractNo": args.contract_no,
            "count": len(rows),
            "contracts": [contract_view(x) for x in rows],
        }
    if args.command == "new":
        fields: Dict[str, Any] = {}
        for raw in args.field:
            name, value = parse_override(raw)
            if "." in name:
                raise CTCError("--field 只接受字段名，不接受对象路径")
            if name in fields and fields[name] != value:
                raise CTCError(f"同一字段出现多个不同值：{name}")
            fields[name] = value
        return new_draft(
            client,
            args.contract_no,
            total_amount=args.total_amount,
            billing_type=args.billing_type,
            user_fields=fields,
            sales_item_id=args.sales_item_id,
            duplicate_window=max(0, args.duplicate_window),
        )
    if args.command == "invoices":
        contracts = exact_contracts(client, args.contract_no)
        rows = list_invoice_rows(client, args.contract_no)
        if not contracts and not rows:
            raise CTCError(f"未找到精确合同号或开票记录：{args.contract_no}")
        eligible = bool(contracts)
        can_proceed = eligible and bool(rows)
        if can_proceed:
            stage = "INVOICE_CANDIDATES"
            instruction = "列出 invoices；必须让用户明确选择一个 applicationCode，不得代选。"
        elif not eligible:
            stage = "CONTRACT_NOT_ELIGIBLE"
            instruction = "合同当前不可新建开票申请。说明原因并停止。"
        else:
            stage = "NO_SOURCE_INVOICE"
            instruction = "合同下没有可作为模板的开票单据。说明原因并停止。"
        return {
            "ok": True,
            "stage": stage,
            "canProceed": can_proceed,
            "nextAction": ACTION_SELECT_SOURCE if can_proceed else ACTION_STOP,
            "instruction": instruction,
            "contract": contract_view(contracts[0]) if contracts else {"contractNo": args.contract_no},
            "eligibleForNewInvoice": eligible,
            "selectionRequired": can_proceed,
            "candidateApplicationCodes": [row.get("applicationCode") for row in rows],
            "count": len(rows),
            "invoices": [candidate_view(row) for row in rows],
        }
    if args.command == "inspect":
        return inspect_view(source_bundle(client, args.application_code))
    if args.command == "prepare":
        proposal = build_proposal(client, args)
        if args.output:
            write_secure_json(args.output, proposal)
            return {
                "ok": True,
                "stage": "PROPOSAL_READY",
                "canProceed": True,
                "nextAction": ACTION_CONFIRM_SAVE,
                "instruction": proposal["instruction"],
                "proposalFile": str(args.output.resolve()),
                "sourceApplicationCode": proposal["sourceApplicationCode"],
                "preview": proposal["preview"],
                "warnings": proposal["warnings"],
                "requiresFinalConfirmation": True,
                "requiredConfirmationText": FINAL_CONFIRMATION_TEXT,
                "saveArguments": {
                    "proposal": str(args.output.resolve()),
                    "confirmSource": proposal["sourceApplicationCode"],
                },
            }
        return proposal
    if args.command == "save":
        return save_proposal(client, read_proposal(args.proposal), args.confirm_source)
    raise CTCError(f"未知命令：{args.command}")


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        token = os.environ.get("CTC_INVOICE_TOKEN") or None
        password = None if token else resolve_password(args.username)
        client = CTCClient(
            args.base_url,
            args.username,
            password,
            args.timeout,
            token=token,
        )
        result = dispatch(client, args)
        print_json(result)
        return 0
    except CTCError as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "stage": "ERROR",
                    "canProceed": False,
                    "nextAction": ACTION_STOP,
                    "instruction": "把 error 原文告诉用户，然后停止当前流程；不要猜值或继续执行下一命令。",
                    "error": str(exc),
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
