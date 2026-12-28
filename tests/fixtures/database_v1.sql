-- Synthetic database written by schema version 1 (one demo sale and its Z-report).
BEGIN TRANSACTION;
CREATE TABLE audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    level TEXT NOT NULL,
    detail TEXT NOT NULL,
    created_at TEXT NOT NULL
);
INSERT INTO "audit_logs" VALUES(1,'cashier1','shift_open','INFO','shift=874b7237-fdc2-4856-a861-5184d16f860e float=50000','2026-12-27T15:33:44.138021+00:00');
INSERT INTO "audit_logs" VALUES(2,'cashier1','sale_committed','INFO','invoice=FY26-27/000001 total=33460','2026-12-27T15:33:44.139114+00:00');
INSERT INTO "audit_logs" VALUES(3,'cashier1','shift_close','INFO','shift=874b7237-fdc2-4856-a861-5184d16f860e expected_cash=83460 day_total=33460','2026-12-27T15:33:44.139530+00:00');
INSERT INTO "audit_logs" VALUES(4,'fiscal','eod','INFO','Emitted Z-report for 2026-12-27 gross=33460','2026-12-27T15:33:44.378193+00:00');
CREATE TABLE fiscal_z_reports (
    z_no INTEGER PRIMARY KEY AUTOINCREMENT,
    store_id TEXT NOT NULL,
    terminal_id TEXT NOT NULL,
    business_date TEXT NOT NULL,
    receipt_count INTEGER NOT NULL,
    void_count INTEGER NOT NULL,
    gross_cents INTEGER NOT NULL,
    tax_cents INTEGER NOT NULL,
    cumulative_gross_cents INTEGER NOT NULL,
    cumulative_tax_cents INTEGER NOT NULL,
    xml_payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);
INSERT INTO "fiscal_z_reports" VALUES(1,'00101','IN00101-POS01','2026-12-27',1,0,33460,2460,33460,2460,'<FiscalZReport><ZDetail><StoreId>00101</StoreId><TerminalId>IN00101-POS01</TerminalId><BusinessDate>2026-12-27</BusinessDate><ReceiptCount>1</ReceiptCount><VoidCount>0</VoidCount><GrossCents>33460</GrossCents><TaxCents>2460</TaxCents><CashCents>33460</CashCents><CardCents>0</CardCents><MealVoucherCents>0</MealVoucherCents><OtherCents>0</OtherCents><CumulativeGrossCents>33460</CumulativeGrossCents><CumulativeTaxCents>2460</CumulativeTaxCents><TaxBuckets><Bucket rate_bps="500" base_cents="24000" cgst_cents="600" sgst_cents="600" tax_cents="1200" /><Bucket rate_bps="1800" base_cents="7000" cgst_cents="630" sgst_cents="630" tax_cents="1260" /></TaxBuckets></ZDetail></FiscalZReport>','2026-12-27T15:33:44.377355+00:00');
CREATE TABLE idc_queue (
    batch_id TEXT PRIMARY KEY,
    terminal_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at TEXT NOT NULL,
    sent_at TEXT
);
INSERT INTO "idc_queue" VALUES('5afcadc3-58d6-47c0-9fe6-377c54488ac8','IN00101-POS01','{"store_id": "00101", "terminal_id": "IN00101-POS01", "shift_id": "874b7237-fdc2-4856-a861-5184d16f860e", "business_date": "2026-12-27", "invoice_no": "FY26-27/000001", "committed_at": "2026-12-27T15:33:44.138747+00:00", "subtotal_paise": 31000, "cgst_paise": 1230, "sgst_paise": 1230, "total_paise": 33460, "tender_type": "cash", "items": [{"sku": "QSR-BGR-01", "name": "Classic Veg Burger", "qty": 2, "unit_price_paise": 12000, "gst_rate_bps": 500, "subtotal_paise": 24000, "cgst_paise": 600, "sgst_paise": 600}, {"sku": "QSR-BEV-01", "name": "Sparkling Cola (M)", "qty": 1, "unit_price_paise": 7000, "gst_rate_bps": 1800, "subtotal_paise": 7000, "cgst_paise": 630, "sgst_paise": 630}], "batch_id": "5afcadc3-58d6-47c0-9fe6-377c54488ac8"}','pending',0,NULL,'2026-12-27T15:33:44.138928+00:00',NULL);
CREATE TABLE invoice_sequences (
    financial_year TEXT PRIMARY KEY,
    last_seq INTEGER NOT NULL
);
INSERT INTO "invoice_sequences" VALUES('FY26-27',1);
CREATE TABLE products (
    sku TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    unit_price_paise INTEGER NOT NULL,
    gst_rate_bps INTEGER NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);
