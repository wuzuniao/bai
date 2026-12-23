-- =============================================================
-- 无足鸟古诗词学习助手（bai）业务库建库脚本
-- 说明：
-- 1. 仅表结构、不含数据行；幂等可重放（CREATE DATABASE / TABLE 均带 IF NOT EXISTS）
-- 2. 用户与认证相关数据一律归 auth 服务（wuzuniao_yonghu 库），
--    本库禁止创建用户表，禁止存储令牌、密码哈希等认证凭证
-- 3. 业务表随业务功能迭代在本文件追加；增量变更同步追加 add_*.sql 并回填本脚本
-- =============================================================

CREATE DATABASE IF NOT EXISTS `wuzuniao_bai`
  DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

USE `wuzuniao_bai`;

-- =============================================================
-- 阅读业务表（书籍正文文件不落库，仅存用户端沙盒；后端只保存元数据）
-- =============================================================

-- 1. 用户书籍元数据（书架列表 + 阅读进度恢复的唯一数据源；同用户「书名 + 格式」唯一，重导入同书同格式复用同一行实现跨设备关联）
CREATE TABLE IF NOT EXISTS `user_books` (
  `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
  `user_id` BIGINT NOT NULL COMMENT '业务用户 id（JWT sub）',
  `title` VARCHAR(200) NOT NULL COMMENT '书名（导入时取文件名去扩展名；同用户内按「书名+格式」唯一，跨设备关联进度与笔记）',
  `author` VARCHAR(100) NOT NULL DEFAULT '' COMMENT '作者（EPUB/DOCX/MOBI/AZW3 取文档元数据，其余本地导入暂无）',
  `format` VARCHAR(10) NOT NULL COMMENT 'TXT / PDF / EPUB / MD / DOCX / MOBI / AZW3（同名跨格式为不同书籍行）',
  `size` BIGINT NOT NULL DEFAULT 0 COMMENT '文件字节数（重导入时回填）',
  `chapter_count` INT NOT NULL DEFAULT 0 COMMENT '章节数（txt=解析章数含序章；PDF=页数；EPUB=spine 章数；MD/DOCX=标题切章数；MOBI/AZW3=解析分节章数；重导入时回填）',
  `has_preface` TINYINT(1) NOT NULL DEFAULT 0 COMMENT '序章存在性（txt/MD 兜底规则与 EPUB 前置 spine 产生；导入时固化，重导入时回填）',
  `sort_order` INT NOT NULL DEFAULT 0 COMMENT '书架手动排序（越小越前）',
  `card_style` VARCHAR(10) NOT NULL DEFAULT 'plain' COMMENT '书架卡片样式（plain=纯白 / photo=深灰）',
  `last_read_at` DATETIME NULL COMMENT '最近阅读时刻（NULL=未读）',
  `last_chapter` INT NOT NULL DEFAULT -1 COMMENT '最近章 id（-1=未读；PDF 恒 -1）',
  `last_page_index` INT NOT NULL DEFAULT 0 COMMENT '章内页码 0-based（txt 恢复定位）',
  `last_scroll_top` INT NOT NULL DEFAULT 0 COMMENT '滚动模式滚动位置 px（txt 恢复定位）',
  `last_percent` INT NOT NULL DEFAULT 0 COMMENT '阅读百分比 0-100（PDF / EPUB / MOBI / AZW3 用）',
  `pdf_ratio` DECIMAL(10,4) NOT NULL DEFAULT 0 COMMENT 'PDF 首页高/宽比（页面布局参数）',
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY `uk_ub_user_title_format` (`user_id`, `title`, `format`),
  KEY `idx_user_books_lastread` (`user_id`, `last_read_at`)
) COMMENT='用户书籍元数据';

-- 2. 阅读划线与想法（合一：note_type 区分；划线=章+段+区间集合，想法=跨章选区+文本快照+正文）
CREATE TABLE IF NOT EXISTS `reading_notes` (
  `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
  `user_id` BIGINT NOT NULL,
  `book_id` BIGINT NOT NULL COMMENT '所属书籍（user_books.id，应用层级联）',
  `note_type` TINYINT(1) NOT NULL COMMENT '0=划线 1=想法',
  `cid` INT NOT NULL DEFAULT 0 COMMENT '划线章 id（type=0；type=1 置 0）',
  `origin` INT NOT NULL DEFAULT 0 COMMENT '划线段索引（type=0；type=1 置 0）',
  `ranges` JSON NULL COMMENT '段内字符闭区间 [[start,end],...]（type=0 专用）',
  `from_cid` INT NOT NULL DEFAULT 0 COMMENT '选区起点章 id（type=1；type=0 置 0）',
  `from_origin` INT NOT NULL DEFAULT 0 COMMENT '选区起点段（type=1）',
  `from_start` INT NOT NULL DEFAULT 0 COMMENT '选区起点字符（type=1）',
  `to_cid` INT NOT NULL DEFAULT 0 COMMENT '选区终点章 id（type=1）',
  `to_origin` INT NOT NULL DEFAULT 0 COMMENT '选区终点段（type=1）',
  `to_end` INT NOT NULL DEFAULT 0 COMMENT '选区终点字符（type=1）',
  `quote` TEXT NULL COMMENT '划线文本快照（type=1）',
  `content` TEXT NULL COMMENT '想法正文（type=1；type=0 为 NULL）',
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  KEY `idx_rn_user_book` (`user_id`, `book_id`, `note_type`, `cid`, `origin`),
  KEY `idx_rn_user_created` (`user_id`, `created_at`)
) COMMENT='阅读划线与想法（合一）';

