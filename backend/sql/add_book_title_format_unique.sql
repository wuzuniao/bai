-- =============================================================
-- 增量变更：同名书跨格式使用不同 id
-- user_books 唯一键由 (user_id, title) 改为 (user_id, title, format)
-- 幂等：索引存在性经 information_schema 判断，重复执行无副作用
-- 说明：历史同名跨格式已共用一行（后导入格式覆盖前格式），本脚本不追溯拆分
-- =============================================================

SET @has_old := (
  SELECT COUNT(*) FROM information_schema.statistics
  WHERE table_schema = DATABASE() AND table_name = 'user_books' AND index_name = 'uk_ub_user_title'
);
SET @drop_old := IF(@has_old > 0, 'ALTER TABLE `user_books` DROP INDEX `uk_ub_user_title`', 'SELECT 1');
PREPARE stmt_drop FROM @drop_old;
EXECUTE stmt_drop;
DEALLOCATE PREPARE stmt_drop;

SET @has_new := (
  SELECT COUNT(*) FROM information_schema.statistics
  WHERE table_schema = DATABASE() AND table_name = 'user_books' AND index_name = 'uk_ub_user_title_format'
);
SET @add_new := IF(
  @has_new = 0,
  'ALTER TABLE `user_books` ADD UNIQUE KEY `uk_ub_user_title_format` (`user_id`, `title`, `format`)',
  'SELECT 1'
);
PREPARE stmt_add FROM @add_new;
EXECUTE stmt_add;
DEALLOCATE PREPARE stmt_add;