INSERT INTO "products" VALUES('QSR-BGR-01','Classic Veg Burger',12000,500,1);
INSERT INTO "products" VALUES('QSR-FRY-01','Salted Fries (M)',8000,500,1);
INSERT INTO "products" VALUES('QSR-BEV-01','Sparkling Cola (M)',7000,1800,1);
CREATE TABLE provisioning_runs (
    run_id TEXT PRIMARY KEY,
    terminal_id TEXT NOT NULL,
    profile_name TEXT NOT NULL,
    status TEXT NOT NULL,
    reboot_required INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    details_json TEXT NOT NULL
);
CREATE TABLE sales (
    sale_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    invoice_no TEXT UNIQUE,
    financial_year TEXT,
    shift_id TEXT NOT NULL,
    terminal_id TEXT NOT NULL,
    business_date TEXT NOT NULL,
    operator TEXT NOT NULL,
    status TEXT NOT NULL,
    subtotal_paise INTEGER NOT NULL,
    cgst_paise INTEGER NOT NULL,
    sgst_paise INTEGER NOT NULL,
    total_paise INTEGER NOT NULL,
    tendered_paise INTEGER NOT NULL DEFAULT 0,
    change_paise INTEGER NOT NULL DEFAULT 0,
    items_json TEXT NOT NULL,
    receipt_text TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    committed_at TEXT
);
INSERT INTO "sales" VALUES('5afcadc3-58d6-47c0-9fe6-377c54488ac8','demo-2026-12-27-1','FY26-27/000001','FY26-27','874b7237-fdc2-4856-a861-5184d16f860e','IN00101-POS01','2026-12-27','cashier1','committed',31000,1230,1230,33460,50000,16540,'[{"sku": "QSR-BGR-01", "name": "Classic Veg Burger", "qty": 2, "unit_price_paise": 12000, "gst_rate_bps": 500, "subtotal_paise": 24000, "cgst_paise": 600, "sgst_paise": 600}, {"sku": "QSR-BEV-01", "name": "Sparkling Cola (M)", "qty": 1, "unit_price_paise": 7000, "gst_rate_bps": 1800, "subtotal_paise": 7000, "cgst_paise": 630, "sgst_paise": 630}]','==========================================
        MERIDIAN QSR - TAX INVOICE        
Store: 00101  Till: 01
Invoice: FY26-27/000001  Date: 2026-12-27
Cashier: cashier1
------------------------------------------
Classic Veg Burger       x2     INR 240.00
  GST 5.0% (CGST INR 6.00 + SGST INR 6.00)
Sparkling Cola (M)       x1      INR 70.00
  GST 18.0% (CGST INR 6.30 + SGST INR 6.30)
------------------------------------------
Subtotal (Excl. Tax):           INR 310.00
CGST:                            INR 12.30
SGST:                            INR 12.30
TOTAL:                          INR 334.60
Cash Tendered:                  INR 500.00
Change Due:                     INR 165.40
==========================================','2026-12-27T15:33:44.138476+00:00','2026-12-27T15:33:44.138747+00:00');
CREATE TABLE shifts (
    shift_id TEXT PRIMARY KEY,
    terminal_id TEXT NOT NULL,
    operator TEXT NOT NULL,
    business_date TEXT NOT NULL,
    status TEXT NOT NULL,
    opening_float_paise INTEGER NOT NULL,
    closing_cash_paise INTEGER,
    opened_at TEXT NOT NULL,
    closed_at TEXT
);
INSERT INTO "shifts" VALUES('874b7237-fdc2-4856-a861-5184d16f860e','IN00101-POS01','cashier1','2026-12-27','closed',50000,83460,'2026-12-27T15:33:44.137837+00:00','2026-12-27T15:33:44.139362+00:00');
CREATE TABLE terminals (
    terminal_id TEXT PRIMARY KEY,
    store_id TEXT NOT NULL,
    market TEXT NOT NULL,
    role TEXT NOT NULL,
    ip_address TEXT NOT NULL,
    image_version TEXT NOT NULL,
    status TEXT NOT NULL,
    business_date TEXT NOT NULL,
    last_heartbeat TEXT NOT NULL
);
CREATE TABLE update_ledger (
    package_id TEXT PRIMARY KEY,
    version TEXT NOT NULL,
    status TEXT NOT NULL,
    checksum TEXT NOT NULL,
    reason TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE users (
    username TEXT PRIMARY KEY,
    password_salt BLOB NOT NULL,
    password_hash BLOB NOT NULL,
    role TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);
INSERT INTO "users" VALUES('cashier1',X'458CE31832BE8F75ADC54E3C9C52FC16',X'AB8BB06BFC62F4E56AF2A66760630F7E546ACDC4C453C5FD39C34813BBF033B3','cashier',1,'2026-12-27T15:33:44.117234+00:00');
CREATE UNIQUE INDEX idx_z_reports_terminal_date
    ON fiscal_z_reports (terminal_id, business_date) WHERE terminal_id <> 'UNKNOWN';
COMMIT;