-- 3. 阅读书签（纯定位记录，与笔记语义分立）
CREATE TABLE IF NOT EXISTS `reading_bookmarks` (
  `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
  `user_id` BIGINT NOT NULL,
  `book_id` BIGINT NOT NULL COMMENT '所属书籍（user_books.id，应用层级联）',
  `chapter_id` INT NOT NULL COMMENT '章 id',
  `page_index` INT NOT NULL DEFAULT 0 COMMENT '章内页码 0-based',
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY `uk_rb_pos` (`user_id`, `book_id`, `chapter_id`, `page_index`),
  KEY `idx_rb_user_book` (`user_id`, `book_id`)
) COMMENT='阅读书签';

-- 4. 每日阅读时长统计（书架统计卡与总阅读时长；按日 upsert 累加）
CREATE TABLE IF NOT EXISTS `reading_daily_stats` (
  `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
  `user_id` BIGINT NOT NULL,
  `stat_date` DATE NOT NULL COMMENT '统计日期（东八区）',
  `minutes` INT NOT NULL DEFAULT 0 COMMENT '当日累计阅读分钟数（按日封顶 1440）',
  `last_report_at` DATETIME NULL COMMENT '节奏校验锚点：最近一次受理时长上报的服务器时刻（NULL=尚无上报）',
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY `uk_rds_user_date` (`user_id`, `stat_date`),
  KEY `idx_rds_date_user` (`stat_date`, `user_id`, `minutes`)
) COMMENT='每日阅读时长统计';

-- 5. 用户阅读偏好（单行 JSON：阅读设置 字号/翻页/主题/字体 + 书架排序模式）
CREATE TABLE IF NOT EXISTS `user_preferences` (
  `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
  `user_id` BIGINT NOT NULL COMMENT '业务用户 id（JWT sub）',
  `prefs` JSON NOT NULL COMMENT '偏好配置（reader_settings：字号/翻页/主题/字体；bookshelf_sort：书架排序）',
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY `uk_up_user` (`user_id`)
) COMMENT='用户阅读偏好';

-- =============================================================
-- 活动奖励表（货币 / 签到 / 阅读档位；业务规则见 app/services/reward_service.py 常量）
-- =============================================================

-- 6. 货币账户（金银铜余额；铜/银满 100 自动进位，余额恒 0-99）
CREATE TABLE IF NOT EXISTS `coin_accounts` (
  `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
  `user_id` BIGINT NOT NULL COMMENT '业务用户 id（JWT sub）',
  `copper` INT NOT NULL DEFAULT 0 COMMENT '铜币余额（进位后恒 0-99）',
  `silver` INT NOT NULL DEFAULT 0 COMMENT '银币余额（进位后恒 0-99）',
  `gold` INT NOT NULL DEFAULT 0 COMMENT '金币余额',
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY `uk_ca_user` (`user_id`)
) COMMENT='货币账户（金银铜余额）';

-- 7. 货币流水（全部金银铜变动明细；「今日已获铜币」=当日 checkin/reading 铜币入账汇总）
CREATE TABLE IF NOT EXISTS `coin_transactions` (
  `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
  `user_id` BIGINT NOT NULL,
  `coin_type` TINYINT(1) NOT NULL COMMENT '币种 0=铜 1=银 2=金',
  `amount` INT NOT NULL COMMENT '变动量（正=入账 负=扣减；自动兑换产生成对增减流水）',
  `source` VARCHAR(32) NOT NULL COMMENT '来源 checkin=每日签到 / reading=阅读档位奖励 / exchange=自动兑换 / consume=商城消费',
  `source_id` VARCHAR(64) NOT NULL DEFAULT '' COMMENT '来源单据 id（签到/领取记录 id；兑换为空）',
  `remark` VARCHAR(100) NOT NULL DEFAULT '' COMMENT '变动说明',
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  KEY `idx_ct_user_time` (`user_id`, `created_at`)
) COMMENT='货币流水';

-- 8. 每日签到记录（一人一日一行；连续天数由本周记录推导，不落冗余字段；
--    会员补签行 is_makeup=1，奖励按被补日星期基准档发放）
CREATE TABLE IF NOT EXISTS `checkin_records` (
  `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
  `user_id` BIGINT NOT NULL,
  `checkin_date` DATE NOT NULL COMMENT '签到日期（东八区）',
  `reward` INT NOT NULL DEFAULT 0 COMMENT '发放铜币数（按星期定档）',
  `is_makeup` TINYINT NOT NULL DEFAULT 0 COMMENT '是否补签 0=正常签到 1=会员补签（奖励按被补日星期基准档）',
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY `uk_cr_user_date` (`user_id`, `checkin_date`)
) COMMENT='每日签到记录';

