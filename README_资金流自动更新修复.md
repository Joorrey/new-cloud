# 资金流明细自动更新修复包（2026-12-20）

## 症状
「资金流明细落后 2 个交易日：云端 ext_fund.json 仍为 2026-12-17，情绪序列已到 2026-12-18」。

## 根因（按优先级）
1. GitHub Actions 的 ubuntu-latest 上没有 westock CLI，仓库 bin/ 为空。update_fund.py 有同口径硬约束：**只有 westock fund flow 与内嵌 5 档净额同口径**，东财 ulist / 新浪 qsfx_zjlrqs 数值与符号都不同，禁止混入；找不到同口径源就明确跳过、不写脏数据。（README 旧版写的「多源降级」是 12-15 版说明，脚本 12-16 后已改）
2. 跳过被设计成「成功退出」：update_fund.py 末尾 `sys.exit(0)`，daily.yml 里 `python update_fund.py || echo "本次资金流源不可用，保持原增量"` → Actions 全绿、无失败通知，原因只打印在 step 日志里。
3. **隐藏致命 bug**：脚本按 20 只一批调用 `westock fund flow`，而 CLI 硬限制「一次最多查询 10 个代码」，每批 rc=1 静默失败 → 即使放了 bin/westock 也取不到任何行。本包已把批次改成 10，并区分「无 CLI」与「CLI 装了但取数为空」两类日志。
4. 前端「同步资金流明细」只从 Pages / 同源 data 拉 ext_fund.json；文件本身没更新，点再多次都拿旧文件，浏览器本地增量不会凭空生成新日期行。
5. cron 仅周一至周五（北京时间 15:05 / 15:35 兜底，UTC 7:05 / 7:35），周末与节假日不跑；今天 12-20 周六，下一次自动跑是 12-21 周一 15:05。

## 安装（约 3 分钟）
把本包 **bin/、data/、update_fund.py 按同名路径覆盖上传到仓库根目录**（GitHub 网页上传即可；脚本内有 os.chmod 兜底，丢执行位不影响）。

- `bin/westock`：静态 x86-64 Linux ELF，Actions ubuntu-latest 可直接执行（3.58MB）。
- `data/ext_fund.json`：**已用同口径源生成 2026-12-18 当日增量，917/921 只**，上传后前端「明细快照 / 资金流明细」立即从 12-17 推进到 12-18，消除当前落后。
- `update_fund.py`：批次 20→10 + 失败原因区分，保证以后每个交易日自动产出同口径文件。

其他前置：Settings → Actions → General → Workflow permissions 选 **Read and write permissions**（否则不能 push）；workflow 在默认分支 main、仓库近 60 天有活动，schedule 才会触发；手动 Run workflow 随时可用。

## 验收
- 12-21 周一 15:05 后看 Actions 日志，应出现 `完成：2026-12-21 资金流 9xx/921 只（westock fund flow（同口径））`，而不是任何「跳过：…」。
- 前端日志出现 `资金流已补 2026-12-18：917 只重点票`，顶部「明细快照 / 资金流明细」到 12-18；之后每天自动 +1 日。
- Pages 发布有延迟，通常 15:10~15:20 刷到；sw.js 是网络优先、离线兜底，不会卡旧文件。

## 口径边界
- ext_fund.json 只存当日一行（921 只重点票池），历史日由 ext.html 合并进浏览器 localStorage 的近 5 个交易日滚动窗口（新一日进、最老一日出）；换设备/清缓存会少历史日，但不会写异口径数据。
- 云端增量行「主力流入 / 主力流出」两列源无对应字段填 0（表格不展示）；内嵌历史行 ClosePrice 整数化（9.00），增量行为实测两位小数。
- 12-18 数值抽样校验：巨轮智能 sz002031 主力净 +6.43 亿、天龙股份 sh603266 −0.25 亿，与 12-18 盘面复盘一致。
