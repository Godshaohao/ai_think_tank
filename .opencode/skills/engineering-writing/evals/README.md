# 行为评估

cases.json 为 20 个合成测试任务，不包含公司数据。使用相同模型、材料和采样配置比较 A（无 Skill）、B（information-communication）、C（B + engineering-writing）；另可比较 D（仅 engineering-writing）。每组建议至少运行三次，随机打乱输出并盲审。

每例先检查 must_preserve 和 must_not；任何事实或代码硬失败单独记录。再按 0/1/2 评价准确性、任务可用性、组织、自然表达、信息密度（0 不合格、1 可用但有缺陷、2 满足要求）。不把长度或 AI 检测分数当作质量代理。报告各维度分布、硬失败率、典型反例；真实用户任务可额外测理解正确率和耗时。

本包未运行模型 A/B 测试。结构检查不代表行为通过。
