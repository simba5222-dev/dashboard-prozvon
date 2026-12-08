-- Этап 3 склада данных: единая компания по ИНН, связки, итоги по компаниям. Пересобирается после загрузок этапов 1-2.
SET client_encoding='UTF8';

DROP TABLE IF EXISTS core.company_master CASCADE;
CREATE TABLE core.company_master AS
SELECT DISTINCT ON (k) k AS master_key, id AS master_id, NULLIF(inn,'') AS inn, name, archived,
       count(*) OVER (PARTITION BY k) AS n_ids
  FROM (SELECT c.*, COALESCE(NULLIF(inn,''), 'id:' || id) AS k FROM core.company c) t
 ORDER BY k, archived, created NULLS LAST, id;
ALTER TABLE core.company_master ADD PRIMARY KEY (master_id);
CREATE INDEX company_master_inn ON core.company_master (inn);

DROP TABLE IF EXISTS core.company_xref CASCADE;
CREATE TABLE core.company_xref AS
SELECT c.id AS company_id, m.master_id, 'synergy'::text AS source
  FROM core.company c JOIN core.company_master m ON m.master_key = COALESCE(NULLIF(c.inn,''), 'id:' || c.id)
UNION
SELECT cm.dup_id, x.master_id, 'merge'
  FROM core.company_merge cm
  JOIN core.company c2 ON c2.id = cm.master_id
  JOIN core.company_master x ON x.master_key = COALESCE(NULLIF(c2.inn,''), 'id:' || c2.id)
 WHERE cm.dup_id NOT IN (SELECT id FROM core.company);
ALTER TABLE core.company_xref ADD PRIMARY KEY (company_id);
CREATE INDEX company_xref_master ON core.company_xref (master_id);

-- звонок -> компания: телефон -> контакт (core.number) -> компании контакта (первая по id; сколько их — в n_companies)
DROP TABLE IF EXISTS core.call_company;
CREATE TABLE core.call_company AS
WITH nc AS (
  SELECT n.phone10, (array_agg(x.master_id ORDER BY cc.company_id))[1] AS master_id, count(DISTINCT x.master_id) AS n_companies
    FROM core.number n
    JOIN core.contact_company cc ON cc.contact_id = n.contact_id
    JOIN core.company_xref x ON x.company_id = cc.company_id
   GROUP BY n.phone10)
SELECT c.uid AS call_uid, nc.master_id, nc.n_companies
  FROM core.call c JOIN nc ON nc.phone10 = right(regexp_replace(c.client_phone, '\D', '', 'g'), 10);
ALTER TABLE core.call_company ADD PRIMARY KEY (call_uid);
CREATE INDEX call_company_master ON core.call_company (master_id);

-- представления с единым ключом компании
CREATE OR REPLACE VIEW core.deal_x AS
  SELECT d.*, x.master_id FROM core.deal d LEFT JOIN core.company_xref x ON x.company_id = d.company_id;
CREATE OR REPLACE VIEW core.invoice_x AS
  SELECT i.*, COALESCE(x.master_id, m.master_id) AS master_id
    FROM core.invoice i LEFT JOIN core.company_xref x ON x.company_id = i.payer_id
    LEFT JOIN core.company_master m ON m.inn = i.payer_inn;
CREATE OR REPLACE VIEW core.onec_receipt_x AS
  SELECT r.*, m.master_id FROM core.onec_receipt r LEFT JOIN core.company_master m ON m.inn = r.inn;
CREATE OR REPLACE VIEW core.onec_realization_x AS
  SELECT r.*, m.master_id FROM core.onec_realization r LEFT JOIN core.company_master m ON m.inn = r.inn;
CREATE OR REPLACE VIEW core.deal_finance_x AS
  SELECT f.*, m.master_id FROM core.deal_finance f LEFT JOIN core.company_master m ON m.inn = f.inn_z;

-- итоги по компании
DROP TABLE IF EXISTS mart.company_summary;
CREATE TABLE mart.company_summary AS
SELECT m.master_id, m.inn, m.name, m.n_ids,
       d.deals, d.first_deal, d.last_deal,
       f.deals_fin, f.sum_z, f.sum_i, f.sum_z - f.sum_i AS delta,
       i.invoices, i.invoiced,
       r.receipts, r.received,
       b.balance,
       k.calls, k.last_call
  FROM core.company_master m
  LEFT JOIN (SELECT master_id, count(*) deals, min(created) first_deal, max(created) last_deal FROM core.deal_x GROUP BY 1) d USING (master_id)
  LEFT JOIN (SELECT master_id, count(*) deals_fin, sum(sum_z) sum_z, sum(sum_i) sum_i FROM core.deal_finance_x GROUP BY 1) f USING (master_id)
  LEFT JOIN (SELECT master_id, count(*) invoices, sum(amount) invoiced FROM core.invoice_x GROUP BY 1) i USING (master_id)
  LEFT JOIN (SELECT master_id, count(*) receipts, sum(amount) received FROM core.onec_receipt_x GROUP BY 1) r USING (master_id)
  LEFT JOIN (SELECT x.master_id, sum(b.amount) balance FROM core.company_balance b JOIN core.company_xref x ON x.company_id = b.company_id GROUP BY 1) b USING (master_id)
  LEFT JOIN (SELECT cc.master_id, count(*) calls, max(c.started_at) last_call FROM core.call_company cc JOIN core.call c ON c.uid = cc.call_uid GROUP BY 1) k USING (master_id);
ALTER TABLE mart.company_summary ADD PRIMARY KEY (master_id);

INSERT INTO core.load_log VALUES (now(), 'этап 3: единая компания и итоги');
