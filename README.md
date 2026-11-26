# 边缘增量备份的已变块追踪与恢复可用性

卷偏移按定长块计，null 表示清零。日志容量以最近写入事件数计。传输用逻辑文字块模拟字节。新接收端自身没有历史点。

## 输入消息

每个 JSONL 文件是一段独立输入记录。每行包括整数秒点 at、消息名称 kind 与对象 record。at 代表中间件收到消息的时刻，同一秒内按行序提交。业务时间和对应回执引用写在 record 中。

- **volume**　name、size、track 表示变化跟踪容量。
- **write**　volume/off 的 text，null 表示清零。
- **point**　用 id 捕捉 volume 的当前读视图，parent 为接收端基线；null 请求全量。
- **send**　发送点 id 的 off 与内容 text 给 receiver，v 是卷写入序号。
- **seal**　receiver 可尝试对 id 宣告可恢复。
- **adopt**　备份端收到 receiver 对 id 的完整确认并尝试推进该接收端进度。
- **abort**　停止等待 id，并尝试清理该候选。
- **restore**　从 receiver 导出 id。
- **restart**　side 进程重启，可分别重启发送端与接收端。
- **inspect**　查询 receiver 的可靠基线及点状态。

## 示例

- late-sibling-and-post-cut-clear.jsonl
- journal-gap-and-new-receiver.jsonl
- missing-block-resend.jsonl

## 读取演练资料

运行环境为 Python 3.11，只使用标准库。在根目录运行以下命令可核对文件格式及读取接口。

    python3 scenario_reader.py examples
    python3 -m unittest discover -v

资料读取器会按文件统计各类参与方消息的数量。演练记录只描述各参与方交给系统的输入。

## 本地块级备份端与接收端

`backup/` 是按上述契约实现的本地系统，`tests/test_backup.py` 覆盖全部关键语义。

    python3 -m backup.cli examples --out run-data
    python3 -m unittest discover -s tests -v

### 模块划分

- `backup/journal.py`：容量有限的变化追踪记录。只保留最近 N 条写入事件；
  最早事件被挤出后，`covers` 如实报告缺口，未列出的块绝不视为从父点继承。
- `backup/sender.py`：备份端。维护卷当前视图与单调卷写入序号；切点按当时
  块版本（内容 + 序号）固定清单；发送前核对块出处，拒绝拿当前卷同偏移新值
  冒充旧点；记录各接收端的确认与连续前缀，分叉确认不使前缀回退。
- `backup/receiver.py`：接收端。内容仓按 `(偏移, 卷写入序号)` 存放不可变块
  版本，乱序/重试幂等；点登记独立于内容仓，资料可先到；只有“必要块内容与
  证明齐全”且“父点在本库可恢复”同时成立才给出完整确认；abort 只回收无其他
  登记点引用的块，已承诺可恢复的点始终能导出定长原盘字节。
- `backup/driver.py`：按 JSONL 到达顺序调度，两端各自持久化到独立目录，
  `restart` 丢弃内存对象并从磁盘重建；回执、巡检报告、合成卷全部写本地。

### 关键约定

- 切点固定：同一块随后更新或清零，已接收的旧块版本仍对自己的点有效，
  恢复沿点清单与父链解析，不读当前卷。
- 追踪缺口：增量点被标记 `needs_full_baseline`，seal 回执原因含
  `tracking-gap`；值班员需改请求 `parent: null` 的全量切点重建基线。
- 不完整点：seal 回执的 `missing_blocks` 给出应按原点补送的偏移与版本；
  缺父点时原因含 `parent-not-recoverable`，新接收端必须从全量点起步。
- 连续前缀：同父分叉中先确认的分支成为可靠头，后来的确认不回退前缀，
  也不会抹掉尚未被前缀覆盖的变化资料。
- 本地产物：`run-data/<场景>/receipts/` 为各类回执，`restore/` 为定长
  原盘字节（`.bin`）与逻辑块旁证（`.json`，清零块为 null 全零槽）。
