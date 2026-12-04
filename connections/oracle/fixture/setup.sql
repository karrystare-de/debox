-- debox disposable Oracle fixture.
-- Run as SYSTEM against the pluggable database (FREEPDB1). Re-runnable: drops
-- and recreates the fixture accounts. The passwords below are throwaway values
-- for the disposable container only; never reuse them elsewhere.
--
-- Each statement ends with a line holding only "/" so the file runs unchanged
-- in SQL*Plus, SQLcl and the debox test harness.

WHENEVER SQLERROR EXIT FAILURE

BEGIN
  FOR u IN (SELECT username FROM all_users
            WHERE username IN ('DEBOX_OWNER', 'DEBOX_READER', 'DEBOX_MINIMAL')) LOOP
    EXECUTE IMMEDIATE 'DROP USER ' || u.username || ' CASCADE';
  END LOOP;
  FOR r IN (SELECT role FROM dba_roles WHERE role = 'DEBOX_READ_ROLE') LOOP
    EXECUTE IMMEDIATE 'DROP ROLE ' || r.role;
  END LOOP;
END;
/

-- Schema owner with a small synthetic banking model.
CREATE USER debox_owner IDENTIFIED BY "debox_owner_pw" QUOTA 50M ON users
/
GRANT CREATE SESSION, CREATE TABLE, CREATE VIEW, CREATE PROCEDURE, CREATE SEQUENCE TO debox_owner
/

CREATE TABLE debox_owner.customers (
  customer_id   NUMBER(10)     PRIMARY KEY,
  full_name     VARCHAR2(200)  NOT NULL,
  country_code  CHAR(2),
  created_at    TIMESTAMP WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL
)
/
COMMENT ON TABLE debox_owner.customers IS 'Synthetic customers for debox fixtures'
/
CREATE TABLE debox_owner.accounts (
  account_id    NUMBER(12)     PRIMARY KEY,
  customer_id   NUMBER(10)     NOT NULL REFERENCES debox_owner.customers,
  currency      CHAR(3)        NOT NULL,
  balance       NUMBER(18, 2)  DEFAULT 0 NOT NULL,
  opened_on     DATE           NOT NULL
)
/
CREATE TABLE debox_owner.transactions (
  transaction_id NUMBER(16)    PRIMARY KEY,
  account_id     NUMBER(12)    NOT NULL REFERENCES debox_owner.accounts,
  amount         NUMBER(18, 2) NOT NULL,
  booked_at      TIMESTAMP     NOT NULL,
  memo           NVARCHAR2(200)
)
/
COMMENT ON COLUMN debox_owner.accounts.balance IS 'Current balance in the account currency'
/
ALTER TABLE debox_owner.accounts ADD CONSTRAINT accounts_currency_ck
  CHECK (currency = UPPER(currency))
/
CREATE INDEX debox_owner.accounts_customer_ix ON debox_owner.accounts (customer_id, opened_on DESC)
/
CREATE INDEX debox_owner.customers_name_ix ON debox_owner.customers (UPPER(full_name))
/
-- Range-partitioned daily balances for catalog and partition fixtures.
CREATE TABLE debox_owner.daily_balances (
  account_id  NUMBER(12)    NOT NULL,
  as_of       DATE          NOT NULL,
  balance     NUMBER(18, 2) NOT NULL,
  CONSTRAINT daily_balances_pk PRIMARY KEY (account_id, as_of)
)
PARTITION BY RANGE (as_of) (
  PARTITION p2024h1 VALUES LESS THAN (DATE '2024-07-01'),
  PARTITION p2024h2 VALUES LESS THAN (DATE '2025-01-01')
)
/
CREATE SEQUENCE debox_owner.transaction_seq START WITH 1000
/
CREATE OR REPLACE TRIGGER debox_owner.transactions_bi
  BEFORE INSERT ON debox_owner.transactions FOR EACH ROW
  WHEN (new.transaction_id IS NULL)
BEGIN
  :new.transaction_id := debox_owner.transaction_seq.NEXTVAL;
END;
/
CREATE VIEW debox_owner.customer_balances AS
  SELECT c.customer_id, c.full_name, SUM(a.balance) AS total_balance
  FROM debox_owner.customers c
  JOIN debox_owner.accounts a ON a.customer_id = c.customer_id
  GROUP BY c.customer_id, c.full_name
/
CREATE OR REPLACE PACKAGE debox_owner.banking_api AS
  FUNCTION account_count(p_customer_id IN NUMBER) RETURN NUMBER;
END banking_api;
/
CREATE OR REPLACE PACKAGE BODY debox_owner.banking_api AS
  FUNCTION account_count(p_customer_id IN NUMBER) RETURN NUMBER IS
    n NUMBER;
  BEGIN
    SELECT COUNT(*) INTO n FROM debox_owner.accounts WHERE customer_id = p_customer_id;
    RETURN n;
  END account_count;
END banking_api;
/

INSERT INTO debox_owner.customers (customer_id, full_name, country_code)
  VALUES (1, 'Nguyễn Văn An', 'VN')
/
INSERT INTO debox_owner.customers (customer_id, full_name, country_code)
  VALUES (2, 'Jane Example', 'GB')
/
-- Round-trip edge cases: NULL, non-ASCII text and both sides of a DST change
-- (Europe/London moves from GMT to BST at 01:00 UTC on 2026-03-29).
INSERT INTO debox_owner.customers VALUES
  (3, 'Zoë Null-Country', NULL, TIMESTAMP '2026-03-29 02:30:00 Europe/London')
/
INSERT INTO debox_owner.customers VALUES
  (4, 'Trần Thị Bình', 'VN', TIMESTAMP '2026-03-29 00:30:00 Europe/London')
/
INSERT INTO debox_owner.accounts VALUES (100, 1, 'VND', 2500000, DATE '2024-01-15')
/
INSERT INTO debox_owner.accounts VALUES (101, 2, 'GBP', 1200.50, DATE '2024-03-01')
/
INSERT INTO debox_owner.transactions VALUES (1, 100, 500000, TIMESTAMP '2024-02-01 09:30:00', N'Lương tháng 1')
/
INSERT INTO debox_owner.transactions VALUES (2, 101, -40.25, TIMESTAMP '2024-03-05 14:00:00', N'Card payment')
/
INSERT INTO debox_owner.daily_balances VALUES (100, DATE '2024-03-31', 2500000)
/
INSERT INTO debox_owner.daily_balances VALUES (101, DATE '2024-09-30', 1200.50)
/
COMMIT
/
BEGIN
  DBMS_STATS.GATHER_SCHEMA_STATS('DEBOX_OWNER');
END;
/

-- Read role: customers, accounts and the view, plus execute on the package.
-- TRANSACTIONS is deliberately left out so reports show a denied table.
CREATE ROLE debox_read_role
/
GRANT SELECT ON debox_owner.customers TO debox_read_role
/
GRANT SELECT ON debox_owner.accounts TO debox_read_role
/
GRANT SELECT ON debox_owner.customer_balances TO debox_read_role
/
GRANT EXECUTE ON debox_owner.banking_api TO debox_read_role
/

-- Scoped read-only account that gets its access through the role.
CREATE USER debox_reader IDENTIFIED BY "debox_reader_pw"
/
GRANT CREATE SESSION TO debox_reader
/
GRANT debox_read_role TO debox_reader
/

-- Account that can only log in.
CREATE USER debox_minimal IDENTIFIED BY "debox_minimal_pw"
/
GRANT CREATE SESSION TO debox_minimal
/