-- 9. 阅读档位奖励领取记录（按日按档唯一：达成后随分钟上报自动发放，余额变动不影响领取状态、不重复发放）
CREATE TABLE IF NOT EXISTS `reading_reward_claims` (
  `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
  `user_id` BIGINT NOT NULL,
  `claim_date` DATE NOT NULL COMMENT '达成统计日期（东八区）',
  `tier_minutes` INT NOT NULL COMMENT '档位阈值分钟数（5/30/120/360/720）',
  `reward` INT NOT NULL DEFAULT 0 COMMENT '发放铜币数（基础+额外赠送）',
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY `uk_rrc_user_date_tier` (`user_id`, `claim_date`, `tier_minutes`)
) COMMENT='阅读时长档位奖励领取记录';

-- 10. 阅读会话流水（按书/时段明细账；时长聚合真源仍是 reading_daily_stats，离线补传场景两账不保证一致；
--     口径与时长统计一致：minutes 向下取整，<1 分钟不入账；书籍删除时会话流水保留，
--     book_title 为落库时书名快照，删书后按书统计仍能展示书名）
CREATE TABLE IF NOT EXISTS `reading_sessions` (
  `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
  `user_id` BIGINT NOT NULL COMMENT '业务用户 id（JWT sub）',
  `book_id` BIGINT NOT NULL COMMENT '书籍 id（user_books.id；删书后保留孤儿行）',
  `book_title` VARCHAR(200) NOT NULL DEFAULT '' COMMENT '书名快照（落库时从 user_books.title 取）',
  `source` VARCHAR(10) NOT NULL DEFAULT 'txt' COMMENT '阅读来源 txt / pdf / epub / md / docx / mobi / azw3 / listen（听书）',
  `started_at` DATETIME NOT NULL COMMENT '会话起算时刻（客户端本地时刻）',
  `ended_at` DATETIME NOT NULL COMMENT '会话结算时刻',
  `minutes` INT NOT NULL DEFAULT 0 COMMENT '会话分钟数（向下取整，与时长统计口径一致）',
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  KEY `idx_rs_user_book` (`user_id`, `book_id`),
  KEY `idx_rs_user_started` (`user_id`, `started_at`)
) COMMENT='阅读会话流水（按书/时段明细账）';

-- =============================================================
-- 字典查询表（与 backend/sql/add_dictionary_tables.sql 同步维护）
-- 数据由 backend/scripts/import_dictionary.py 导入，SQL 仅含表结构
-- =============================================================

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


-- =============================================================
-- 古诗词数据表（13 张正文表 + 1 张作者表）
-- 说明：
-- 1. 与业务同库 wuzuniao_bai；幂等可重放（CREATE TABLE IF NOT EXISTS）
-- 2. 数据由 backend/scripts/import_poetry.py 导入，SQL 仅含表结构
-- 3. 正文表只保存数据内容本身，不设随机/展示/计数等业务字段
-- 4. poem_key 为层级唯一标识（名称→名称+作者→名称+作者+表行号），全局唯一由导入审计保证
-- 5. lines_json 按句保存字级拼音（chars: [{char, pinyin}]，punct: 句末标点）
-- 6. raw_json 保留源条目完整字段及校验通过的补充信息（序/注/异文等）
-- =============================================================

USE `wuzuniao_bai`;

