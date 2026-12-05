# 日志卷脱挂修复页

Flask 修复页 + 本地目录模拟「系统盘 / 日志卷」，用于把卷脱挂期间写到系统盘的采集日志
按采集序号与卷上日志合并，生成一份可继续追加的日志文件。

## 运行

```bash
docker compose up --build
# 打开 http://localhost:8080

首次进入页面会自动创建 `demo` 采集器；也可用 CLI 造出完整故障场景：

```bash
docker compose exec repair python -m repair.cli seed demo   # 造场景
docker compose exec repair python -m repair.cli status demo # 查看合并计划
docker compose exec repair python -m repair.cli repair demo --force  # 命令行修复（可选）
```
```

数据目录 `./data/system-disk`、`./data/log-volume` 分别模拟两块盘；卷是否挂载由
`./data/log-volume/.mounted` 是否存在表示，页面上的「卸载/重新挂载」即切换该标志。

## 页面功能

* 追加采集记录：显示自动序号，可选择写入延迟或注入失败；返回成功即为「已确认」。
* 卸载 / 重新挂载日志卷：脱挂后追加会写进系统盘；重新挂载后同一路日志出现两个同名文件。
* 修复重建：
  * 同号同内容合并为一条；
  * 同号内容不同 -> 指出问题序号，保留原日志那条，不写入冲突内容；
  * 区间中间缺号 -> 逐个列出缺号，不补造数据；
  * 有问题时拒绝切换（可勾选「强制合并」）；
  * 可勾选重建期间模拟追加、可选择「切换前失败 / 重建中追加失败」注入。
* 页面展示两侧原始文件与去重后的合并计划。

## 实现要点

* 采集器写入总是按「当下」挂载状态解析目标文件；追加与重建用同一把 per-collector
  `flock` 互斥，因此重建期间已确认的追加一定进入重建后的新文件。
* 重建为「写暂存 -> fsync -> 回读校验 -> `os.replace` 原子切换」。切换前失败原日志
  字节不变；切换后失败新文件已就位且旧文件留档。
* 系统盘上的同名日志只在切换校验通过后才移入 `LOG_VOLUME_DIR/.repair/archive/`
  留档并删除；暂存副本在切换前失败时保留，便于排查。

## 测试

```bash
pip install pytest && python -m pytest tests/ -v
```

见 `tests/test_repair.py`，覆盖：脱挂/重挂分割、同号同内容去重、缺号、同号内容冲突、
重建中追加、切换前失败、追加失败、未挂载拒绝修复、HTTP 接口全流程。
