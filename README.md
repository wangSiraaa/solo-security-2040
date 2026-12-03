# 安全余额账与签发窗口

本目录在原有 `key_shelf.py` 凭据台之上实现了一个标准库即可运行的可核查余额账和
签发窗口。Python 3.10+，无第三方依赖。

## 一键验收

```bash
python3 safe_issuance.py demo --workdir /tmp/safe-issuance-demo
```

该命令会重建题目中的全部账本并执行 28 项断言，输出 JSON。关键结果为：

```json
{
  "cap_example": {
    "actual_occupied": 5,
    "safe_remaining": 4,
    "can_accept_c3": true
  },
  "late_id4": {
    "additional_confirmed": 3,
    "occupied": 8,
    "safe_remaining": 1,
    "can_accept_c3": false
  },
  "maintenance": {
    "station": "S1",
    "decision": "station_maintenance"
  },
  "reserved_policy": {
    "ordinary_c3": "denied_deferred",
    "urgent_c3": "issued_on_time_from_3_unit_reserve"
  },
  "free_policy": {
    "ordinary_c3": "issued",
    "urgent_c3": "shortfall_certificate_deficit_2"
  },
  "all_checks_passed": true
}
```

测试：

```bash
python3 -m unittest test_safe_issuance -v
```

## 文件职责

- `key_shelf.py`：原有凭据台，记录本地签发服务版本的 SHA-256 公钥指纹和读者确认。
  新程序直接复用它的 `inventory.json` 格式与原子写入。
- `safe_ledger.py`：
  - 哈希链事件账本；
  - 计量区段、精确用量、迟回确认、重复搬运的去重与约束求解；
  - `[占用下界, 占用上界]`、保守许可数量和合同池余额；
  - 唯一的 `IssuanceWindow` 签发入口；
  - 作品票、欠交凭据和整条账本的独立校验。
- `safe_issuance.py`：命令行入口和题目场景演示。
- `test_safe_issuance.py`：对账、重复、维修锁定、凭据、两套合同政策、防篡改和 CLI 测试。

## 核心对账规则

班次上限为 9。默认有两类成本：

| 成本码 | 含义 | 可承诺单位 |
| --- | --- | --- |
| `C1` | 单单位签发 | 1 |
| `C3` | 高成本签发 | 3 |

验收人可以继续新增成本：

```bash
python3 safe_issuance.py add-cost --ledger shift.json --code C2 --units 2 --name 新增成本
# 若原台注册时显式限制了可做成本，再把新成本授予该台；也可直接注册支持新成本的新台：
python3 safe_issuance.py station-support --ledger shift.json --station S1 --cost C2
python3 safe_issuance.py issue --ledger shift.json --order ORD-NEW-C2 --cost C2
```

### 九单位重叠区段例

精确回条给出编号 `1、2、3` 的用量为 `1、3、1`。计量箱补送：

- 闭区段 `[1,2]`，区段合计 4；
- 闭区段 `[2,3]`，区段合计 4。

两个区段的原始合计是 8，但编号 `2` 的 3 个单位被两个区段覆盖，因此不能相加：

```text
区段原始合计：4 + 4 = 8
编号 2 重复计数：3
去重后实际占用：8 - 3 = 5
安全许可：9 - 5 = 4
```

所以一笔 `C3`（3 单位）工单可以安全签发。演示中签发的票为
`TKT-ORD-A-HEAVY`，扣减后安全余额为 1。

若在签新单前收到滞后的合法重签条，证明区段外编号 `4` 又确认了 3 单位：

```text
占用上界：5 + 3 = 8
安全许可：9 - 8 = 1
```

此时 `C3` 必须被拒绝，并生成可校验的欠额凭据
`CERT-ORD-B-HEAVY`，其中记录请求 3、可用 1、缺口 2。

同一编号的迟回单或重复搬运不会再次扣除：相同 `evidence_id` 的重放只记录
`duplicate_delivery` 审计事件；不同回条若映射到同一编号且用量一致，约束模型也只
保留一个占用主体。若同一编号出现互相冲突的精确值，账本按冲突处理并拒绝继续安全
签发。

## 恢复账本与维修锁定

