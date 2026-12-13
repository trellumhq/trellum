CREATE SCHEMA aa_warehouse;
CREATE SCHEMA retail_private;
CREATE SCHEMA zz_commerce;

CREATE TABLE retail_private.transaction_lines (
    business_date DATE NOT NULL,
    quantity INTEGER NOT NULL,
    unit_price_gbp NUMERIC(18,6) NOT NULL,
    is_cancellation INTEGER NOT NULL
);
COPY retail_private.transaction_lines FROM '/lab/retail.tsv' DELIMITER '|' ABORT ON ERROR DIRECT;

CREATE VIEW zz_commerce.daily_sales AS
SELECT business_date,
       SUM(CASE WHEN is_cancellation = 0 THEN quantity * unit_price_gbp ELSE 0 END) AS gross_revenue_gbp,
       SUM(CASE WHEN is_cancellation = 1 THEN -quantity * unit_price_gbp ELSE quantity * unit_price_gbp END) AS net_revenue_gbp,
       COUNT(*) AS transaction_lines
FROM retail_private.transaction_lines
GROUP BY business_date;

CREATE VIEW zz_commerce.sales_across_all_days AS
SELECT SUM(gross_revenue_gbp) AS gross_revenue_gbp, SUM(net_revenue_gbp) AS net_revenue_gbp
FROM zz_commerce.daily_sales;

CREATE VIEW retail_private.restricted_sales AS SELECT * FROM zz_commerce.daily_sales;

GRANT USAGE ON SCHEMA aa_warehouse, zz_commerce TO qa_reader;
GRANT SELECT ON zz_commerce.daily_sales, zz_commerce.sales_across_all_days TO qa_reader;

CREATE VIEW zz_commerce.fulfillment_batches AS
SELECT business_date, SUM(quantity * unit_price_gbp) AS day_amount_gbp
FROM retail_private.transaction_lines
GROUP BY business_date, is_cancellation;

GRANT SELECT ON zz_commerce.fulfillment_batches TO qa_reader;
