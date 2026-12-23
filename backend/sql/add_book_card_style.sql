-- 书架书籍卡片样式（按书存储，替代原全局 bookshelf_style 偏好；默认纯白）
-- 幂等可重放（ADD COLUMN IF NOT EXISTS）
USE `wuzuniao_bai`;

ALTER TABLE `user_books`
  ADD COLUMN IF NOT EXISTS `card_style` VARCHAR(10) NOT NULL DEFAULT 'plain' COMMENT '书架卡片样式（plain=纯白 / photo=深灰）' AFTER `sort_order`;
