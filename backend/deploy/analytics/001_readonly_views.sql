-- text-to-SQL 的隔离层：只读账号 + 两张分析视图。
--
-- 必须用 root 执行。业务账号 orange_diary_app 只有 calorie_tracker.* 的 DML 权限，
-- 没有 CREATE USER / GRANT / CREATE VIEW，这也是"业务账号不能当隔离边界"的直接证据。
--
-- 为什么不是"视图里直接写 @current_user_id"：MySQL 8.0.26 明确拒绝
--   ERROR 1351 (HY000): View's SELECT contains a variable or parameter
-- 所以用一个 SECURITY DEFINER 函数把会话变量包一层，视图调用函数。
-- 实测（2026-11-29，calorie_tracker 1394 行）：@current_user_id=56 → 700 行，
-- =50 → 605 行，未设置 → 0 行（NULL 比较不成立，默认安全）。
--
-- 占位符 __READONLY_PASSWORD__ 由 scripts/setup_analytics_db.py 在运行时替换；
-- 不要把真实密码写进本文件（它会进 git）。

DROP VIEW IF EXISTS analytics_diet;
DROP VIEW IF EXISTS analytics_food;
DROP FUNCTION IF EXISTS analytics_current_user;

CREATE FUNCTION analytics_current_user() RETURNS BIGINT
  READS SQL DATA
  COMMENT '服务端在只读连接上设置 @current_user_id；未设置时返回 NULL，视图因此返回 0 行'
  RETURN CAST(@current_user_id AS UNSIGNED);

-- 饮食事实视图：字段用业务口径命名，模型只看到这一层，看不到底表结构。
CREATE SQL SECURITY DEFINER VIEW analytics_diet AS
SELECT
  d.id                 AS id,
  d.record_date        AS record_date,
  d.meal_type          AS meal_type,
  d.food_name_snapshot AS food_name,
  d.quantity_g         AS quantity_g,
  d.calorie_snapshot   AS kcal,
  d.protein_snapshot   AS protein_g,
  d.fat_snapshot       AS fat_g,
  d.carb_snapshot      AS carb_g,
  TIME(d.record_time)  AS eaten_at
FROM diet_record d
WHERE d.user_id = analytics_current_user();

-- 公共食物维度：不含任何用户数据，用于"这个食物多少热量"类的维度关联。
CREATE SQL SECURITY DEFINER VIEW analytics_food AS
SELECT
  f.id                 AS food_id,
  f.name               AS food_name,
  f.category           AS category,
  f.unit               AS unit,
  f.calorie_per_100g   AS kcal_per_100g,
  f.protein_per_100g   AS protein_per_100g,
  f.fat_per_100g       AS fat_per_100g,
  f.carb_per_100g      AS carb_per_100g
FROM food_item f
WHERE f.status = 'active';

-- 只读账号：两条 host 都建，避免 127.0.0.1 被解析成 localhost 时匹配不到。
CREATE USER IF NOT EXISTS 'orange_diary_ro'@'localhost' IDENTIFIED BY '__READONLY_PASSWORD__';
CREATE USER IF NOT EXISTS 'orange_diary_ro'@'%' IDENTIFIED BY '__READONLY_PASSWORD__';
ALTER USER 'orange_diary_ro'@'localhost' IDENTIFIED BY '__READONLY_PASSWORD__';
ALTER USER 'orange_diary_ro'@'%' IDENTIFIED BY '__READONLY_PASSWORD__';

-- 先清空再授权：这个账号只允许读两张视图，任何"顺手给个 SELECT ON *.*"的改动
-- 都会让隔离失效，重跑本脚本即可复位。
REVOKE ALL PRIVILEGES, GRANT OPTION FROM 'orange_diary_ro'@'localhost';
REVOKE ALL PRIVILEGES, GRANT OPTION FROM 'orange_diary_ro'@'%';

GRANT SELECT ON calorie_tracker.analytics_diet TO 'orange_diary_ro'@'localhost';
GRANT SELECT ON calorie_tracker.analytics_food TO 'orange_diary_ro'@'localhost';
GRANT EXECUTE ON FUNCTION calorie_tracker.analytics_current_user TO 'orange_diary_ro'@'localhost';
GRANT SELECT ON calorie_tracker.analytics_diet TO 'orange_diary_ro'@'%';
GRANT SELECT ON calorie_tracker.analytics_food TO 'orange_diary_ro'@'%';
GRANT EXECUTE ON FUNCTION calorie_tracker.analytics_current_user TO 'orange_diary_ro'@'%';
