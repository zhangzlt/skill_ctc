# CTC 发票接口

## 通用约定

- 基址:`http://10.0.5.246:10100`
- JSON 请求头:`Content-Type: application/json`、`Accept: application/json`
- 业务头:`systemCode: CTC`
- 登录后请求头:`token: <登录响应 data.token>`
- 成功响应:`{"code":"000","message":"SUCCESS","data":...}`
- 系统异常: `{"code":"999","message":"系统异常，请联系开发人员","data":null}` 通常意味着传入 applicationCode 已处于不可编辑状态(如非草稿的详情)
- 错误响应:`{"code":"xxx","message":"...","data":null}` 需原样转述给用户,不得猜测

## 登录与用户

### 登录

`POST /ssp-api/base/login`

```json
{"itcode":"<账号>","password":"<密码>"}
```

返回 `data.token`(JWT),后续所有请求需携带。

### 当前账号资料

`GET /ssp-api/base/user/detail?itcode=<账号>`

字段:`itcode`、`realName`、`email`、`phone` 等。仅 `itcode` 和 `realName` 用于设置新草稿申请人。

## 合同相关

### 可开票合同列表

`POST /admin-api/contract/contractInvoiceList`

```json
{
  "current": 1,
  "size": 100,
  "queryType": "contract",
  "queryValue": "<合同号/客户名称>"
}
```

`queryType` 支持 `contract`(合同号/合同名)、`customer`(客户)。客户端必须用 `contractNo` 精确二次过滤。
返回 `result` 列表;关键字段:
- `contractNo` 精确合同号
- `contractTitle` 合同名称
- `customerName` 客户名称
- `contractTotalAmount` 合同总金额
- `invoiceAmountRemain` 剩余开票额度(关键,>0 表示可开票)
- `receiveAmountRemain` 剩余确收额度

### 合同交易信息

`GET /admin-api/contract/contractInvoiceTradeInfo?contractNo=<合同号>`

用于无源发票时填充新草稿的基础字段。返回字段:
- `selfLegalCode`、`selfLegalName` 法人体代码/名称
- `currency` 币种
- `taxRate` 税率(如 `TAX_6`)
- `platformName` 平台
- `customerCode`、`customerName` 客户

### 新建前合同校验

`POST /admin-api/order/invoiceCheck`

```json
{"applyType":"INVOICING","contractNo":"<合同号>","time":<毫秒时间戳>}
```

返回 `{success:1, message:null}` 表示合同可新建开票申请。失败时 `success:0` 并附 `message`。

### 合同下的销售信息列表(新建页用)

`POST /admin-api/order/orderInvoiceList`

```json
{"contractNo":"<合同号>","saleInfoNumberInput":"","invoiceApplyType":"INVOICING","time":<毫秒时间戳>}
```

返回销售信息数组,字段:`saleInfoNumber`、`erpPsNumber`、`serverSystem`、`taxRate`、`orderMoney`、`waitMakeInvoice`、`waitConfirmIncome`、`confirmIncome`、`makeInvoice`。
新建草稿时若无源发票,先调此接口获取所有 `saleInfoNumber`,再用 `orderItemInvoiceList` 取明细字段。

### 销售信息下的订单明细

`POST /admin-api/order/orderItemInvoiceList`

```json
{
  "saleInfoNumber": ["XS202608060001"],
  "saleInfoNumberInput": "",
  "invoiceApplyType": "INVOICING"
}
```

返回订单明细数组,关键字段:
- `id` 后端主键(必填,缺则后端 NPE)
- `saleInfoNumber` 销售信息编号
- `taxRate` 税率(如 `TAX_6`)
- `contractTaxAmount` 订单金额
- `waitMakeInvoice`、`waitConfirmIncome` 剩余开票/确收额度
- `productId`、`productCategoryTwoName` 产品/类目
- `ifAutoConfirmReceipt` 是否自动确收

保存草稿时 `invoiceApplySaveOrderItemDTOList[]` 必须包含 `id` 与 `invoicingAmount`(字符串数字,默认 `"0"`)。

## 发票列表与详情

### 按合同查询开票单据

`POST /admin-api/invoice/list`

```json
{
  "current": 1,
  "size": 100,
  "invoiceFilterType": "all",
  "queryType": "contract",
  "queryValue": "<合同号>",
  "applyType": ["INVOICING"]
}
```

- `invoiceFilterType` 支持 `all`、`draft` 等
- `queryType` 支持 `contract`、`saleInfo`、`applicationCode`、`customer` 等
- `applyType` 数组,过滤申请类型(`INVOICING` 开票、`RECEIPT` 确收、`REVERSAL` 冲红)

