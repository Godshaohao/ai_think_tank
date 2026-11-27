# 11 — ai_lib 工程场景（全部为说明性案例，不是真实在线检查结果）

## Case 1：最新 LEF 与次新 LEF
问：“SRAM_A 最新 LEF 在哪？次新是上一个交付吗？”
工具：文件定位模块在同一 logical file identity 下返回最新/次新有效出现；可能 R103 的次新来自 R100，中间交付没有此文件。Wiki 记录比较方法和适用条件，不重新以字符串排序决定。
反例：通过文件名包含 R102 就认定它是次新；或者只比较相邻两个交付目录。

## Case 2：Formal NL 实际使用文件
问：“正式库是否已经换成 RAW 最新 LEF？”
工具：解析正式 NL link 的实际目标及观察/事件时间，再与 RAW 定位结果对比；旧文件仍被正式使用时要保留。不能以 Update Release Note 推断已 link。

## Case 3：最新 LEF × 最新 Liberty
问：“为什么不检查全部 Liberty？”
查询被批准的设计 Decision：组合策略、Corner 选择和范围；实际是否通过必须查询对应 Check Engine 运行结果。`accepted` 与 `implemented` 分开。

## Case 4：Macro SIZE 改变但文档未更新
最新 LEF parser 发现 X 变为 Y；Integration Guide 仍引用旧尺寸。回答应说明来源不一致、文档可能未同步、正式 link 未确认；不能无依据确认新版已经进入布局。

## Case 5：参数冲突、Corner 不同
FF@0.935V 与 TT@0.75V 两项不能直接判冲突。必须查询完整 PVT 及 mode，再解释适用条件；如果真正同条件不同参数，应进入冲突队列。

## Case 6：历史 as_of
11 月 6 日与 11 月 9 日 NL 链接可能不同；没有对应 link 事件/快照，不能从当前链接推断历史。对于已知的 `observed_at`，只代表系统在某天观察到，不一定是当日发生变更。

## Case 7：PDF 表格 OCR 误读
OCR 将 `0.8 V` 转成 `8 V`，或者丢失 footnote。若表格数值影响设计，应给页码和原图复查，不能让向量 RAG 的高相似度代替数值核对。

## Case 8：多版本知识冲突
新版 Datasheet 发布，旧版本仍用于 Formal NL。Wiki 可以同时保留最新规格与当前正式使用文件的历史；对于“当前工程能用什么”应按正式使用范围和批准机制判断。

## Case 9：覆盖未知
原始交付是多个未声明是否完整的目录，不能保证源清单已完全发现。在 coverage 指标上标明 Unknown，不能把未检索到的特殊模式当成“功能不存在”。

## Case 10：知识自我污染
Agent A 假设“新 LEF 已正式应用”；Agent B 从 Wiki 重复此句，Agent C 将两者视作两条独立证据。检查 `source_id` 发现均来自 A 的总结，没有正式 NL 解析依据，应回退到 unknown。

## Case 11：安全/权限
供应商文档有访问限制；Wiki 从该文档抽出约束后必须继承相应权限。若文档被撤回，索引/缓存/派生页面不能继续向无权限使用者返回内容。

## Case 12：失败发布
创建 v13 候选并修改 wiki 页面，但检索索引构建失败；当前 v12 不应切换。之后发布 v13 必须带审核记录并可回滚；不是“写文件成功就视作更新完成”。

## Case 13：研究沉淀
一次深度分析得出通用检查方法，但尚未实测：标为 hypothesis/Method Candidate；经复测与领域确认后才 Promote 到对应 Skill，不直接修改 Chief 的全局指令。
