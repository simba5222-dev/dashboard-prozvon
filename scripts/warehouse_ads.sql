-- Слой mart для страницы «Каналы»: одна строка на рекламный звонок со всей цепочкой.
-- звонок -> заявка: заявка того же контакта в окне [старт-2 мин; старт+3 ч]; заявка -> сделка: связь в CRM;
-- оплата: платёж-приход по сделке (core.payment) или paid_sum в финансах сделки (core.deal_finance).
DROP TABLE IF EXISTS mart.ad_call_funnel;
CREATE TABLE mart.ad_call_funnel AS
WITH co AS (
  SELECT a.*, (SELECT o.order_id FROM core.ad_order o
                WHERE o.contact_id = a.contact_id AND a.contact_id <> ''
                  AND o.created_at BETWEEN a.started_at - interval '2 min' AND a.started_at + interval '3 hours'
                ORDER BY o.created_at LIMIT 1) AS order_id
    FROM core.ad_call a),
av AS (
  SELECT co.callid, (SELECT v.item_id FROM core.avito_call v
                      WHERE v.buyer10 = co.phone10 AND abs(extract(epoch FROM v.call_time - co.started_at)) <= 180
                      ORDER BY abs(extract(epoch FROM v.call_time - co.started_at)) LIMIT 1) AS item_id
    FROM co),
cd AS (
  SELECT co.*, av.item_id, o.number AS order_number, o.stage AS order_stage, o.kind AS order_kind, o.source AS order_source,
         (SELECT d FROM unnest(string_to_array(NULLIF(o.deal_ids,''), ',')) d LIMIT 1) AS deal_id
    FROM co JOIN av USING (callid) LEFT JOIN core.ad_order o ON o.order_id = co.order_id)
SELECT cd.callid, cd.started_at, COALESCE(NULLIF(cd.channel,''), '(линия без названия)') AS channel, cd.line10,
       cd.grp, cd.manager, cd.duration_sec, (cd.duration_sec >= 20) AS talked, cd.phone10, cd.contact_id,
       cd.item_id, it.title AS item_title,
       cd.order_id, cd.order_number, cd.order_stage, cd.order_kind, cd.order_source,
       cd.deal_id, d.number AS deal_number, d.stage AS deal_stage, d.kind AS deal_kind,
       df.sum_z, df.sum_i,
       COALESCE((SELECT sum(p.amount) FROM core.payment p WHERE p.deal_id = cd.deal_id AND p.direction = 'income'), 0)
         + 0 AS paid_in,
       COALESCE(df.paid_sum, 0) AS paid_sum,
       (EXISTS (SELECT 1 FROM core.payment p WHERE p.deal_id = cd.deal_id AND p.direction = 'income')
        OR COALESCE(df.paid_sum, 0) > 0) AS paid
  FROM cd
  LEFT JOIN core.avito_item it ON it.item_id = cd.item_id
  LEFT JOIN core.deal d ON d.id = cd.deal_id
  LEFT JOIN core.deal_finance df ON df.deal_id = cd.deal_id;
CREATE INDEX ad_call_funnel_channel ON mart.ad_call_funnel (channel, started_at);
GRANT SELECT ON mart.ad_call_funnel TO reader;
INSERT INTO core.load_log VALUES (now(), 'mart.ad_call_funnel пересобрана');

-- Расходы и стоимость по объявлениям Авито. Окно сравнения — с 1 ноября: данных по звонкам у нас с 22.10, ноябрь+декабрь
-- (с начала месяца) полные и по расходам, и по звонкам, октябрь — нет.
DROP TABLE IF EXISTS mart.avito_item_cost;
CREATE TABLE mart.avito_item_cost AS
WITH sp AS (
  SELECT item_id, sum(spend) AS spend, sum(spend_promo) AS spend_promo, sum(spend_presence) AS spend_presence,
         sum(views) AS views, sum(contacts) AS contacts
    FROM core.avito_spend WHERE month >= '2026-11' GROUP BY item_id),
cl AS (
  SELECT item_id, count(*) AS calls, count(*) FILTER (WHERE talked) AS talked,
         count(*) FILTER (WHERE order_id IS NOT NULL) AS orders,
         count(*) FILTER (WHERE order_kind = 'won') AS won,
         count(*) FILTER (WHERE deal_id IS NOT NULL) AS deals
    FROM mart.ad_call_funnel WHERE item_id IS NOT NULL AND started_at >= '2026-11-01' GROUP BY item_id)
SELECT COALESCE(sp.item_id, cl.item_id) AS item_id, i.title,
       COALESCE(sp.spend, 0) AS spend, COALESCE(sp.spend_promo, 0) AS spend_promo, COALESCE(sp.spend_presence, 0) AS spend_presence,
       COALESCE(sp.views, 0) AS views, COALESCE(sp.contacts, 0) AS contacts,
       COALESCE(cl.calls, 0) AS calls, COALESCE(cl.talked, 0) AS talked, COALESCE(cl.orders, 0) AS orders,
       COALESCE(cl.won, 0) AS won, COALESCE(cl.deals, 0) AS deals
  FROM sp FULL JOIN cl USING (item_id) LEFT JOIN core.avito_item i ON i.item_id = COALESCE(sp.item_id, cl.item_id);
GRANT SELECT ON mart.avito_item_cost TO reader;
