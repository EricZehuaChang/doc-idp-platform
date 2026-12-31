# 采购订单 S4 对账和 V1 回放

S4 可以独立运行，也可以在隔离工作台的单笔试跑中启用观察。正式提交和旧技能默认沿用原流程。S5 有两种试验。离线回放使用模拟质量与 OCR 信号。工作台另有可选的单页电子文本核验，独立显示建议，不负责业务放行。

## 离线复现

在 IDP 仓库根目录使用装好项目依赖的 Python 3.11 或更高版本。下例从 project05 的 `workspaces/idp-s4-verification` 执行。若使用独立代码仓，把 `DATA` 改为解压后的 V1 根目录。输出文件须为新路径。

```bash
DATA=../../deliverables/2026-12-31-IDP-S4-S5-v1
mkdir -p data/s4
python -m scripts.replay_verification "$DATA/data/inputs" --split dev --output data/s4/dev.jsonl
python "$DATA/tools/score.py" data/s4/dev.jsonl --mode s4 --split dev
```

开发集验证后固定代码、策略和台账。需要对照合计、反证、位置、缺证、字段得分、风险及两轮去向时，增加 `--with-risk`。该开关只读取模拟 Q/O，原有 IDP 的 0–3 分不参与计算。

```bash
for split in dev calibration test all; do
  file="data/s4/full-$split.jsonl"
  python -m scripts.replay_verification "$DATA/data/inputs" --split "$split" --with-risk --output "$file" || exit 1
  python "$DATA/tools/score.py" "$file" --mode full --split "$split" || exit 1
done
python -m pytest -q tests/test_verification.py tests/test_wp5_fast_and_playground.py tests/test_architecture.py
```

预测只需要 `tasks.jsonl`、`replay.jsonl`、`policy.json` 和 `reference/` 内的六张 CSV。评分进程单独读取标准答案。按时区感知的提交时间回放，分区独立查重。同一时刻的记录不能相互引用。跨单只比较同案列出的关联单，按原订单号、业务行号、SKU、单位对齐。V1 假定一次送齐。

## 对账契约

`app.verification.s4.reconcile(po, ledger, invoice=..., delivery=..., prior=...)` 接收扁平字段字典，例如 `lines[0].price`。调用方持有单租户、单版本的 `Ledger` 和独立的 `PriorOrders`。缺少的可选关联单不参与检查。输入金额使用无分组符的十进制字符串，日期用 ISO 日历日期。引擎不改写输入，不访问外部模型。

- G 检查购方、供方、合同范围、币种、税口径和单位。日期独立计入 T。合同不存在时返回缺证，已知合同不覆盖该 SKU 时返回冲突。
- H 对相同客户、物料、单位、币种及税口径的已确认交易取中位数。历史成交在下单前 180 天内且下单前可见，至少 5 个独立交易编号。缺价、样本不足或基数为零均不补分。
- T 检查合同起止、交期和已提供的开票、发货日期。任一确定倒置使全单行 T 为零，缺项单独保留。M 按策略权重合成，抬头继承最低行分，存在不可计算行时留空。
- `s4` 保存逐行分、参照行和历史交易编号，`header_M` 为抬头分，`findings` 与 `gaps` 保留异常和缺证路径。同一单号原文重复与仅去分隔符后碰撞分开处理。V1 的 `--mode s4` 仅评行数组和 `duplicate_of`，跨单异常码还要用 `--mode full` 验收。
- `--with-risk` 限固定的 V1 单页坐标、片段标签和总额复查信号。金额作废须同时匹配候选值、来源框及更正片段。仅在首轮建议复查且得到不同信号时执行第二轮，缺新证据转人工。

## 工作台试跑

由服务端操作者在隔离实例执行，使用合成台账。API 进程和 worker 需共享同一套 IDP 存储。内置采购订单模板不变，试点模板在 `configs/purchase_order_s4.yaml`。

