-- =============================================================
-- 字典查询表（划词查询：繁简多字典词条、读音、义项、别名、原版字形图）
-- 说明：
-- 1. 与业务同库 wuzuniao_bai；幂等可重放（CREATE TABLE IF NOT EXISTS）
-- 2. 数据由 backend/scripts/import_dictionary.py 导入，SQL 仅含表结构
-- 3. 教育部字典原文按源原样存储，不做改写/转简体；繁简别名仅用于查询匹配
-- =============================================================

USE `wuzuniao_bai`;

-- 1. 字典来源与授权/版本（同时控制横向卡片顺序与帮助卡片内容）
CREATE TABLE IF NOT EXISTS `dict_sources` (
  `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
  `source_code` VARCHAR(32) NOT NULL COMMENT 'moe_revised / moe_concised / moe_idioms / mapull / xinhua',
  `name` VARCHAR(100) NOT NULL COMMENT '卡片底部显示的书名/来源名',
  `lang` VARCHAR(16) NOT NULL DEFAULT 'zh-Hant' COMMENT 'zh-Hans / zh-Hant',
  `version` VARCHAR(64) NOT NULL DEFAULT '' COMMENT '数据版本号',
  `license` VARCHAR(100) NOT NULL DEFAULT '' COMMENT '许可名称',
  `license_url` VARCHAR(255) NOT NULL DEFAULT '' COMMENT '许可链接',
  `attribution` TEXT NULL COMMENT '正式署名文本',
  `usage_notice` MEDIUMTEXT NULL COMMENT '完整使用说明/许可说明（帮助卡片展示）',
  `source_url` VARCHAR(255) NOT NULL DEFAULT '' COMMENT '数据来源地址',
  `sort_order` INT NOT NULL DEFAULT 0 COMMENT '组内优先级（越小越主；横向顺序由服务层按简繁分组计算）',
  `enabled` TINYINT(1) NOT NULL DEFAULT 1,
  `imported_at` DATETIME NULL,
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY `uk_dict_sources_code` (`source_code`)
) COMMENT='字典数据源与授权信息';

-- 2. 词条（同源同词合并多读音；跨源/跨字体各自成卡片）
CREATE TABLE IF NOT EXISTS `dict_entries` (
  `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
  `source_code` VARCHAR(32) NOT NULL,
  `word` VARCHAR(128) COLLATE utf8mb4_bin NOT NULL COMMENT '字/词头原文（二进制排序，兼容表意文字与统一汉字可并存）',
  `word_type` TINYINT(1) NOT NULL DEFAULT 0 COMMENT '0单字 1词语 2成语 3歇后语 4谚语 5惯用语',
  `match_key` VARCHAR(128) COLLATE utf8mb4_bin NOT NULL DEFAULT '' COMMENT '归一化匹配键（仅 CJK 字符；二进制精确匹配）',
  `traditional` VARCHAR(128) COLLATE utf8mb4_bin NOT NULL DEFAULT '',
  `simplified` VARCHAR(128) COLLATE utf8mb4_bin NOT NULL DEFAULT '',
  `radical` VARCHAR(16) NOT NULL DEFAULT '',
  `strokes` INT NULL,
  `raw_json` JSON NULL COMMENT '保留字段（当前导入不落，避免大体积冗余）',
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY `uk_dict_entry_source_word` (`source_code`, `word`, `word_type`),
  KEY `idx_dict_entry_match` (`match_key`),
  KEY `idx_dict_entry_word` (`word`)
) COMMENT='字典词条';

-- 3. 读音（多音字/异读按读音分组）
CREATE TABLE IF NOT EXISTS `dict_pronunciations` (
  `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
  `entry_id` BIGINT NOT NULL,
  `pinyin` VARCHAR(255) NOT NULL DEFAULT '',
  `zhuyin` VARCHAR(255) NOT NULL DEFAULT '',
  `sort_order` INT NOT NULL DEFAULT 0,
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  KEY `idx_dict_pron_entry` (`entry_id`, `sort_order`)
) COMMENT='词条读音';

-- 4. 义项（按读音分组）
CREATE TABLE IF NOT EXISTS `dict_senses` (
  `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
  `pronunciation_id` BIGINT NOT NULL,
  `pos` VARCHAR(32) NOT NULL DEFAULT '' COMMENT '词性：名/动/形/...',
  `definition` TEXT NOT NULL COMMENT '释义原文',
  `examples` JSON NULL COMMENT '例句列表',
  `quotes` JSON NULL COMMENT '书证/引文列表',
  `synonyms` VARCHAR(255) NOT NULL DEFAULT '',
  `antonyms` VARCHAR(255) NOT NULL DEFAULT '',
  `sort_order` INT NOT NULL DEFAULT 0,
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  KEY `idx_dict_sense_pron` (`pronunciation_id`, `sort_order`)
) COMMENT='字典义项';

-- 5. 别名（繁简查询别名、歇后语谜面别名等；仅用于匹配，不改变展示原文）
CREATE TABLE IF NOT EXISTS `dict_aliases` (
  `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
  `entry_id` BIGINT NOT NULL,
  `alias` VARCHAR(128) COLLATE utf8mb4_bin NOT NULL,
  `alias_type` VARCHAR(16) NOT NULL DEFAULT '' COMMENT 's2t / t2s / xiehouyu_riddle / variant',
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY `uk_dict_alias_entry` (`entry_id`, `alias`, `alias_type`),
  KEY `idx_dict_alias_alias` (`alias`)
) COMMENT='词条查询别名';

-- 6. 原版字形图（官方字图包内的 GIF/PNG/JPG 原样存储，不跳过任何字形资源）
CREATE TABLE IF NOT EXISTS `dict_glyphs` (
  `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
  `source_code` VARCHAR(32) NOT NULL,
  `file_name` VARCHAR(128) COLLATE utf8mb4_bin NOT NULL COMMENT '原版字图文件名（原样保留）',
  `token` VARCHAR(128) COLLATE utf8mb4_bin NOT NULL DEFAULT '' COMMENT '原文字形占位符（如 &91dd._104_0.gif;）',
  `mime_type` VARCHAR(32) NOT NULL DEFAULT '' COMMENT 'image/gif / image/png / image/jpeg',
  `data` LONGBLOB NOT NULL COMMENT '原版字图二进制（原样导入）',
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY `uk_dict_glyph_source_file` (`source_code`, `file_name`),
  KEY `idx_dict_glyph_token` (`source_code`, `token`)
) COMMENT='字典原版字形图';