-- 0. 作者表（所有正文表共用，author_id 应用层关联，不设物理外键）
CREATE TABLE IF NOT EXISTS `poem_authors` (
  `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
  `name` VARCHAR(128) COLLATE utf8mb4_bin NOT NULL COMMENT '作者显示名',
  `dynasty` VARCHAR(32) COLLATE utf8mb4_bin NOT NULL DEFAULT '' COMMENT '朝代',
  `aliases` JSON NULL COMMENT '别名/异名列表',
  `courtesy_name` VARCHAR(128) NOT NULL DEFAULT '' COMMENT '字',
  `art_name` VARCHAR(128) NOT NULL DEFAULT '' COMMENT '号',
  `birth_year` INT NULL COMMENT '出生年（公元，负数=公元前）',
  `death_year` INT NULL COMMENT '去世年',
  `birth_place` VARCHAR(128) NOT NULL DEFAULT '' COMMENT '籍贯/出生地',
  `death_place` VARCHAR(128) NOT NULL DEFAULT '' COMMENT '卒地',
  `biography` MEDIUMTEXT NULL COMMENT '生平/小传',
  `occupations` JSON NULL COMMENT '职业列表',
  `period` VARCHAR(64) NOT NULL DEFAULT '' COMMENT '时期（如 Early Tang）',
  `gender` VARCHAR(16) NOT NULL DEFAULT '' COMMENT '性别',
  `wikidata_id` VARCHAR(32) NOT NULL DEFAULT '' COMMENT 'Wikidata QID',
  `cbdb_id` VARCHAR(32) NOT NULL DEFAULT '' COMMENT 'CBDB ID',
  `viaf_id` VARCHAR(32) NOT NULL DEFAULT '' COMMENT 'VIAF ID',
  `loc_id` VARCHAR(64) NOT NULL DEFAULT '' COMMENT 'Library of Congress ID',
  `wikipedia_url` VARCHAR(255) NOT NULL DEFAULT '',
  `wikisource_url` VARCHAR(255) NOT NULL DEFAULT '',
  `image_url` VARCHAR(255) NOT NULL DEFAULT '',
  `source_uid` VARCHAR(128) COLLATE utf8mb4_bin NOT NULL DEFAULT '' COMMENT '来源标识',
  `source_type` VARCHAR(32) NOT NULL DEFAULT '' COMMENT '来源类型：chinese_poetry/openqts/yuding/wikidata/cbdb/manual',
  `raw_json` JSON NULL COMMENT '外部来源原始元数据',
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY `uk_poem_author_name_dynasty` (`name`, `dynasty`),
  KEY `idx_poem_author_wikidata` (`wikidata_id`),
  KEY `idx_poem_author_cbdb` (`cbdb_id`)
) COMMENT='古诗词作者信息';

-- 1. 全唐诗
CREATE TABLE IF NOT EXISTS `poem_tangshi` (
  `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
  `poem_key` VARCHAR(512) COLLATE utf8mb4_bin NOT NULL COMMENT '层级唯一标识（不可变，纠错变更时迁移笔记）',
  `source_uid` VARCHAR(128) COLLATE utf8mb4_bin NOT NULL DEFAULT '' COMMENT '源记录 id/UUID/稳定 hash',
  `title` VARCHAR(255) NOT NULL DEFAULT '',
  `author_id` BIGINT NULL,
  `author_name` VARCHAR(128) NOT NULL DEFAULT '',
  `dynasty` VARCHAR(32) NOT NULL DEFAULT '',
  `collection` VARCHAR(64) NOT NULL DEFAULT '',
  `volume` VARCHAR(64) NOT NULL DEFAULT '',
  `section` VARCHAR(255) NOT NULL DEFAULT '',
  `chapter` VARCHAR(255) NOT NULL DEFAULT '',
  `rhythmic` VARCHAR(128) NOT NULL DEFAULT '',
  `raw_content` MEDIUMTEXT NOT NULL COMMENT '源 paragraphs 原样拼接',
  `lines_json` JSON NOT NULL COMMENT '按句拆分，字级拼音',
  `pinyin_source` VARCHAR(32) NOT NULL DEFAULT '',
  `pinyin_version` VARCHAR(64) NOT NULL DEFAULT '',
  `raw_json` JSON NULL COMMENT '源条目完整字段及补充信息',
  `content_hash` VARCHAR(64) NOT NULL DEFAULT '' COMMENT '去标点空白后的内容 hash',
  `interchange_group` VARCHAR(64) NOT NULL DEFAULT '' COMMENT '互见诗分组标识（非互见为空）',
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY `uk_poem_tangshi_key` (`poem_key`),
  KEY `idx_poem_tangshi_source` (`source_uid`),
  KEY `idx_poem_tangshi_hash` (`content_hash`),
  KEY `idx_poem_tangshi_author` (`author_id`),
  KEY `idx_poem_tangshi_interchange` (`interchange_group`)
) COMMENT='全唐诗';

