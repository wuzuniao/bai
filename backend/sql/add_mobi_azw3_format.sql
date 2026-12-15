-- MOBI / AZW3 格式接入（未登录会话 source 白名单补 docx）：仅更新列注释（无结构变更，format/source 长度已容纳）
-- 幂等可重放；结构真源仍为 create_bai_db.sql
USE `wuzuniao_bai`;

ALTER TABLE `user_books`
  MODIFY COLUMN `author` VARCHAR(100) NOT NULL DEFAULT '' COMMENT '作者（EPUB/DOCX/MOBI/AZW3 取文档元数据，其余本地导入暂无）',
  MODIFY COLUMN `format` VARCHAR(10) NOT NULL COMMENT 'TXT / PDF / EPUB / MD / DOCX / MOBI / AZW3（同名跨格式为不同书籍行）',
  MODIFY COLUMN `chapter_count` INT NOT NULL DEFAULT 0 COMMENT '章节数（txt=解析章数含序章；PDF=页数；EPUB=spine 章数；MD/DOCX=标题切章数；MOBI/AZW3=解析分节章数；重导入时回填）',
  MODIFY COLUMN `last_percent` INT NOT NULL DEFAULT 0 COMMENT '阅读百分比 0-100（PDF / EPUB / MOBI / AZW3 用）';

ALTER TABLE `reading_sessions`
  MODIFY COLUMN `source` VARCHAR(10) NOT NULL DEFAULT 'txt' COMMENT '阅读器类型 txt / pdf / epub / md / docx / mobi / azw3';
