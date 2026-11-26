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

## 读取演练资料

运行环境为 Python 3.11，只使用标准库。在根目录运行以下命令可核对文件格式及读取接口。

    python3 scenario_reader.py examples
    python3 -m unittest discover -v

资料读取器会按文件统计各类参与方消息的数量。演练记录只描述各参与方交给系统的输入。