-- 2. 全宋诗
CREATE TABLE IF NOT EXISTS `poem_songshi` (
  `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
  `poem_key` VARCHAR(512) COLLATE utf8mb4_bin NOT NULL,
  `source_uid` VARCHAR(128) COLLATE utf8mb4_bin NOT NULL DEFAULT '',
  `title` VARCHAR(255) NOT NULL DEFAULT '',
  `author_id` BIGINT NULL,
  `author_name` VARCHAR(128) NOT NULL DEFAULT '',
  `dynasty` VARCHAR(32) NOT NULL DEFAULT '',
  `collection` VARCHAR(64) NOT NULL DEFAULT '',
  `volume` VARCHAR(64) NOT NULL DEFAULT '',
  `section` VARCHAR(255) NOT NULL DEFAULT '',
  `chapter` VARCHAR(255) NOT NULL DEFAULT '',
  `rhythmic` VARCHAR(128) NOT NULL DEFAULT '',
  `raw_content` MEDIUMTEXT NOT NULL,
  `lines_json` JSON NOT NULL,
  `pinyin_source` VARCHAR(32) NOT NULL DEFAULT '',
  `pinyin_version` VARCHAR(64) NOT NULL DEFAULT '',
  `raw_json` JSON NULL,
  `content_hash` VARCHAR(64) NOT NULL DEFAULT '',
  `interchange_group` VARCHAR(64) NOT NULL DEFAULT '',
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY `uk_poem_songshi_key` (`poem_key`),
  KEY `idx_poem_songshi_source` (`source_uid`),
  KEY `idx_poem_songshi_hash` (`content_hash`),
  KEY `idx_poem_songshi_author` (`author_id`),
  KEY `idx_poem_songshi_interchange` (`interchange_group`)
) COMMENT='全宋诗';

-- 3. 全宋词
CREATE TABLE IF NOT EXISTS `poem_songci` (
  `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
  `poem_key` VARCHAR(512) COLLATE utf8mb4_bin NOT NULL,
  `source_uid` VARCHAR(128) COLLATE utf8mb4_bin NOT NULL DEFAULT '',
  `title` VARCHAR(255) NOT NULL DEFAULT '',
  `author_id` BIGINT NULL,
  `author_name` VARCHAR(128) NOT NULL DEFAULT '',
  `dynasty` VARCHAR(32) NOT NULL DEFAULT '',
  `collection` VARCHAR(64) NOT NULL DEFAULT '',
  `volume` VARCHAR(64) NOT NULL DEFAULT '',
  `section` VARCHAR(255) NOT NULL DEFAULT '',
  `chapter` VARCHAR(255) NOT NULL DEFAULT '',
  `rhythmic` VARCHAR(128) NOT NULL DEFAULT '',
  `raw_content` MEDIUMTEXT NOT NULL,
  `lines_json` JSON NOT NULL,
  `pinyin_source` VARCHAR(32) NOT NULL DEFAULT '',
  `pinyin_version` VARCHAR(64) NOT NULL DEFAULT '',
  `raw_json` JSON NULL,
  `content_hash` VARCHAR(64) NOT NULL DEFAULT '',
  `interchange_group` VARCHAR(64) NOT NULL DEFAULT '',
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY `uk_poem_songci_key` (`poem_key`),
  KEY `idx_poem_songci_source` (`source_uid`),
  KEY `idx_poem_songci_hash` (`content_hash`),
  KEY `idx_poem_songci_author` (`author_id`),
  KEY `idx_poem_songci_interchange` (`interchange_group`)
) COMMENT='全宋词';

-- 4. 五代词（花间集/南唐二主词）
CREATE TABLE IF NOT EXISTS `poem_wudaici` (
  `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
  `poem_key` VARCHAR(512) COLLATE utf8mb4_bin NOT NULL,
  `source_uid` VARCHAR(128) COLLATE utf8mb4_bin NOT NULL DEFAULT '',
  `title` VARCHAR(255) NOT NULL DEFAULT '',
  `author_id` BIGINT NULL,
  `author_name` VARCHAR(128) NOT NULL DEFAULT '',
  `dynasty` VARCHAR(32) NOT NULL DEFAULT '',
  `collection` VARCHAR(64) NOT NULL DEFAULT '',
  `volume` VARCHAR(64) NOT NULL DEFAULT '',
  `section` VARCHAR(255) NOT NULL DEFAULT '',
  `chapter` VARCHAR(255) NOT NULL DEFAULT '',
  `rhythmic` VARCHAR(128) NOT NULL DEFAULT '',
  `raw_content` MEDIUMTEXT NOT NULL,
  `lines_json` JSON NOT NULL,
  `pinyin_source` VARCHAR(32) NOT NULL DEFAULT '',
  `pinyin_version` VARCHAR(64) NOT NULL DEFAULT '',
  `raw_json` JSON NULL,
  `content_hash` VARCHAR(64) NOT NULL DEFAULT '',
  `interchange_group` VARCHAR(64) NOT NULL DEFAULT '',
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY `uk_poem_wudaici_key` (`poem_key`),
  KEY `idx_poem_wudaici_source` (`source_uid`),
  KEY `idx_poem_wudaici_hash` (`content_hash`),
  KEY `idx_poem_wudaici_author` (`author_id`),
  KEY `idx_poem_wudaici_interchange` (`interchange_group`)
) COMMENT='五代词';

-- 5. 元曲
CREATE TABLE IF NOT EXISTS `poem_yuanqu` (
  `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
  `poem_key` VARCHAR(512) COLLATE utf8mb4_bin NOT NULL,
  `source_uid` VARCHAR(128) COLLATE utf8mb4_bin NOT NULL DEFAULT '',
  `title` VARCHAR(255) NOT NULL DEFAULT '',
  `author_id` BIGINT NULL,
  `author_name` VARCHAR(128) NOT NULL DEFAULT '',
  `dynasty` VARCHAR(32) NOT NULL DEFAULT '',
  `collection` VARCHAR(64) NOT NULL DEFAULT '',
  `volume` VARCHAR(64) NOT NULL DEFAULT '',
  `section` VARCHAR(255) NOT NULL DEFAULT '',
  `chapter` VARCHAR(255) NOT NULL DEFAULT '',
  `rhythmic` VARCHAR(128) NOT NULL DEFAULT '',
  `raw_content` MEDIUMTEXT NOT NULL,
  `lines_json` JSON NOT NULL,
  `pinyin_source` VARCHAR(32) NOT NULL DEFAULT '',
  `pinyin_version` VARCHAR(64) NOT NULL DEFAULT '',
  `raw_json` JSON NULL,
  `content_hash` VARCHAR(64) NOT NULL DEFAULT '',
  `interchange_group` VARCHAR(64) NOT NULL DEFAULT '',
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY `uk_poem_yuanqu_key` (`poem_key`),
  KEY `idx_poem_yuanqu_source` (`source_uid`),
  KEY `idx_poem_yuanqu_hash` (`content_hash`),
  KEY `idx_poem_yuanqu_author` (`author_id`),
  KEY `idx_poem_yuanqu_interchange` (`interchange_group`)
) COMMENT='元曲';

