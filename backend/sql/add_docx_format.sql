-- DOCX 格式接入：仅更新 user_books 相关列注释（无结构变更，format 长度已容纳 DOCX）
-- 幂等可重放；结构真源仍为 create_bai_db.sql
USE `wuzuniao_bai`;

ALTER TABLE `user_books`
  MODIFY COLUMN `author` VARCHAR(100) NOT NULL DEFAULT '' COMMENT '作者（EPUB/DOCX 取 dc:creator，其余本地导入暂无）',
  MODIFY COLUMN `format` VARCHAR(10) NOT NULL COMMENT 'TXT / PDF / EPUB / MD / DOCX（同名跨格式为不同书籍行）',
  MODIFY COLUMN `chapter_count` INT NOT NULL DEFAULT 0 COMMENT '章节数（txt=解析章数含序章；PDF=页数；EPUB=spine 章数；MD/DOCX=标题切章数；重导入时回填）';
