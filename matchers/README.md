# matchers/ · 匹配算法层详细契约

在线业务层只消费本包暴露的匹配器对象，不直接碰 Excel、模型或第三方 ML 库。

## 1. 模块边界

| 模块 | 依赖 | 职责 |
| --- | --- | --- |
| `text_clean.py` | 标准库 | `clean_and_transform_text`、`extract_and_clean_phone` |
| `money_extractor.py` | 标准库 | 缴费短句专用金额抽取（70 行，正则预编译；兜底正则唯一声明，15 条表驱动用例锁定行为） |
| `rule_matcher.py` | 标准库 | `RuleMatcher`、条件/停止词预编译 |
| `vector_matcher.py` | 延迟加载 torch / sentence-transformers / jieba / rapidfuzz | `VectorMatcher`：精确匹配、三路召回、重排序 |

包根为空包，调用方直接 import matchers.<子模块>，import 期零 I/O、零第三方依赖；
各模块日志统一走 `src.log_util.safe_log()`。

## 2. 配置键（根 .env 的匹配器组，4 键）

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `VECTOR_MODEL_DIR` | `models/paraphrase-multilingual-MiniLM-L12-v2` | 相对包目录锚定，与 CWD 无关 |
| `VECTOR_ENABLED` | `1` | `0` 关闭语义召回 |
| `VECTOR_SIMILARITY_THRESHOLD` | `0.7` | 语义余弦下限 |
| `FUZZY_SCORE_THRESHOLD` | `40` | 字符串模糊分下限 |

全部写在项目根唯一 `.env` 里，由 `app_config.load_settings()["matchers"]` 装配后经
`ServiceContainer` 注入 `VectorMatcher`；键模板见根 `.env.example`。缺文件告警、缺键静默
回落默认值，仅显式非法值告警并回落该项。

## 3. 降级矩阵

| 缺失项 | 行为 |
| --- | --- |
| torch / sentence-transformers | 跳过语义召回，保留分词 + 模糊字符串召回 |
| 模型目录 | 同上，启动时告警 |
| jieba | 分词路退化为清洗后整串 + 2-gram |
| rapidfuzz | 模糊路退化为 `SequenceMatcher` 全库比对，首次降级记 warning |
| 语义 encode 运行异常 | 本次请求跳过语义路，记 warning |

`torch` / `sentence-transformers` 已随根 `requirements.txt` 必装（版本由 `constraints.txt` 锁定），
模型目录由部署侧挂载；上表描述的是部署异常时的兜底状态，出现降级应视作部署不完整并补齐。
任何降级都不改变响应契约，也不让服务启动失败；重依赖仅在入口函数内延迟加载。

## 4. 规则表达式语法

括号 `()` / `（）` 内按 `、, ，` 拆分为 AND 组；括号外其余内容为 OR 组；组间 OR；
`停止词` 按 `、, ，` 分割，命中任一即跳过该行。参与匹配的字符串统一经
`clean_and_transform_text` 清洗（只保留中文/字母/数字、字母大写、剔除 >=5 位连续数字）。

`RuleMatcher(use_cleaned_text=False)` 可完整回退到原始实现的「关键词清洗、原文判定」行为
（关键词与停止词都作用在原文 `haystack` 上），用于回归对比；在线默认 `True`，由
根 `.env` 的 `RULE_MATCH_CLEANED_TEXT` 控制。

模糊召回用 rapidfuzz 的 `WRatio`，显式 `limit=None`
按 `FUZZY_SCORE_THRESHOLD` 召回全部候选，不再被默认 top5 截断；命中名经 `NAME→ID` 索引
直接定位，避免按名全表扫描。