返回行关键字段:
| 字段 | 说明 |
|---|---|
| `applicationCode` | 申请编号(唯一) |
| `applicationTitle` | 申请名称 |
| `contractNo` | 关联合同号 |
| `applicationType` | `INVOICING`/`RECEIPT`/`REVERSAL` 等 |
| `invoiceStatus` | `DRAFT`、`UNDER_APPROVAL`、`UNDER_BILLING`、`EFFECTIVE`、`REJECTED`、`EFFECTIVE_REVERSAL`、`UNDER_APPROVAL_REVERSAL` 等 |
| `invoiceType` | `CONVENTION`(常规)、`PRE_OPENING`(预开)、`DELAYED_INVOICING`(延开)等,仅生效后才有值 |
| `applicationAmount` | 申请金额 |
| `currency` | 币种 |
| `applicationTime` | 申请时间 `YYYY-MM-DD HH:MM:SS` |
| `updateTime` | 最后修改时间 |
| `salesmanName` | 销售员姓名 |

客户端按 `contractNo` 精确相等且 `applicationType=INVOICING` 二次过滤,分页直到 `total` 取完。

### 发票详情

`GET /admin-api/invoice/detail?applicationCode=<申请编号>`

仅对草稿状态返回 200;非草稿(已生效/审批中等)返回 999 系统异常。返回字段:
- `invoiceApplyDetailInfo` 含 `invoiceType`、`splitItemRespDTOList`(系统拆分明细)
- `invoiceApplyMainRespDTO` 主表
- `invoiceApplyBasicRespDTO` 基础表

### 可编辑数据(草稿/已生效均可)

`GET /admin-api/invoice/editData?applicationCode=<申请编号>`

返回字段:
- `basicRespDTO` 合同、申请编号、法人体、客户、币种、税率、票种、销售员等
- `mainRespDTO` 抬头、联系方式、开票内容、金额、确收、备注等
- `editOrderItemDTOList` 销售明细(含 `itemId`、`saleInfoNumber`、`invoicingAmount`、`waitMakeInvoice`、`waitConfirmIncome`)
- `fileList` 附件列表(新草稿默认不复制)

`basicRespDTO.billingType` 取值:`Z` 纸质专票、`P` 纸质普票、`A` 电子专票、`E` 电子普票、`X` 形式发票。

> **字段名映射(重要)**:`editData` 读接口返回的商品行字段名为 `mainRespDTO.invoiceApplyItemList`；
> 而保存接口 `/admin-api/invoice/save` 的商品行字段名为 `invoiceApplySaveMainReqDTO.invoiceApplyItemSaveList`。
> 两组是同一组商品行数据的不同命名(读/写方向不同)，脚本在复用历史字段时必须“改名”而非“新增”，
> 避免把历史的 `invoiceApplyItemList` 一并留在保存请求载荷里造成字段重复/错配。

## 销售明细与系统拆分

### 合法票种

`GET /ssp-api/thirdpart/oa/invoiceType?keyWord=<selfLegalCode>`

返回当前法人体允许的票种代码数组。新草稿必须用此接口返回值约束。

### 刷新销售明细

`POST /admin-api/order/orderItemInvoiceList`

```json
{
  "saleInfoNumber": ["<销售信息编号>"],
  "saleInfoNumberInput": "",
  "invoiceApplyType": "INVOICING"
}
```

返回当前合同/销售信息下的剩余开票、剩余确收、销售明细明细项。`id` 对应保存载荷 `invoiceApplySaveOrderItemDTOList[].itemId`。

### 计算开票类型拆分

`POST /admin-api/invoice/split`

```json
{
  "ifConfirmedReceipt": 1,
  "confirmedReceiptAmount": 100.00,
  "invoiceApplySaveOrderItemDTOList": [
    {"itemId":"...","invoicingAmount":100.00,"selected":true,...}
  ],
  "originApplicationCode": ""
}
```

返回:
- `splitItemList` 系统拆分明细,`invoiceType` 取 `CONVENTION`/`PRE_OPENING`/`DELAYED_REPAIR_INVOICING` 等
- `preOpeningAmount` 预开金额合计

仅计算,不落库。

## 保存草稿(唯一写操作)

### `POST /admin-api/invoice/save`

用户提供的 `10.0.5.246_信息填写.har` 已确认：新建页会在字段尚未完整时调用同一保存接口暂存草稿；电子专票的 `billingType` 为 `A`，且 basic 与 main 必须一致。因此无历史发票或用户未给金额时不需要新增接口，使用现有保存接口创建待补充草稿并返回链接。

防重复目前复用 `/admin-api/invoice/list` 查询默认5分钟内草稿，并用 `/admin-api/invoice/editData` 核对申请人和票种。后端尚无已知 `Idempotency-Key`，所以该机制用于短时间串行重复请求，不承诺跨进程并发的强幂等。

> **重要**:这是后端期望的"前端 invoiceCreate 实际请求体"格式,与原 `api.md` 简表相比字段更全。
> 任何字段缺失都会导致 999 系统异常(常见 `NullPointerException at InvoiceOrderItemServiceImpl.getInvoiceOrderItemMap`)。
> 重点:`invoiceApplySaveOrderItemDTOList[].id` 必须非空(用 `orderItemInvoiceList` 取得)。

请求结构:

