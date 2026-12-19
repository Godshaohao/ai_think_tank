# 合成 Library 文件索引验收依据

验收范围限于两次合成交付及已定义的 Corner 和 View。输入是受控 `deliveries.json`。

AC-01：选择给定 Corner / View。RAW 取匹配项最新交付，新交付缺 View 时仍可返回旧匹配项。FORMAL 是已确认的正式引用。EFFECTIVE 优先使用 FORMAL，缺少正式引用时使用 RAW。无匹配时退出码为 3，且标准输出为空。独立期待值见 `approved-oracle.json`。
