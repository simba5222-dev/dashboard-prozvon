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
