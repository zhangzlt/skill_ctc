---
name: ctc-invoice-skill
description: 通过自然语言在 CTC 发票确收系统中创建可编辑的开票草稿。用于“创建/新建/开一张发票”、提供合同号、金额、电子专票/普票、抬头、备注或收件信息等场景；自动校验合同，查询最新非草稿发票，按用户本轮输入、当前对话此前输入、合同基础信息、系统默认值、最新历史发票的先后优先级合并字段，防止短时间重复创建，保存草稿并返回链接。不用于提交审批、确收、冲红、调账、删除或修改已有草稿。
---

# CTC 对话开票草稿

只使用 `scripts/ctc_invoice.py`。唯一写入入口是 `new`，且只调用草稿保存接口。

## 对话规则

1. 从当前消息和当前对话此前消息中收集开票字段。
2. 没有完整合同号时，只询问合同号，不执行脚本。
3. 同一消息有多个不同合同号、金额或同一字段的冲突值时，先请用户确认，不执行脚本。
4. 将当前轮字段覆盖此前轮字段，再传给脚本。用户未说过的字段不要臆造。
5. 票种映射：纸质专票=`Z`、纸质普票=`P`、电子专票=`A`、电子普票=`E`、形式发票=`X`。
6. 用户字段不合法或违反合同约束时，原样报告脚本 `error`，请用户修改；不得静默丢弃或改用历史值。

支持的明确字段：

- `applicationTitle` 申请名称
- `invoiceTitle` 发票抬头
- `financialTitle` 财务抬头
- `creditCode` 税号
- `accountBank`、`accountBankNo` 开户行及账号
- `address`、`tel` 地址及电话
- `customerEmail`、`invoiceEmail` 邮箱
- `note`、`invoiceNote` 备注
- `mailingLinkman`、`mailingPhone`、`mailingAddress` 收件信息
- `salesmanItcode`、`salesmanName` 销售员

## 执行流程

先检查身份：

```bash
python scripts/ctc_invoice.py check
```

只有 `stage=CHECK_OK` 才继续。随后把已解析字段组成一次 `new` 命令：

```bash
python scripts/ctc_invoice.py new '<合同号>' \
  --total-amount '<金额>' \
  --billing-type '<票种代码>' \
  --sales-item-id '<用户确认的销售明细ID>' \
  --field 'note="用户备注"'
```

- 用户未提供金额时省略 `--total-amount`，创建待补充的空壳草稿。
- 用户未提供票种时省略 `--billing-type`。
- 只有脚本报告多条可开票销售明细且用户明确选择后，才传 `--sales-item-id`。
- 每个其他明确字段使用一个 `--field NAME=JSON`。
- 不把同一字段的不同值同时传入。

脚本会：

1. 精确校验合同及剩余开票额度。
2. 调用合同新建校验。
3. 查询合同下最新一张已生效(EFFECTIVE)发票作为复用模板；无已生效发票时退回选最新非草稿发票。以其尚未被高优先级来源填充的字段作为最低优先级模板。
4. 读取合同基础字段和当前订单明细。
5. 应用用户字段并校验合法票种和金额。
6. 用户给出金额且只有一条可开票销售明细时，将金额写入该明细；存在多条明细时停止并要求用户指定，绝不自行分摊。
7. 用户未给金额时保存待补充草稿；无历史发票时明确返回补充提醒。
8. 保存前查询当前用户在默认5分钟窗口内的同合同、同金额、同票种草稿；命中时返回已有链接，不重复保存。
9. 仅调用 `POST /admin-api/invoice/save` 保存草稿并返回链接。

## 结果处理

`stage=DRAFT_SAVED`：报告发票编号、名称、草稿状态、源申请编号、警告和链接。

`stage=DUPLICATE_DRAFT_REUSED`：说明检测到短时间重复请求，未创建新草稿，并返回已有链接。

`stage=ERROR`：原样报告 `error` 后停止。多条销售明细错误中会包含可选明细；请用户指定后再继续，不要猜。

无历史发票时必须说明：“已使用合同基础信息创建草稿，请打开链接补充并核对信息。”

## 源发票选择规则

复用模板优先选择该合同下 `applicationTime` 最新的 **已生效(EFFECTIVE)** 开票申请；仅当不存在已生效发票时，才退回选择最新的非草稿发票。`DRAFT` 草稿、`REJECTED` 已驳回、`UNDER_APPROVAL` 审批中、`UNDER_BILLING` 开票中等状态的单据不作为首选模板。

## 字段名映射说明

历史发票读取接口 `/admin-api/invoice/editData` 的商品行字段名为 `invoiceApplyItemList`；草稿保存接口 `/admin-api/invoice/save` 的商品行字段名为 `invoiceApplyItemSaveList`。两者是同一组商品行的不同命名，脚本在合并历史字段时必须“改名”而非“新增”，避免旧字段残留进保存请求。

不得提交审批，不得调用确收、冲红、调账、删除接口。

接口细节见 [references/api.md](references/api.md)，字段规则见 [references/field-guide.md](references/field-guide.md)，凭证方式见 [references/environment.md](references/environment.md)。