```json
{
  "invoiceApplySaveOrderItemDTOList": [
    {
      "id": "2085299360207335425",
      "itemId": "2085299360207335425",
      "saleInfoNumber": "XS202608060001",
      "productName": null,
      "createTime": "2026-08-06 17:38:05",
      "taxRate": "TAX_6",
      "contractTaxAmount": 1000,
      "makeInvoice": 0,
      "confirmIncome": 0,
      "waitMakeInvoice": 1000,
      "waitConfirmIncome": 1000,
      "productId": "2084582105265766401",
      "ifAutoConfirmReceipt": 0,
      "productCategoryTwoName": "运维服务-（MSP团队实施）",
      "invoicingAmount": "1000",
      "selected": true
    }
  ],
  "invoiceApplySaveBasicReqDTO": {
    "applicationTitle": "",
    "billingType": "",
    "contractNo": "HT202608040032",
    "contractName": "测试采购金额校验0806",
    "applicationTime": "2026-08-11 00:00:00",
    "salesmanItcode": "liuttg",
    "salesmanName": "刘婷婷",
    "ifOaFlow": 0,
    "ifMixedInvoicing": null,
    "ebDbNumber": "",
    "selfLegalName": "北京神州数码云计算有限公司",
    "selfLegalCode": "00M5",
    "customerNo": "0100138143",
    "customerName": "阿里云计算有限公司",
    "selfLegalPlatform": "2102",
    "selfLegalPlatformName": "北京",
    "partner": "",
    "partnerName": "",
    "platform": "2102",
    "platformName": "北京",
    "currency": "CNY",
    "taxRate": "TAX_6",
    "exchangeRate": 1,
    "applicantItcode": "liuttg",
    "applicantName": "刘婷婷",
    "ebDbNumberUsed": null,
    "disEditInvoiceSystem": false,
    "salesInfoServerSystems": [],
    "territorialityType": "境内",
    "invoiceSystem": "CTC"
  },
  "invoiceApplySaveMainReqDTO": {
    "financialTitle": "",
    "headingType": "单位",
    "invoiceTitle": "",
    "creditCode": "",
    "accountBankNo": "",
    "accountBank": "",
    "address": "",
    "tel": "",
    "invoiceTaxRate": null,
    "invoiceEmail": "",
    "invoiceTaxAmount": null,
    "postAddress": "",
    "ifSelfCollection": 1,
    "invoicingDate": "",
    "billingType": "",
    "invoicingAmount": "1000.00",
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
        "taxRate": "TAX_6",
        "unitPrice": 0,
        "totalAmount": 0
      }
    ],
    "ifConfirmedReceipt": 1,
    "confirmedReceiptAmount": null,
    "ifPreOpeningClause": null,
    "preOpeningReason": "",
    "hasPreOpeningAmount": 0,
    "splitItemList": [],
    "salesInfoServerSystems": ["CTC"]
  },
  "invoiceSaveFileReqDTOList": [],
  "invoiceScanFiles": [],
  "invoiceRelatedFiles": [],
  "deliverFiles": [],
  "deliverRelatedFiles": [],
  "preOpeningFiles": [],
  "applicationCode": "",
  "time": 1786422258028
}
```

成功时 `data` 为新申请编号(字符串)。常见错误:
- `CTC 999 NullPointerException` 多为 `invoiceApplySaveOrderItemDTOList[].id` 缺失
- `CTC -1 发票申请名称"<X>"已存在` 复用源发票 applicationTitle 会触发;新建草稿必须留空或改成新值
- `CTC -1 销售明细不能为空` 多为 `invoiceApplySaveOrderItemDTOList` 为空

### 草稿 URL 格式

保存成功后,新草稿在系统的访问 URL 为:

```
http://10.0.5.246:10100/#/invoice?contractNo=<合同号>&applicationCode=<新编号>
```

`<合同号>` 与 `<新编号>` 需 URL 编码。也可以从草稿列表点"修改"进入 `/invoice/invoiceCreate?contractNo=<合同号>&type=edit`。

## 源发票选择规则

复用模板应优先选择该合同下 `applicationTime` 最新的 **已生效(EFFECTIVE)** 开票申请；仅当不存在已生效发票时，才退回选择最新的非草稿发票。`DRAFT`、`REJECTED`、`UNDER_APPROVAL`、`UNDER_BILLING`、`EFFECTIVE_REVERSAL` 等状态不作为首选模板。

## 不在本技能范围的接口

`/admin-api/invoice/create/approve/commit` 等审批提交接口、`/admin-api/invoice/reversal` 冲红接口、`/admin-api/invoice/receipt` 确收接口,均不得调用。本技能只创建草稿。

辅助接口(不在保存链路内,但前端 invoiceCreate 页面会调):
- `GET /ssp-api/thirdpart/oa/invoiceType?keyWord=<selfLegalCode>` 取合法票种
- `GET /ssp-api/base/company/info?companyCode=<selfLegalCode>` 取公司信息
- `GET /ssp-api/thirdpart/sap/currencyConvert?changeCurrency=<币种>` 取汇率
- `POST /admin-api/invoice/split` 计算系统拆分(预开/常规等)

这些接口在前端新建/编辑草稿时被调用,本技能按需复用其结果(默认票种 `Z`/`P`/...)。