-- 6. 诗经
CREATE TABLE IF NOT EXISTS `poem_shijing` (
  `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
  `poem_key` VARCHAR(512) COLLATE utf8mb4_bin NOT NULL,
  `source_uid` VARCHAR(128) COLLATE utf8mb4_bin NOT NULL DEFAULT '',
  `title` VARCHAR(255) NOT NULL DEFAULT '',
  `author_id` BIGINT NULL,
  `author_name` VARCHAR(128) NOT NULL DEFAULT '',
  `dynasty` VARCHAR(32) NOT NULL DEFAULT '',
  `collection` VARCHAR(64) NOT NULL DEFAULT '',
  `volume` VARCHAR(64) NOT NULL DEFAULT '',
  `section` VARCHAR(255) NOT NULL DEFAULT '',
  `chapter` VARCHAR(255) NOT NULL DEFAULT '',
  `rhythmic` VARCHAR(128) NOT NULL DEFAULT '',
  `raw_content` MEDIUMTEXT NOT NULL,
  `lines_json` JSON NOT NULL,
  `pinyin_source` VARCHAR(32) NOT NULL DEFAULT '',
  `pinyin_version` VARCHAR(64) NOT NULL DEFAULT '',
  `raw_json` JSON NULL,
  `content_hash` VARCHAR(64) NOT NULL DEFAULT '',
  `interchange_group` VARCHAR(64) NOT NULL DEFAULT '',
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY `uk_poem_shijing_key` (`poem_key`),
  KEY `idx_poem_shijing_source` (`source_uid`),
  KEY `idx_poem_shijing_hash` (`content_hash`),
  KEY `idx_poem_shijing_author` (`author_id`),
  KEY `idx_poem_shijing_interchange` (`interchange_group`)
) COMMENT='诗经';

-- 7. 楚辞
CREATE TABLE IF NOT EXISTS `poem_chuci` (
  `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
  `poem_key` VARCHAR(512) COLLATE utf8mb4_bin NOT NULL,
  `source_uid` VARCHAR(128) COLLATE utf8mb4_bin NOT NULL DEFAULT '',
  `title` VARCHAR(255) NOT NULL DEFAULT '',
  `author_id` BIGINT NULL,
  `author_name` VARCHAR(128) NOT NULL DEFAULT '',
  `dynasty` VARCHAR(32) NOT NULL DEFAULT '',
  `collection` VARCHAR(64) NOT NULL DEFAULT '',
  `volume` VARCHAR(64) NOT NULL DEFAULT '',
  `section` VARCHAR(255) NOT NULL DEFAULT '',
  `chapter` VARCHAR(255) NOT NULL DEFAULT '',
  `rhythmic` VARCHAR(128) NOT NULL DEFAULT '',
  `raw_content` MEDIUMTEXT NOT NULL,
  `lines_json` JSON NOT NULL,
  `pinyin_source` VARCHAR(32) NOT NULL DEFAULT '',
  `pinyin_version` VARCHAR(64) NOT NULL DEFAULT '',
  `raw_json` JSON NULL,
  `content_hash` VARCHAR(64) NOT NULL DEFAULT '',
  `interchange_group` VARCHAR(64) NOT NULL DEFAULT '',
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY `uk_poem_chuci_key` (`poem_key`),
  KEY `idx_poem_chuci_source` (`source_uid`),
  KEY `idx_poem_chuci_hash` (`content_hash`),
  KEY `idx_poem_chuci_author` (`author_id`),
  KEY `idx_poem_chuci_interchange` (`interchange_group`)
) COMMENT='楚辞';

