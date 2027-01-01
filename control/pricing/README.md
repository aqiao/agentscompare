# 价目表格式

价目表用于把用量换算成标价金额。一个 YAML 文件对应一个不可变版本，约定命名为
`price-book-<version>.yaml`。本目录只收录有可核实来源的价格；测试专用数据放在
`tests/fixtures/pricing/`，不代表供应商的实际价格。

## 顶层字段

| 字段 | 必填 | 含义 |
|---|---|---|
| `version` | 是 | 版本标识，匹配 `^[A-Za-z0-9][A-Za-z0-9._-]*$`。同一版本的内容不能改变。 |
| `effective_from` | 是 | 生效日期，格式为 `YYYY-MM-DD`；YAML 的日期对象会规范成该字符串。 |
| `currency` | 是 | 三个大写字母组成的币种代码。 |
| `source` | 是 | 价格来源 URL 或说明。 |
| `fx_rates` | 否 | 币种到十进制字符串的映射，省略时视为空映射。 |
| `items` | 是 | 计费项列表，可以为空。 |

顶层和计费项中不允许未定义的字段。

## 计费项字段

| 字段 | 必填 | 含义 |
|---|---|---|
| `provider` | 是 | 供应商标识，与 Run 的 `agent_type` 对应。 |
| `model` | 是 | 实际模型名，与用量记录中的模型名精确匹配。 |
| `charge_type` | 是 | `subscription`、`usage` 或 `overage`。 |
| `unit` | 是 | 用量单位，阶段 A 仅支持 `token`。 |
| `per` | 是 | 正整数，表示一个单价覆盖多少单位用量。 |
| `prices` | 是 | 非空映射；键为 `input`、`output`、`cache_read` 或 `cache_creation`。 |
| `source` | 否 | 覆盖顶层来源的计费项来源说明。 |

同一 `(provider, model)` 组合只能出现一次。`prices` 和 `fx_rates` 中的金额、汇率必须
写成带引号的十进制字符串，不能使用 YAML 数字、负数或科学计数法。金额计算使用
`Decimal`，缺少模型或 token 类型单价时结果为 `unavailable`，不以 `0` 代替。

## 校验与登记

```bash
agentscompare pricebook validate control/pricing/price-book-<version>.yaml
agentscompare --json pricebook validate control/pricing/price-book-<version>.yaml
```

校验命令只读取文件，不访问数据库。登记价目表时，数据库保存生效日期、汇率、文件路径
和文件字节的 SHA-256。重复登记同一版本和相同内容不会新增记录；同版本内容变化会报告
`price_book_conflict`。