1. 在工作台导入试点模板，核对实际技能编码和版本。只允许一份样本、标准单文档、对象输出、均衡模式、模型抽取且关闭原图首抽。使用售达方编码，保留采购订单号原文。
2. 在该实例的存储环境运行 `python -m scripts.import_s4_snapshot "$DATA/data/inputs" --tenant po_test`。命令校验列、唯一键、外键、金额和时间，成功后输出摘要。相同内容可以重放，改动策略或台账会得到新版本。导入不启用观察。
3. 按实际值配置服务端环境变量，例如 `IDP_S4_STUDIO_SNAPSHOTS='{"po_test":{"purchase_order_s4@1":"替换为上一步的64位摘要"}}'`，重启测试实例。工作台试跑会按原技能执行解析、模型调用和计量，需要纯离线验证时使用上面的回放命令。
4. 提交时固定版本。执行器在抽取后、写状态前从同租户存储校验快照。授权用户可通过 `GET /api/v1/studio/runs/{run_id}` 的 `s4` 查看行分、可比笔数、中位数、偏差及异常路径。摘要与结果修订号绑定，修订后不再展示旧分。无前端开关。移除绑定并重启即可停用新任务，保留在途任务使用的快照。

基础工作台快照只核单份 PO 与合同、历史及日期。关联单核验需额外导入固定清单，见下文。原流程若拆出多单则报告 `SPLIT_UNSUPPORTED`。台账不可用或摘要不符时记录 `S4_UNAVAILABLE`，不自动切换版本。观察不改变原结果、状态、计量、通知和产物。当前采用租户隔离的文件快照，未接入生产台账库、人工确认重算、真实 OCR 复查、风险训练或输出拦截。

## 单页原生 PDF 观察版

适用于隔离环境的合成采购订单 A、B。显式选用 pdfplumber，模板沿用配置目录中的单订单模板，保留 Line、Amount、Total。启动试跑前由管理员发布新快照并按上节绑定。没有新绑定时沿用原流程。仅含基础策略的旧快照不运行文本风险判断。

```bash
python -m scripts.import_s4_snapshot "$DATA/data/inputs" --tenant po_test --native-v1 --register /path/to/register.json
```

可省略 register 参数以只观察单据、合同及历史。清单 JSON 按本租户的 Studio 样本 ID 索引。每项包含订单原件 sha256、partition、带时区的 received_at、order_id，可另附 invoice 和 delivery。每份关联单提供原件 sha256 和扁平 fields，字段见上文跨单契约。调用方须在导入前核实来源和摘要。试跑校验订单原件摘要及单号。缺绑定、编号歧义或应有数据缺失时不建议通过。查重使用导入时已知且早于本笔的同分区登记，未接实时提交库。文件、清单及摘要应留在授权范围内。

电子文本策略 native-text-v1 用完整词元命中、必填与金额规则、逐行或抬头匹配度，试验权重依次为 0.4、0.2、0.4。对合计按同行标签和位置检查，分别标出作废额与有效额。参考区按页面宽高归一到 595 × 842。版式依据为策略内的固定标记和区域。单个词元出现在页面上仍可能取自另一行。重复合计首轮支持度为 0.5，只有在一次独立按物料、单位和行号重读明细并复算成功、合计标签位置唯一时才补足。缺少新依据时建议人工。字段加权、异常惩罚、风险等级和分流沿用快照阈值。原复核优先。各次记录位于试跑详情 s4.s5，修订后旧观察失效。文本分数不能解释为图像质量、OCR 准确率或训练结果。

### 复现实验

在代码仓根目录运行。每条命令使用不同的全新目录，含本机测试库和临时配置，禁止整体分发。输入为 V1 原件、tasks.jsonl、策略与台账，登记清单由 PDF 文字层独立读取。模型调用替换为固定版式读取器，碰到明确作废的金额时故意送入错误候选。程序通过进程内 HTTP 接口和本地执行器串行处理。只对合成样本运行。

```bash
python -m scripts.probe_studio_po "$DATA/data/inputs" data/base --mode baseline
python -m scripts.probe_studio_po "$DATA/data/inputs" data/single --mode single
python -m scripts.probe_studio_po "$DATA/data/inputs" data/linked
python -m scripts.probe_studio_po "$DATA/data/inputs" data/review T0004 --mode review
```

各目录的 observations.jsonl 保留本次输入摘要、时间、版本、运行编号及输出。baseline 关闭观察，single 仅核采购订单，linked 使用关联清单。review 在独立测试库将原技能设为全部复核，用脚本锁定、修改并确认。观察建议不会自动转入原复核队列。原始模型、扫描件、训练数据、客户交付及正式业务拦截均不在本实验范围。