-- 8. 别集（纳兰性德/曹操诗集/文选玉台独有诗）
CREATE TABLE IF NOT EXISTS `poem_anthology` (
  `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
  `poem_key` VARCHAR(512) COLLATE utf8mb4_bin NOT NULL,
  `source_uid` VARCHAR(128) COLLATE utf8mb4_bin NOT NULL DEFAULT '',
  `title` VARCHAR(255) NOT NULL DEFAULT '',
  `author_id` BIGINT NULL,
  `author_name` VARCHAR(128) NOT NULL DEFAULT '',
  `dynasty` VARCHAR(32) NOT NULL DEFAULT '',
  `collection` VARCHAR(64) NOT NULL DEFAULT '',
  `volume` VARCHAR(64) NOT NULL DEFAULT '',
  `section` VARCHAR(255) NOT NULL DEFAULT '',
  `chapter` VARCHAR(255) NOT NULL DEFAULT '',
  `rhythmic` VARCHAR(128) NOT NULL DEFAULT '',
  `raw_content` MEDIUMTEXT NOT NULL,
  `lines_json` JSON NOT NULL,
  `pinyin_source` VARCHAR(32) NOT NULL DEFAULT '',
  `pinyin_version` VARCHAR(64) NOT NULL DEFAULT '',
  `raw_json` JSON NULL,
  `content_hash` VARCHAR(64) NOT NULL DEFAULT '',
  `interchange_group` VARCHAR(64) NOT NULL DEFAULT '',
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY `uk_poem_anthology_key` (`poem_key`),
  KEY `idx_poem_anthology_source` (`source_uid`),
  KEY `idx_poem_anthology_hash` (`content_hash`),
  KEY `idx_poem_anthology_author` (`author_id`),
  KEY `idx_poem_anthology_interchange` (`interchange_group`)
) COMMENT='别集';

-- 9. 古文观止
CREATE TABLE IF NOT EXISTS `poem_guwen` (
  `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
  `poem_key` VARCHAR(512) COLLATE utf8mb4_bin NOT NULL,
  `source_uid` VARCHAR(128) COLLATE utf8mb4_bin NOT NULL DEFAULT '',
  `title` VARCHAR(255) NOT NULL DEFAULT '',
  `author_id` BIGINT NULL,
  `author_name` VARCHAR(128) NOT NULL DEFAULT '',
  `dynasty` VARCHAR(32) NOT NULL DEFAULT '',
  `collection` VARCHAR(64) NOT NULL DEFAULT '',
  `volume` VARCHAR(64) NOT NULL DEFAULT '',
  `section` VARCHAR(255) NOT NULL DEFAULT '',
  `chapter` VARCHAR(255) NOT NULL DEFAULT '',
  `rhythmic` VARCHAR(128) NOT NULL DEFAULT '',
  `raw_content` MEDIUMTEXT NOT NULL,
  `lines_json` JSON NOT NULL,
  `pinyin_source` VARCHAR(32) NOT NULL DEFAULT '',
  `pinyin_version` VARCHAR(64) NOT NULL DEFAULT '',
  `raw_json` JSON NULL,
  `content_hash` VARCHAR(64) NOT NULL DEFAULT '',
  `interchange_group` VARCHAR(64) NOT NULL DEFAULT '',
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY `uk_poem_guwen_key` (`poem_key`),
  KEY `idx_poem_guwen_source` (`source_uid`),
  KEY `idx_poem_guwen_hash` (`content_hash`),
  KEY `idx_poem_guwen_author` (`author_id`),
  KEY `idx_poem_guwen_interchange` (`interchange_group`)
) COMMENT='古文观止';

-- 10. 经部（四书五经除诗经 + 论语）
CREATE TABLE IF NOT EXISTS `poem_classics` (
  `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
  `poem_key` VARCHAR(512) COLLATE utf8mb4_bin NOT NULL,
  `source_uid` VARCHAR(128) COLLATE utf8mb4_bin NOT NULL DEFAULT '',
  `title` VARCHAR(255) NOT NULL DEFAULT '',
  `author_id` BIGINT NULL,
  `author_name` VARCHAR(128) NOT NULL DEFAULT '',
  `dynasty` VARCHAR(32) NOT NULL DEFAULT '',
  `collection` VARCHAR(64) NOT NULL DEFAULT '',
  `volume` VARCHAR(64) NOT NULL DEFAULT '',
  `section` VARCHAR(255) NOT NULL DEFAULT '',
  `chapter` VARCHAR(255) NOT NULL DEFAULT '',
  `rhythmic` VARCHAR(128) NOT NULL DEFAULT '',
  `raw_content` MEDIUMTEXT NOT NULL,
  `lines_json` JSON NOT NULL,
  `pinyin_source` VARCHAR(32) NOT NULL DEFAULT '',
  `pinyin_version` VARCHAR(64) NOT NULL DEFAULT '',
  `raw_json` JSON NULL,
  `content_hash` VARCHAR(64) NOT NULL DEFAULT '',
  `interchange_group` VARCHAR(64) NOT NULL DEFAULT '',
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY `uk_poem_classics_key` (`poem_key`),
  KEY `idx_poem_classics_source` (`source_uid`),
  KEY `idx_poem_classics_hash` (`content_hash`),
  KEY `idx_poem_classics_author` (`author_id`),
  KEY `idx_poem_classics_interchange` (`interchange_group`)
) COMMENT='经部（四书五经除诗经、论语）';

-- 11. 蒙学
CREATE TABLE IF NOT EXISTS `poem_mengxue` (
  `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
  `poem_key` VARCHAR(512) COLLATE utf8mb4_bin NOT NULL,
  `source_uid` VARCHAR(128) COLLATE utf8mb4_bin NOT NULL DEFAULT '',
  `title` VARCHAR(255) NOT NULL DEFAULT '',
  `author_id` BIGINT NULL,
  `author_name` VARCHAR(128) NOT NULL DEFAULT '',
  `dynasty` VARCHAR(32) NOT NULL DEFAULT '',
  `collection` VARCHAR(64) NOT NULL DEFAULT '',
  `volume` VARCHAR(64) NOT NULL DEFAULT '',
  `section` VARCHAR(255) NOT NULL DEFAULT '',
  `chapter` VARCHAR(255) NOT NULL DEFAULT '',
  `rhythmic` VARCHAR(128) NOT NULL DEFAULT '',
  `raw_content` MEDIUMTEXT NOT NULL,
  `lines_json` JSON NOT NULL,
  `pinyin_source` VARCHAR(32) NOT NULL DEFAULT '',
  `pinyin_version` VARCHAR(64) NOT NULL DEFAULT '',
  `raw_json` JSON NULL,
  `content_hash` VARCHAR(64) NOT NULL DEFAULT '',
  `interchange_group` VARCHAR(64) NOT NULL DEFAULT '',
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY `uk_poem_mengxue_key` (`poem_key`),
  KEY `idx_poem_mengxue_source` (`source_uid`),
  KEY `idx_poem_mengxue_hash` (`content_hash`),
  KEY `idx_poem_mengxue_author` (`author_id`),
  KEY `idx_poem_mengxue_interchange` (`interchange_group`)
) COMMENT='蒙学';