账本是事件日志，`Ledger.open(path)` 会校验哈希链并重放全部事件，等同于交下一岗
还原账本。演示先复制基线账本，再由巡检员把 `S1` 锁入维修：

```bash
python3 safe_issuance.py maintain \
  --ledger /tmp/safe-issuance-demo/C_maintenance_lock.json \
  --station S1 --inspector 巡检员-林 --reason 巡检锁定设备入维修
```

随后即使账上仍有 4 个安全单位，显式指定原台 `S1` 签发 `C3` 也会得到：

```json
{
  "approved": false,
  "certificate": {
    "reason": "station_maintenance",
    "station_id": "S1",
    "station_status": "maintenance"
  }
}
```

没有作品票产生；维修决定本身生成带哈希的审计凭据，`verify` 仍通过。

## 两套高峰合同政策

初始化账本时选择政策：

```bash
python3 safe_issuance.py init --ledger reserved.json --policy reserved
python3 safe_issuance.py init --ledger free.json --policy free
```

### 保底/急件预留政策 `reserved`

每个班次只允许锁定一个高峰合同时段：

```bash
python3 safe_issuance.py lock-reserve \
  --ledger reserved.json --slot PEAK-1 --units 3 \
  --contract 保底高峰时段
```

在可确认余额为 4 的班次中锁定 3 单位急件余额后：

- 普通池可用：`4 - 3 = 1`；
- 急件池可用：3；
- 先到的普通 `C3` 不能挪用预留，得到容量不足决定；
- 后到且当场到期的急件 `C3` 从预留池签发，生成不可撤销作品票
  `TKT-ORD-R-URG`；
- 再锁第二个高峰时段会被拒绝。

### 自由余量政策 `free`

不锁定急件余额，普通客户先使用当前保守余额：

1. 先到普通 `C3` 签发成功，扣减后安全余额为 1；
2. 后到当场到期的急件 `C3` 只有 1 单位可用；
3. 窗口不伪造签发，而是生成 `CERT-ORD-F-URG` 确实欠交凭据，记录缺口 2。

两套政策在 `demo` 中分别使用独立账本复现，并校验票和凭据哈希、凭据台确认状态及
事件顺序。

## 完整 CLI 示例

先让凭据台确认 `lab/v3`：

```bash
FP=abababababababababababababababababababababababababababababababab

python3 key_shelf.py --inventory creds.json stock lab v3 "$FP"
python3 key_shelf.py --inventory creds.json acknowledge lab v3 reader1
```

初始化并注册可承做 `C1,C3` 的模拟签发台：

```bash
python3 safe_issuance.py init --ledger shift.json --credentials creds.json --policy reserved
python3 safe_issuance.py register-station \
  --ledger shift.json --credentials creds.json \
  --id S1 --service lab --revision v3 \
  --supports C1,C3 --fingerprint "$FP"
```

录入精确回条和重叠区段：

```bash
python3 safe_issuance.py usage --ledger shift.json --evidence R1 --subject 1 --units 1
python3 safe_issuance.py usage --ledger shift.json --evidence R2 --subject 2 --units 3
python3 safe_issuance.py usage --ledger shift.json --evidence R3 --subject 3 --units 1
python3 safe_issuance.py segment --ledger shift.json --batch MB1 --start 1 --end 2 --total 4
python3 safe_issuance.py segment --ledger shift.json --batch MB2 --start 2 --end 3 --total 4
python3 safe_issuance.py balance --ledger shift.json
```

签发与独立核查：

```bash
python3 safe_issuance.py lock-reserve --ledger shift.json --slot PEAK1 --units 3
python3 safe_issuance.py issue --ledger shift.json --order ORD-URG --cost C3 \
  --channel urgent --station S1 --customer 急件客户 --due 2026-12-03T10:00:00+00:00
python3 safe_issuance.py ticket --ledger shift.json --order ORD-URG
python3 safe_issuance.py verify --ledger shift.json --credentials creds.json
```

所有查询和更新命令都输出 JSON。成功签发返回 `approved: true` 和带 `ticket_hash` 的
作品票；安全拒绝返回 `approved: false` 和带 `certificate_hash` 的欠交/拒绝凭据。
