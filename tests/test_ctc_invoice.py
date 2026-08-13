#!/usr/bin/env python3
"""Isolated regression scenarios for the CTC invoice-draft skill.

No test in this file connects to CTC.  The only save endpoint used here is a
recording fake, so the suite cannot create real draft data.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import decimal
import importlib.util
import io
import json
import os
import pathlib
import stat
import sys
import tempfile
import unittest
from unittest import mock


ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ctc_invoice.py"
SPEC = importlib.util.spec_from_file_location("ctc_invoice", SCRIPT)
assert SPEC and SPEC.loader
ctc = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = ctc
SPEC.loader.exec_module(ctc)


class RecordingClient:
    def __init__(self, *, base_url: str = ctc.DEFAULT_BASE_URL) -> None:
        self.base_url = base_url
        self.username = "tester"
        self.post_calls = []
        self.get_calls = []
        self.post_handler = None
        self.get_handler = None

    def post(self, path, body):
        self.post_calls.append((path, copy.deepcopy(body)))
        if self.post_handler:
            return self.post_handler(path, body)
        raise AssertionError(f"unexpected POST {path}")

    def get(self, path, params=None):
        self.get_calls.append((path, copy.deepcopy(params)))
        if self.get_handler:
            return self.get_handler(path, params)
        raise AssertionError(f"unexpected GET {path}")


def make_order(
    item_id="I-1",
    *,
    amount=100,
    wait_make=120,
    wait_confirm=120,
    sale_number="S-1",
):
    return {
        "itemId": item_id,
        "saleInfoNumber": sale_number,
        "productName": "实施服务",
        "serverSystem": "ERP",
        "taxRate": 0.06,
        "invoicingAmount": amount,
        "waitMakeInvoice": wait_make,
        "waitConfirmIncome": wait_confirm,
    }


def make_bundle():
    return {
        "applicationCode": "FP-SOURCE-1",
        "edit": {},
        "detail": {
            "invoiceApplyDetailInfo": {
                "invoiceType": "CONVENTION",
                "splitItemRespDTOList": [
                    {"invoiceType": "CONVENTION", "itemAmount": 100}
                ],
            }
        },
        "basic": {
            "applicationCode": "FP-SOURCE-1",
            "id": "OLD-BASIC-ID",
            "instanceId": "OLD-FLOW-ID",
            "contractNo": "HT-1",
            "contractName": "测试合同",
            "applicationTitle": "源发票",
            "billingType": "Z",
            "selfLegalCode": "LEGAL-1",
            "currency": "CNY",
            "platformName": "上海",
            "taxRate": 0.06,
            "invoiceSystem": "ERP",
            "salesmanItcode": "sales-a",
            "salesmanName": "销售甲",
        },
        "main": {
            "applicationCode": "FP-SOURCE-1",
            "id": "OLD-MAIN-ID",
            "instanceId": "OLD-FLOW-ID",
            "billingType": "Z",
            "invoicingAmount": 100,
            "ifConfirmedReceipt": 0,
            "confirmedReceiptAmount": None,
            "invoiceTitle": "某客户",
            "headingType": "ENTERPRISE",
            "creditCode": "CREDIT",
            "invoiceNumber": "OLD-INVOICE-NUMBER",
            "invoiceOutsideNumber": "OLD-OUTSIDE-NUMBER",
            "systemInvoiceCode": "OLD-SYSTEM-CODE",
            "invoiceApplyItemList": [
                {
                    "invoiceProductName": "实施服务",
                    "productNumber": 1,
                    "unitPrice": 100,
                    "totalAmount": 100,
                }
            ],
        },
        "orderItems": [make_order()],
        "files": [{"id": "OLD-FILE"}],
        "contract": {
            "contractNo": "HT-1",
            "contractTitle": "测试合同",
            "customerName": "某客户",
            "contractTotalAmount": 1000,
            "invoiceAmountRemain": 500,
            "receiveAmountRemain": 500,
        },
        "allowedBillingTypes": ["Z", "P"],
    }


def make_payload():
    return {
        "applicationCode": "",
        "invoiceApplySaveOrderItemDTOList": [make_order()],
        "invoiceApplySaveBasicReqDTO": {
            "contractNo": "HT-1",
            "billingType": "Z",
            "currency": "CNY",
            "selfLegalCode": "LEGAL-1",
            "platformName": "上海",
        },
        "invoiceApplySaveMainReqDTO": {
            "billingType": "Z",
            "invoicingAmount": 100,
            "ifConfirmedReceipt": 0,
            "confirmedReceiptAmount": None,
            "invoiceTitle": "某客户",
            "invoiceApplyItemSaveList": [
                {
                    "invoiceProductName": "实施服务",
                    "productNumber": 1,
                    "totalAmount": 100,
                }
            ],
            "splitItemList": [
                {
                    "saleInfoNumber": "S-1",
                    "invoiceType": "CONVENTION",
                    "itemAmount": 100,
                }
            ],
        },
    }


def make_args(**overrides):
    values = {
        "application_code": "FP-SOURCE-1",
        "billing_type": "Z",
        "amount": ["I-1=80"],
        "use_suggested_amounts": False,
        "confirm_receipt": "no",
        "title": "新开票草稿",
        "salesman": "source",
        "set_values": [],
        "output": None,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def make_proposal():
    return {
        "schema": ctc.PROPOSAL_SCHEMA,
        "baseUrl": ctc.DEFAULT_BASE_URL,
        "sourceApplicationCode": "FP-SOURCE-1",
        "contractNo": "HT-1",
        "payload": make_payload(),
    }


class ContractAndCandidateScenarios(unittest.TestCase):
    def test_01_exact_contract_filter_rejects_partial_match(self):
        client = RecordingClient()
        client.post_handler = lambda path, body: {
            "result": [
                {"contractNo": "HT-1", "contractTitle": "精确"},
                {"contractNo": "HT-10", "contractTitle": "相似"},
            ]
        }
        rows = ctc.exact_contracts(client, "HT-1")
        self.assertEqual([row["contractTitle"] for row in rows], ["精确"])

    def test_02_blank_contract_number_is_rejected_before_api_call(self):
        client = RecordingClient()
        with self.assertRaisesRegex(ctc.CTCError, "合同号不能为空"):
            ctc.exact_contracts(client, "   ")
        self.assertEqual(client.post_calls, [])

    def test_03_invoice_query_paginates_and_filters_wrong_rows(self):
        client = RecordingClient()

        def post(path, body):
            if body["current"] == 1:
                return {
                    "total": 3,
                    "result": [
                        {"contractNo": "HT-1", "applicationType": "INVOICING", "applicationCode": "F1"},
                        {"contractNo": "HT-OTHER", "applicationType": "INVOICING", "applicationCode": "BAD"},
                    ],
                }
            return {
                "total": 3,
                "result": [
                    {"contractNo": "HT-1", "applicationType": "INVOICING", "applicationCode": "F2"}
                ],
            }

        client.post_handler = post
        rows = ctc.list_invoice_rows(client, "HT-1")
        self.assertEqual([row["applicationCode"] for row in rows], ["F1", "F2"])
        self.assertEqual([call[1]["current"] for call in client.post_calls], [1, 2])

    def test_04_candidate_view_translates_status_and_invoice_mode(self):
        view = ctc.candidate_view(
            {
                "applicationCode": "F1",
                "invoiceStatus": "EFFECTIVE",
                "invoiceType": "PRE_OPENING",
            }
        )
        self.assertEqual(view["statusLabel"], "已生效")
        self.assertEqual(view["invoiceModeLabel"], "预开")

    def test_05_invoice_dispatch_requires_explicit_user_selection(self):
        args = argparse.Namespace(command="invoices", contract_no="HT-1")
        with mock.patch.object(ctc, "exact_contracts", return_value=[{"contractNo": "HT-1"}]), mock.patch.object(
            ctc,
            "list_invoice_rows",
            return_value=[
                {"contractNo": "HT-1", "applicationType": "INVOICING", "applicationCode": "F1"},
                {"contractNo": "HT-1", "applicationType": "INVOICING", "applicationCode": "F2"},
            ],
        ):
            result = ctc.dispatch(RecordingClient(), args)
        self.assertTrue(result["canProceed"])
        self.assertTrue(result["selectionRequired"])
        self.assertEqual(result["nextAction"], ctc.ACTION_SELECT_SOURCE)
        self.assertEqual(result["candidateApplicationCodes"], ["F1", "F2"])

    def test_06_historical_invoices_do_not_override_ineligible_contract(self):
        args = argparse.Namespace(command="invoices", contract_no="HT-1")
        with mock.patch.object(ctc, "exact_contracts", return_value=[]), mock.patch.object(
            ctc,
            "list_invoice_rows",
            return_value=[{"contractNo": "HT-1", "applicationType": "INVOICING", "applicationCode": "F1"}],
        ):
            result = ctc.dispatch(RecordingClient(), args)
        self.assertEqual(result["stage"], "CONTRACT_NOT_ELIGIBLE")
        self.assertFalse(result["canProceed"])
        self.assertEqual(result["nextAction"], ctc.ACTION_STOP)

    def test_07_contract_without_source_invoice_stops(self):
        args = argparse.Namespace(command="invoices", contract_no="HT-1")
        with mock.patch.object(ctc, "exact_contracts", return_value=[{"contractNo": "HT-1"}]), mock.patch.object(
            ctc, "list_invoice_rows", return_value=[]
        ):
            result = ctc.dispatch(RecordingClient(), args)
        self.assertEqual(result["stage"], "NO_SOURCE_INVOICE")
        self.assertFalse(result["canProceed"])

    def test_08_unknown_contract_and_no_history_is_an_error(self):
        args = argparse.Namespace(command="invoices", contract_no="HT-NOT-FOUND")
        with mock.patch.object(ctc, "exact_contracts", return_value=[]), mock.patch.object(
            ctc, "list_invoice_rows", return_value=[]
        ):
            with self.assertRaisesRegex(ctc.CTCError, "未找到精确合同号"):
                ctc.dispatch(RecordingClient(), args)


class InspectionAndAmountScenarios(unittest.TestCase):
    def test_09_ready_source_returns_fixed_next_action_and_questions(self):
        result = ctc.inspect_view(make_bundle())
        self.assertEqual(result["stage"], "SOURCE_READY")
        self.assertTrue(result["canProceed"])
        self.assertEqual(result["nextAction"], ctc.ACTION_CONFIRM_OPTIONS)
        self.assertEqual(
            [item["field"] for item in result["requiredUserInputs"]],
            ["billingType", "amounts", "confirmReceipt", "applicationTitle", "salesman", "adjustments"],
        )

    def test_10_incomplete_source_has_explicit_blockers(self):
        bundle = make_bundle()
        bundle["main"]["invoiceApplyItemList"] = []
        bundle["allowedBillingTypes"] = []
        bundle["orderItems"][0]["waitMakeInvoice"] = 0
        result = ctc.inspect_view(bundle)
        self.assertEqual(result["stage"], "SOURCE_BLOCKED")
        self.assertFalse(result["canProceed"])
        self.assertEqual(len(result["blockers"]), 3)
        self.assertEqual(result["nextAction"], ctc.ACTION_STOP)

    def test_11_source_attachments_are_warned_but_never_copied(self):
        result = ctc.inspect_view(make_bundle())
        self.assertTrue(any("1 个附件" in warning for warning in result["warnings"]))
        self.assertTrue(result["canProceed"])

    def test_12_nan_and_infinity_are_rejected_as_amounts(self):
        for value in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(value=value), self.assertRaisesRegex(ctc.CTCError, "不是有限数字"):
                ctc.to_decimal(value)

    def test_13_amount_arguments_round_to_cents(self):
        parsed = ctc.parse_amount_arguments(["I-1=10.005", "I-2=2"])
        self.assertEqual(parsed["I-1"], decimal.Decimal("10.01"))
        self.assertEqual(parsed["I-2"], decimal.Decimal("2.00"))

    def test_14_malformed_duplicate_and_nonpositive_amounts_stop(self):
        cases = (["bad"], ["I-1=1", "I-1=2"], ["I-1=0"])
        for values in cases:
            with self.subTest(values=values), self.assertRaises(ctc.CTCError):
                ctc.parse_amount_arguments(values)

    def test_15_suggested_amount_is_minimum_of_source_and_current_quota(self):
        rows = ctc.suggested_amounts(
            [
                make_order("I-1", amount=100, wait_make=80),
                make_order("I-2", amount=30, wait_make=70),
                make_order("I-3", amount=20, wait_make=-1),
            ]
        )
        self.assertEqual([row["suggestedAmount"] for row in rows], [80.0, 30.0, 0.0])

    def test_16_use_suggested_selects_only_positive_items(self):
        selected, warnings = ctc.choose_order_items(
            [make_order("I-1", amount=100, wait_make=80), make_order("I-2", amount=10, wait_make=0)],
            {},
            True,
        )
        self.assertEqual([item["itemId"] for item in selected], ["I-1"])
        self.assertEqual(selected[0]["invoicingAmount"], 80.0)
        self.assertEqual(len(warnings), 1)

    def test_17_unknown_or_over_quota_item_amount_stops(self):
        cases = (
            ({"MISSING": decimal.Decimal("1")}, "不存在销售明细"),
            ({"I-1": decimal.Decimal("121")}, "超过剩余开票额度"),
        )
        for amounts, message in cases:
            with self.subTest(amounts=amounts), self.assertRaisesRegex(ctc.CTCError, message):
                ctc.choose_order_items([make_order()], amounts, False)

    def test_18_explicit_and_suggested_amount_modes_are_mutually_exclusive(self):
        with self.assertRaisesRegex(ctc.CTCError, "不能和 --amount 同时使用"):
            ctc.choose_order_items(
                [make_order()], {"I-1": decimal.Decimal("10")}, True
            )


class TransformationAndValidationScenarios(unittest.TestCase):
    def test_19_multiple_invoice_lines_scale_and_preserve_exact_cent_total(self):
        lines, ratio = ctc.scale_invoice_lines(
            [
                {"invoiceProductName": "A", "productNumber": 2, "totalAmount": 60},
                {"invoiceProductName": "B", "productNumber": 1, "totalAmount": 40},
            ],
            decimal.Decimal("33.33"),
        )
        self.assertEqual(sum(ctc.money(row["totalAmount"]) for row in lines), decimal.Decimal("33.33"))
        self.assertEqual(lines[0]["unitPrice"], 10.0)
        self.assertIsNotNone(ratio)

    def test_20_missing_zero_source_or_nonpositive_target_cannot_scale(self):
        cases = (
            ([], decimal.Decimal("1")),
            ([{"totalAmount": 0}], decimal.Decimal("1")),
            ([{"totalAmount": 1}], decimal.Decimal("0")),
        )
        for lines, target in cases:
            with self.subTest(lines=lines, target=target), self.assertRaises(ctc.CTCError):
                ctc.scale_invoice_lines(lines, target)

    def test_21_safe_override_can_change_note(self):
        payload = make_payload()
        ctc.set_path(payload, "invoiceApplySaveMainReqDTO.invoiceNote", "客户备注")
        self.assertEqual(payload["invoiceApplySaveMainReqDTO"]["invoiceNote"], "客户备注")

    def test_22_critical_override_is_blocked(self):
        payload = make_payload()
        for path in (
            "applicationCode",
            "invoiceApplySaveBasicReqDTO.contractNo",
            "invoiceApplySaveBasicReqDTO.applicantItcode",
            "invoiceApplySaveBasicReqDTO.id",
            "invoiceApplySaveMainReqDTO.applicationCode",
            "invoiceApplySaveMainReqDTO.invoiceNumber",
            "invoiceApplySaveMainReqDTO.invoicingAmount",
            "invoiceApplySaveOrderItemDTOList.0.invoicingAmount",
            "invoiceRelatedFiles",
        ):
            with self.subTest(path=path), self.assertRaisesRegex(ctc.CTCError, "禁止"):
                ctc.set_path(payload, path, "tampered")

    def test_23_valid_payload_passes_all_amount_checks(self):
        ctc.validate_payload(make_payload(), ["Z", "P"])

    def test_24_illegal_billing_and_cny_proforma_are_rejected(self):
        illegal = make_payload()
        illegal["invoiceApplySaveBasicReqDTO"]["billingType"] = "A"
        illegal["invoiceApplySaveMainReqDTO"]["billingType"] = "A"
        with self.assertRaisesRegex(ctc.CTCError, "不在合法票种"):
            ctc.validate_payload(illegal, ["Z"])

        proforma = make_payload()
        proforma["invoiceApplySaveBasicReqDTO"]["billingType"] = "X"
        proforma["invoiceApplySaveMainReqDTO"]["billingType"] = "X"
        with self.assertRaisesRegex(ctc.CTCError, "人民币业务"):
            ctc.validate_payload(proforma, ["X"])

    def test_25_order_line_and_split_total_mismatches_are_each_rejected(self):
        paths = (
            ("invoiceApplySaveOrderItemDTOList", 0, "invoicingAmount"),
            ("invoiceApplySaveMainReqDTO", "invoiceApplyItemSaveList", 0, "totalAmount"),
            ("invoiceApplySaveMainReqDTO", "splitItemList", 0, "itemAmount"),
        )
        for path in paths:
            payload = make_payload()
            current = payload
            for part in path[:-1]:
                current = current[part]
            current[path[-1]] = 99
            with self.subTest(path=path), self.assertRaises(ctc.CTCError):
                ctc.validate_payload(payload, ["Z"])

    def test_26_confirmed_receipt_must_equal_total_and_fit_quota(self):
        wrong_total = make_payload()
        wrong_total["invoiceApplySaveMainReqDTO"].update(
            {"ifConfirmedReceipt": 1, "confirmedReceiptAmount": 99}
        )
        with self.assertRaisesRegex(ctc.CTCError, "必须等于"):
            ctc.validate_payload(wrong_total, ["Z"])

        no_quota = make_payload()
        no_quota["invoiceApplySaveMainReqDTO"].update(
            {"ifConfirmedReceipt": 1, "confirmedReceiptAmount": 100}
        )
        no_quota["invoiceApplySaveOrderItemDTOList"][0]["waitConfirmIncome"] = 50
        with self.assertRaisesRegex(ctc.CTCError, "超过剩余确收额度"):
            ctc.validate_payload(no_quota, ["Z"])

    def test_27_completion_warnings_cover_electronic_paper_preopen_and_lines(self):
        electronic = make_payload()
        electronic["invoiceApplySaveBasicReqDTO"]["billingType"] = "E"
        electronic["invoiceApplySaveMainReqDTO"].update(
            {"billingType": "E", "invoiceTitle": "", "customerEmail": ""}
        )
        warnings = ctc.completion_warnings(electronic)
        self.assertTrue(any("抬头为空" in item for item in warnings))
        self.assertTrue(any("客户邮箱为空" in item for item in warnings))

        paper = make_payload()
        paper["invoiceApplySaveBasicReqDTO"]["platformName"] = "北京"
        paper["invoiceApplySaveMainReqDTO"].update(
            {
                "ifSelfCollection": 0,
                "splitItemList": [{"invoiceType": "PRE_OPENING", "itemAmount": 100}],
                "ifPreOpeningClause": None,
                "preOpeningReason": "",
                "invoiceApplyItemSaveList": [{"productNumber": 0, "totalAmount": 100}],
            }
        )
        warnings = ctc.completion_warnings(paper)
        self.assertTrue(any("纸票寄送信息缺少" in item for item in warnings))
        self.assertTrue(any("预开条款" in item for item in warnings))
        self.assertTrue(any("预开原因为空" in item for item in warnings))
        self.assertTrue(any("第 1 行" in item for item in warnings))


class ProposalAndSaveScenarios(unittest.TestCase):
    def test_28_build_proposal_clears_source_ids_and_requires_exact_confirmation(self):
        client = RecordingClient()
        split = {
            "preOpeningAmount": 0,
            "splitItemList": [
                {"saleInfoNumber": "S-1", "invoiceType": "CONVENTION", "itemAmount": 80}
            ],
        }
        with mock.patch.object(ctc, "source_bundle", return_value=make_bundle()), mock.patch.object(
            ctc, "current_user", return_value={"itcode": "tester", "realName": "测试员"}
        ), mock.patch.object(ctc, "compute_split", return_value=split):
            proposal = ctc.build_proposal(client, make_args())

        self.assertEqual(proposal["stage"], "PROPOSAL_READY")
        self.assertEqual(proposal["nextAction"], ctc.ACTION_CONFIRM_SAVE)
        self.assertEqual(proposal["requiredConfirmationText"], "确认保存草稿")
        payload = proposal["payload"]
        basic = payload["invoiceApplySaveBasicReqDTO"]
        main = payload["invoiceApplySaveMainReqDTO"]
        self.assertNotIn("applicationCode", basic)
        self.assertNotIn("id", basic)
        self.assertEqual(basic["applicantItcode"], "tester")
        self.assertEqual(main["invoiceNumber"], "")
        self.assertEqual(main["invoiceOutsideNumber"], "")
        self.assertEqual(payload["invoiceSaveFileReqDTOList"], [])
        self.assertEqual(proposal["preview"]["copiedAttachmentCount"], 0)
        self.assertEqual(proposal["preview"]["totalAmount"], 80.0)

    def test_29_build_proposal_rejects_contract_and_confirmation_quota_overruns(self):
        client = RecordingClient()
        contract_limited = make_bundle()
        contract_limited["contract"]["invoiceAmountRemain"] = 50
        with mock.patch.object(ctc, "source_bundle", return_value=contract_limited):
            with self.assertRaisesRegex(ctc.CTCError, "超过合同剩余开票额度"):
                ctc.build_proposal(client, make_args())

        confirm_limited = make_bundle()
        confirm_limited["orderItems"][0]["waitConfirmIncome"] = 50
        with mock.patch.object(ctc, "source_bundle", return_value=confirm_limited):
            with self.assertRaisesRegex(ctc.CTCError, "超过所选明细剩余确收额度"):
                ctc.build_proposal(client, make_args(confirm_receipt="yes"))

    def test_30_proposal_file_is_private_and_schema_checked(self):
        value = make_proposal()
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "proposal.json"
            ctc.write_secure_json(path, value)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(ctc.read_proposal(path), value)
            path.write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(ctc.CTCError, "schema 不匹配"):
                ctc.read_proposal(path)

    @unittest.skipUnless(hasattr(os, "O_NOFOLLOW"), "platform has no O_NOFOLLOW")
    def test_31_proposal_writer_refuses_symbolic_link_target(self):
        with tempfile.TemporaryDirectory() as directory:
            target = pathlib.Path(directory) / "target.json"
            target.write_text("keep", encoding="utf-8")
            link = pathlib.Path(directory) / "proposal.json"
            link.symlink_to(target)
            with self.assertRaisesRegex(ctc.CTCError, "无法安全写入"):
                ctc.write_secure_json(link, make_proposal())
            self.assertEqual(target.read_text(encoding="utf-8"), "keep")

    def test_32_wrong_source_confirmation_stops_before_any_network_call(self):
        client = RecordingClient()
        with mock.patch.object(ctc, "source_bundle") as source:
            with self.assertRaisesRegex(ctc.CTCError, "完全一致"):
                ctc.save_proposal(client, make_proposal(), "WRONG")
        source.assert_not_called()
        self.assertEqual(client.post_calls, [])

    def test_33_environment_and_contract_tampering_are_rejected(self):
        wrong_env = make_proposal()
        wrong_env["baseUrl"] = "http://wrong.example"
        with self.assertRaisesRegex(ctc.CTCError, "环境"):
            ctc.save_proposal(RecordingClient(), wrong_env, "FP-SOURCE-1")

        wrong_contract = make_proposal()
        wrong_contract["payload"]["invoiceApplySaveBasicReqDTO"]["contractNo"] = "HT-OTHER"
        with self.assertRaisesRegex(ctc.CTCError, "提案合同号不一致"):
            ctc.save_proposal(RecordingClient(), wrong_contract, "FP-SOURCE-1")

    def test_34_changed_system_split_requires_a_new_user_confirmation(self):
        client = RecordingClient()
        proposal = make_proposal()
        changed = {
            "splitItemList": [
                {"saleInfoNumber": "S-1", "invoiceType": "PRE_OPENING", "itemAmount": 100}
            ]
        }
        with mock.patch.object(
            ctc, "source_bundle", return_value={"basic": {"contractNo": "HT-1"}}
        ), mock.patch.object(ctc, "legal_billing_types", return_value=["Z"]), mock.patch.object(
            ctc, "exact_contracts", return_value=[{"invoiceAmountRemain": 500}]
        ), mock.patch.object(
            ctc,
            "refresh_selected_items",
            return_value=proposal["payload"]["invoiceApplySaveOrderItemDTOList"],
        ), mock.patch.object(ctc, "compute_split", return_value=changed):
            with self.assertRaisesRegex(ctc.CTCError, "拆分结果已变化"):
                ctc.save_proposal(client, proposal, "FP-SOURCE-1")
        self.assertFalse(any(path == "/admin-api/invoice/save" for path, _ in client.post_calls))

    def test_35_successful_save_returns_terminal_draft_state(self):
        client = RecordingClient()
        client.post_handler = lambda path, body: "FP-NEW-1" if path == "/admin-api/invoice/save" else None
        proposal = make_proposal()
        same_split = {
            "splitItemList": [
                {"saleInfoNumber": "S-1", "invoiceType": "CONVENTION", "itemAmount": 100}
            ]
        }
        with mock.patch.object(
            ctc, "source_bundle", return_value={"basic": {"contractNo": "HT-1"}}
        ), mock.patch.object(ctc, "legal_billing_types", return_value=["Z"]), mock.patch.object(
            ctc, "exact_contracts", return_value=[{"invoiceAmountRemain": 500}]
        ), mock.patch.object(
            ctc,
            "refresh_selected_items",
            return_value=proposal["payload"]["invoiceApplySaveOrderItemDTOList"],
        ), mock.patch.object(ctc, "compute_split", return_value=same_split):
            result = ctc.save_proposal(client, proposal, "FP-SOURCE-1")
        self.assertEqual(result["applicationCode"], "FP-NEW-1")
        self.assertEqual(result["stage"], "DRAFT_SAVED")
        self.assertFalse(result["canProceed"])
        self.assertEqual(result["nextAction"], ctc.ACTION_STOP)
        self.assertEqual([path for path, _ in client.post_calls], ["/admin-api/invoice/save"])

    def test_36_save_api_returning_source_code_is_rejected(self):
        client = RecordingClient()
        client.post_handler = lambda path, body: "FP-SOURCE-1"
        proposal = make_proposal()
        same_split = {
            "splitItemList": [
                {"saleInfoNumber": "S-1", "invoiceType": "CONVENTION", "itemAmount": 100}
            ]
        }
        with mock.patch.object(
            ctc, "source_bundle", return_value={"basic": {"contractNo": "HT-1"}}
        ), mock.patch.object(ctc, "legal_billing_types", return_value=["Z"]), mock.patch.object(
            ctc, "exact_contracts", return_value=[{"invoiceAmountRemain": 500}]
        ), mock.patch.object(
            ctc,
            "refresh_selected_items",
            return_value=proposal["payload"]["invoiceApplySaveOrderItemDTOList"],
        ), mock.patch.object(ctc, "compute_split", return_value=same_split):
            with self.assertRaisesRegex(ctc.CTCError, "返回了源申请编号"):
                ctc.save_proposal(client, proposal, "FP-SOURCE-1")

    def test_37_cli_error_is_machine_readable_and_forces_stop(self):
        stderr = io.StringIO()
        with mock.patch.object(sys, "argv", [str(SCRIPT), "check"]), mock.patch.object(
            ctc, "resolve_password", return_value="not-a-real-password"
        ), mock.patch.object(ctc, "dispatch", side_effect=ctc.CTCError("测试错误")), contextlib.redirect_stderr(stderr):
            return_code = ctc.main()
        result = json.loads(stderr.getvalue())
        self.assertEqual(return_code, 2)
        self.assertFalse(result["ok"])
        self.assertFalse(result["canProceed"])
        self.assertEqual(result["nextAction"], ctc.ACTION_STOP)
        self.assertEqual(result["error"], "测试错误")

    def test_38_password_prompt_is_disabled_by_default_even_with_tty(self):
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            ctc, "read_keychain_password", return_value=None
        ), mock.patch.object(sys.stdin, "isatty", return_value=True), mock.patch.object(
            ctc.getpass, "getpass", return_value="unexpected"
        ) as getpass_mock:
            with self.assertRaisesRegex(ctc.CTCError, "身份凭证未配置"):
                ctc.resolve_password("tester")
        getpass_mock.assert_not_called()

    def test_39_password_prompt_requires_explicit_opt_in(self):
        with mock.patch.dict(
            os.environ,
            {"CTC_INVOICE_ALLOW_PASSWORD_PROMPT": "1"},
            clear=True,
        ), mock.patch.object(
            ctc, "read_keychain_password", return_value=None
        ), mock.patch.object(sys.stdin, "isatty", return_value=True), mock.patch.object(
            ctc.getpass, "getpass", return_value="terminal-secret"
        ):
            self.assertEqual(ctc.resolve_password("tester"), "terminal-secret")

    def test_40_injected_user_token_skips_login(self):
        client = ctc.CTCClient(
            ctc.DEFAULT_BASE_URL,
            "tester",
            None,
            5,
            token="short-lived-user-token",
        )
        response = mock.MagicMock()
        response.read.return_value = b'{"code":"000","data":{"ok":true}}'
        context = mock.MagicMock()
        context.__enter__.return_value = response
        with mock.patch.object(client, "login") as login_mock, mock.patch.object(
            ctc.urllib.request, "urlopen", return_value=context
        ) as urlopen_mock:
            result = client.get("/admin-api/example")
        login_mock.assert_not_called()
        request = urlopen_mock.call_args.args[0]
        self.assertEqual(request.get_header("Token"), "short-lived-user-token")
        self.assertEqual(result, {"ok": True})

    def test_41_login_without_token_or_password_stops(self):
        client = ctc.CTCClient(ctc.DEFAULT_BASE_URL, "tester", None, 5)
        with self.assertRaisesRegex(ctc.CTCError, "身份凭证未配置"):
            client.login()


class ConversationalDraftScenarios(unittest.TestCase):
    def test_42_fill_missing_preserves_higher_priority_values(self):
        target = {"currency": "CNY", "invoiceTitle": "", "note": "用户备注"}
        ctc.fill_missing(
            target,
            {"currency": "USD", "invoiceTitle": "历史抬头", "note": "历史备注"},
        )
        self.assertEqual(target["currency"], "CNY")
        self.assertEqual(target["invoiceTitle"], "历史抬头")
        self.assertEqual(target["note"], "用户备注")

    def test_43_single_sales_detail_accepts_user_total(self):
        selected = ctc.choose_total_amount_item(
            [make_order(wait_make=1500)], decimal.Decimal("1000")
        )
        self.assertEqual(len(selected), 1)
        self.assertEqual(ctc.money(selected[0]["invoicingAmount"]), decimal.Decimal("1000.00"))
        self.assertTrue(selected[0]["selected"])

    def test_44_multiple_sales_details_require_user_choice(self):
        with self.assertRaisesRegex(ctc.CTCError, "多条可开票销售明细"):
            ctc.choose_total_amount_item(
                [make_order("I-1"), make_order("I-2", sale_number="S-2")],
                decimal.Decimal("100"),
            )

    def test_45_zero_amount_builds_unselected_empty_sales_details(self):
        rows = ctc.choose_total_amount_item([make_order()], decimal.Decimal("0"))
        self.assertEqual(rows[0]["invoicingAmount"], "0")
        self.assertFalse(rows[0]["selected"])

    def test_46_total_cannot_exceed_sales_detail_quota(self):
        with self.assertRaisesRegex(ctc.CTCError, "超过销售明细剩余开票额度"):
            ctc.choose_total_amount_item([make_order(wait_make=999)], decimal.Decimal("1000"))

    def test_47_duplicate_draft_reuses_existing_link_without_save(self):
        client = RecordingClient()
        contract = {"contractNo": "HT-1", "invoiceAmountRemain": 5000}
        payload = make_payload()
        payload["invoiceApplySaveBasicReqDTO"]["billingType"] = "A"
        payload["invoiceApplySaveMainReqDTO"]["billingType"] = "A"
        with mock.patch.object(ctc, "exact_contracts", return_value=[contract]), mock.patch.object(
            ctc, "contract_invoice_check", return_value={"success": 1}
        ), mock.patch.object(
            ctc, "current_user", return_value={"itcode": "tester", "realName": "测试员"}
        ), mock.patch.object(
            ctc, "list_invoice_rows", return_value=[]
        ), mock.patch.object(
            ctc, "build_conversation_payload", return_value=(payload, "新草稿", [])
        ), mock.patch.object(
            ctc,
            "recent_duplicate_draft",
            return_value={"applicationCode": "FP-EXISTING", "applicationTitle": "已有草稿"},
        ):
            result = ctc.new_draft(
                client, "HT-1", total_amount="1000", billing_type="A"
            )
        self.assertEqual(result["stage"], "DUPLICATE_DRAFT_REUSED")
        self.assertTrue(result["duplicatePrevented"])
        self.assertFalse(any(path == "/admin-api/invoice/save" for path, _ in client.post_calls))

    def test_48_cli_new_accepts_total_billing_and_fields(self):
        parser = ctc.build_parser()
        args = parser.parse_args(
            [
                "new", "HT202607070006", "--total-amount", "1000",
                "--billing-type", "A", "--field", 'note="用户备注"',
            ]
        )
        with mock.patch.object(ctc, "new_draft", return_value={"stage": "DRAFT_SAVED"}) as create:
            ctc.dispatch(RecordingClient(), args)
        kwargs = create.call_args.kwargs
        self.assertEqual(kwargs["total_amount"], "1000")
        self.assertEqual(kwargs["billing_type"], "A")
        self.assertEqual(kwargs["user_fields"], {"note": "用户备注"})

    def test_49_conflicting_repeated_cli_field_stops(self):
        parser = ctc.build_parser()
        args = parser.parse_args(
            ["new", "HT-1", "--field", 'note="甲"', "--field", 'note="乙"']
        )
        with self.assertRaisesRegex(ctc.CTCError, "同一字段出现多个不同值"):
            ctc.dispatch(RecordingClient(), args)

    def test_50_duplicate_check_includes_explicit_user_fields(self):
        client = RecordingClient()
        now = ctc.dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
        client.post_handler = lambda path, body: {
            "total": 1,
            "result": [{
                "contractNo": "HT-1", "applicationType": "INVOICING",
                "invoiceStatus": "DRAFT", "applicationCode": "FP-DRAFT",
                "applicationAmount": 100, "applicationTime": now,
            }],
        }
        client.get_handler = lambda path, params: {
            "basicRespDTO": {"applicantItcode": "tester", "billingType": "A"},
            "mainRespDTO": {"billingType": "A", "note": "旧备注"},
        }
        duplicate = ctc.recent_duplicate_draft(
            client, "HT-1", decimal.Decimal("100"), "A", "tester",
            {"note": "新备注"},
        )
        self.assertIsNone(duplicate)

    def test_51_explicit_sales_item_resolves_multiple_detail_ambiguity(self):
        selected = ctc.choose_total_amount_item(
            [make_order("I-1"), make_order("I-2", sale_number="S-2")],
            decimal.Decimal("100"),
            "I-2",
        )
        self.assertEqual([item["itemId"] for item in selected], ["I-2"])

    def test_52_latest_source_prefers_effective_over_other_non_draft(self):
        client = RecordingClient()
        rows = [
            {"contractNo": "HT-1", "applicationType": "INVOICING",
             "applicationCode": "FP-UNDER-BILLING", "invoiceStatus": "UNDER_BILLING",
             "applicationTime": "2026-07-22 16:00:00"},
            {"contractNo": "HT-1", "applicationType": "INVOICING",
             "applicationCode": "FP-EFFECTIVE", "invoiceStatus": "EFFECTIVE",
             "applicationTime": "2026-07-21 10:00:00"},
            {"contractNo": "HT-1", "applicationType": "INVOICING",
             "applicationCode": "FP-DRAFT", "invoiceStatus": "DRAFT",
             "applicationTime": "2026-08-01 10:00:00"},
        ]
        client.post_handler = lambda path, body: {
            "total": len(rows), "result": rows}
        picked = ctc.latest_non_draft_invoice(client, "HT-1")
        # 最新非草稿是 UNDER_BILLING，但应优先选中已生效的 EFFECTIVE。
        self.assertEqual(picked["applicationCode"], "FP-EFFECTIVE")

    def test_53_conversation_payload_renames_not_keeps_source_item_list(self):
        client = RecordingClient()
        source = {
            "basic": {"applicationCode": "FP-SRC", "contractNo": "HT-1",
                       "billingType": "Z", "selfLegalCode": "LEGAL-1",
                       "currency": "CNY", "taxRate": "TAX_13"},
            "main": {
                "billingType": "Z",
                "invoiceTitle": "历史抬头",
                "invoiceApplyItemList": [
                    {"invoiceProductName": "服务", "productNumber": 1,
                     "unitPrice": 100, "totalAmount": 100, "taxRate": "TAX_13"}
                ],
            },
            "orderItems": [make_order(amount=100)],
        }
        contract = {"contractNo": "HT-1", "contractTitle": "测试", "invoiceAmountRemain": 1000}
        current = {"itcode": "tester", "realName": "测试"}
        with mock.patch.object(ctc, "contract_trade_info", return_value={
            "selfLegalCode": "LEGAL-1", "selfLegalName": "法人", "currency": "CNY",
            "taxRate": "TAX_13", "customerNo": "C1", "customerName": "客户"}), mock.patch.object(
            ctc, "legal_billing_types", return_value=["Z"]), mock.patch.object(
            ctc, "contract_order_invoice_list", return_value=[make_order(wait_make=1000)]), mock.patch.object(
            ctc, "order_item_details", return_value={}), mock.patch.object(
            ctc, "build_order_items", return_value=[make_order(wait_make=1000)]), mock.patch.object(
            ctc, "choose_total_amount_item", return_value=[make_order(wait_make=1000)]), mock.patch.object(
            ctc, "compute_split", return_value={"preOpeningAmount": 0, "splitItemList": [
                {"saleInfoNumber": "S-1", "invoiceType": "CONVENTION", "itemAmount": 100}]}):
            payload, title, warnings = ctc.build_conversation_payload(
                client, "HT-1", contract, current, source,
                total=decimal.Decimal("100"), billing_type="Z", user_fields={},
            )
        main = payload["invoiceApplySaveMainReqDTO"]
        # 源字段 invoiceApplyItemList 必须被改名，不得残留。
        self.assertNotIn("invoiceApplyItemList", main)
        self.assertIn("invoiceApplyItemSaveList", main)
        self.assertEqual(
            main["invoiceApplyItemSaveList"][0]["invoiceProductName"], "服务"
        )



if __name__ == "__main__":
    unittest.main(verbosity=2)
