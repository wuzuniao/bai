-- 字典来源展示文案修订（幂等可重放；仅数据更新，无表结构变更）
-- 1) 开源仓库词典显示中文名且不含“新华字典”字样（mapull 已为《汉语拼音辞典》，无需改动）
UPDATE `dict_sources`
SET `name` = '《汉语字典》',
    `attribution` = REPLACE(`attribution`, '中华新华字典数据库', '汉语字典'),
    `usage_notice` = REPLACE(`usage_notice`, '中华新华字典数据库', '汉语字典')
WHERE `source_code` = 'xinhua';

-- 2) 数据来源中的“中华民国”统一改为“台湾”（含兼容已替换为“台湾省”的库）
UPDATE `dict_sources`
SET `attribution` = REPLACE(REPLACE(REPLACE(`attribution`, '中華民國', '台湾'), '中华民国', '台湾'), '台湾省', '台湾'),
    `usage_notice` = REPLACE(REPLACE(REPLACE(`usage_notice`, '中華民國', '台湾'), '中华民国', '台湾'), '台湾省', '台湾')
WHERE `source_code` IN ('moe_revised', 'moe_concised', 'moe_idioms');
