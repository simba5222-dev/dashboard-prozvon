-- Воронка рекламных звонков по каналам (поток 1). Запуск: psql -f на складе под reader.
-- Звонок -> заявка: заявка того же контакта создана в окне [старт-2 мин; старт+3 ч] (её заводит наш разбор после звонка).
-- Заявка -> сделка: связь заявки со сделкой в CRM. Оплата: по сделке есть платёж в core.payment или paid_sum в финансах сделки.
WITH c AS (
  SELECT a.*, (a.duration_sec >= 20) AS talked FROM core.ad_call a
), co AS (
  SELECT c.callid, c.channel, c.talked, c.contact_id,
         (SELECT o.order_id FROM core.ad_order o WHERE o.contact_id = c.contact_id AND c.contact_id <> ''
             AND o.created_at BETWEEN c.started_at - interval '2 min' AND c.started_at + interval '3 hours'
           ORDER BY o.created_at LIMIT 1) AS order_id
    FROM c
), cd AS (
  SELECT co.*, o.stage AS order_stage, o.kind AS order_kind,
         (SELECT d FROM unnest(string_to_array(NULLIF(o.deal_ids,''), ',')) d LIMIT 1) AS deal_id
    FROM co LEFT JOIN core.ad_order o ON o.order_id = co.order_id
), cp AS (
  SELECT cd.*, df.sum_z, df.sum_i,
         (EXISTS (SELECT 1 FROM core.payment p WHERE p.deal_id = cd.deal_id AND p.direction = 'income')
          OR COALESCE(df.paid_sum, 0) > 0) AS paid
    FROM cd LEFT JOIN core.deal_finance df ON df.deal_id = cd.deal_id
)
SELECT COALESCE(NULLIF(channel,''), '(линия без названия)') AS "канал",
       count(*) AS "звонков",
       count(*) FILTER (WHERE talked) AS "разговор ≥20 с",
       count(*) FILTER (WHERE contact_id <> '') AS "клиент найден в CRM",
       count(*) FILTER (WHERE order_id IS NOT NULL) AS "заявка",
       count(*) FILTER (WHERE order_kind = 'won') AS "заявка выиграна",
       count(*) FILTER (WHERE deal_id IS NOT NULL) AS "сделка",
       count(*) FILTER (WHERE paid) AS "оплата",
       round(sum(sum_z) FILTER (WHERE paid)) AS "сумма З по оплаченным, ₽",
       round(sum(sum_z - sum_i) FILTER (WHERE paid)) AS "дельта З−И, ₽"
  FROM cp GROUP BY 1 ORDER BY 2 DESC;