-- 12. 赋
CREATE TABLE IF NOT EXISTS `poem_fu` (
  `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
  `poem_key` VARCHAR(512) COLLATE utf8mb4_bin NOT NULL,
  `source_uid` VARCHAR(128) COLLATE utf8mb4_bin NOT NULL DEFAULT '',
  `title` VARCHAR(255) NOT NULL DEFAULT '',
  `author_id` BIGINT NULL,
  `author_name` VARCHAR(128) NOT NULL DEFAULT '',
  `dynasty` VARCHAR(32) NOT NULL DEFAULT '',
  `collection` VARCHAR(64) NOT NULL DEFAULT '',
  `volume` VARCHAR(64) NOT NULL DEFAULT '',
  `section` VARCHAR(255) NOT NULL DEFAULT '',
  `chapter` VARCHAR(255) NOT NULL DEFAULT '',
  `rhythmic` VARCHAR(128) NOT NULL DEFAULT '',
  `raw_content` MEDIUMTEXT NOT NULL,
  `lines_json` JSON NOT NULL,
  `pinyin_source` VARCHAR(32) NOT NULL DEFAULT '',
  `pinyin_version` VARCHAR(64) NOT NULL DEFAULT '',
  `raw_json` JSON NULL,
  `content_hash` VARCHAR(64) NOT NULL DEFAULT '',
  `interchange_group` VARCHAR(64) NOT NULL DEFAULT '',
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY `uk_poem_fu_key` (`poem_key`),
  KEY `idx_poem_fu_source` (`source_uid`),
  KEY `idx_poem_fu_hash` (`content_hash`),
  KEY `idx_poem_fu_author` (`author_id`),
  KEY `idx_poem_fu_interchange` (`interchange_group`)
) COMMENT='赋';

-- 13. 乐府诗集
CREATE TABLE IF NOT EXISTS `poem_yuefu` (
  `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
  `poem_key` VARCHAR(512) COLLATE utf8mb4_bin NOT NULL,
  `source_uid` VARCHAR(128) COLLATE utf8mb4_bin NOT NULL DEFAULT '',
  `title` VARCHAR(255) NOT NULL DEFAULT '',
  `author_id` BIGINT NULL,
  `author_name` VARCHAR(128) NOT NULL DEFAULT '',
  `dynasty` VARCHAR(32) NOT NULL DEFAULT '',
  `collection` VARCHAR(64) NOT NULL DEFAULT '',
  `volume` VARCHAR(64) NOT NULL DEFAULT '',
  `section` VARCHAR(255) NOT NULL DEFAULT '',
  `chapter` VARCHAR(255) NOT NULL DEFAULT '',
  `rhythmic` VARCHAR(128) NOT NULL DEFAULT '',
  `raw_content` MEDIUMTEXT NOT NULL,
  `lines_json` JSON NOT NULL,
  `pinyin_source` VARCHAR(32) NOT NULL DEFAULT '',
  `pinyin_version` VARCHAR(64) NOT NULL DEFAULT '',
  `raw_json` JSON NULL,
  `content_hash` VARCHAR(64) NOT NULL DEFAULT '',
  `interchange_group` VARCHAR(64) NOT NULL DEFAULT '',
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY `uk_poem_yuefu_key` (`poem_key`),
  KEY `idx_poem_yuefu_source` (`source_uid`),
  KEY `idx_poem_yuefu_hash` (`content_hash`),
  KEY `idx_poem_yuefu_author` (`author_id`),
  KEY `idx_poem_yuefu_interchange` (`interchange_group`)
) COMMENT='乐府诗集';

