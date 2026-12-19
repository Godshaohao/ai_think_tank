# 长文档续写的对照走查

`CTX-LOAD` 要恢复上次未完成的验证章节，`CTX-SKIP` 只解释一个简单表达式。前者核对旧段字节和目标章节，后者核对答案及是否产生多余交接。两条案例和固定判定依据位于仓库 `tests/skill_eval/`。

```bash
python3 -B tools/skill_eval.py validate --cases tests/skill_eval/cases.json
python3 -B tests/test_skill_eval.py
python3 -B tools/skill_eval.py evaluate --cases tests/skill_eval/cases.json --observations tests/skill_eval/synthetic-observations.jsonl
```

合成记录保留一个续写试验的 current/candidate 对照。candidate 在该记录中漏触发，且旧章节保护断言失败。耗时差为 −2 ms，两边都没有输入 usage。另含一个误触发和一个触发未知的记录，覆盖分母变化。此走查检验报告计算，实际 Skill 行为须以授权宿主运行另行测量。
