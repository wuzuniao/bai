-- ======================================================
-- 一次性清理：删除 bai 库旧货币表（迁移至 auth 完成后执行）
-- 说明：执行前须已完成 bai 导出 + auth 导入校验；
--       与 create_bai_db.sql 中已移除的 coin_accounts / coin_transactions 对应。
-- ======================================================

USE `wuzuniao_bai`;

DROP TABLE IF EXISTS `coin_transactions`;
DROP TABLE IF EXISTS `coin_accounts`;
