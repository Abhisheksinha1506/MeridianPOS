# MeridianPOS — Detailed Architecture & Diagrams

This document illustrates the target 100% store-terminal architecture, data flows, state machines, and database relationships.

---

## 1. Store-Level System Topology

```mermaid
flowchart TB
    subgraph Till["POS Terminal (Linux / 127.0.0.1 now -> TLS+Auth for Multi-Device)"]
        CLI["CLI / Future Web Cashier UI"]
        Reg["Register Engine (Catalog, Cart, GST, Shifts, Sales)"]
        Sec["DBAuthManager + AllowlistedCommandRunner"]
        DB[("SQLite WAL DB (meridian_pos.db)")]
        HAL["Peripheral HAL (Drawer, Printer, Payment, Fiscal)"]
        IDC_C["IDCTransferClient (Store-and-Forward Queue)"]
        GUM_C["UpdateManager (OTA Poller & Staging)"]
        Prov["ProvisioningEngine (Plugins & Profiles)"]
    end

    subgraph StoreServices["Store Services (Loopback Now -> Back-Office Server Later)"]
        WS["WayStationServer (HTTP/TLS + Bearer Auth)"]
        KVS["KVS / ORB Kitchen Nodes"]
        IDC_S["IDCTargetServer (TCP/TLS + HMAC)"]
        BO["Back-Office Config & Update Share"]
    end

    CLI --> Reg
    Reg --> Sec
    Reg --> DB
    Reg --> HAL
    Reg --> IDC_C
    WS --> DB
    WS --> KVS
    IDC_C -->|"TLS + HMAC JSON"| IDC_S
    GUM_C -->|"Signed Manifest + SHA-256"| BO
    Prov --> DB
```

---

## 2. Crash-Safe Sale & Recovery Sequence

```mermaid
sequenceDiagram
    participant C as Cashier
    participant Auth as DBAuthManager
    participant Sale as SaleService
    participant DB as SQLite (WAL)
    participant HAL as Drawer & Printer
    participant IDC as IDCTransferClient

    C->>Auth: authenticate(username, password)
    Auth-->>C: SessionToken
    C->>Sale: complete_cash_sale(token, shift, cart, tendered, idempotency_key)
    Sale->>DB: Check idempotency_key
    alt Already committed
        DB-->>Sale: Existing SaleReceipt
        Sale-->>C: Return existing receipt (no duplicate)
    else New sale
        Sale->>DB: INSERT sales (status='pending_payment')
        Note over Sale,DB: If SIGKILL occurs here, recover_incomplete_sales() cleans up on restart
        Sale->>DB: BEGIN IMMEDIATE -> allocate FY seq -> UPDATE status='committed' -> COMMIT
        Sale->>HAL: open_drawer() & print_receipt()
        Sale->>IDC: enqueue(sale_payload)
        Sale-->>C: Return SaleReceipt (FY26-27/000001)
    end
```

---

## 3. Shift & Business Day State Machine

```mermaid
stateDiagram-v2
    [*] --> Closed : Terminal Boot
    Closed --> Open : "open_shift(token, float_paise)"
    Open --> Open : "complete_cash_sale / void / drop / pickup"
    Open --> Closed : "close_shift(token) -> ShiftCloseReport"
    Closed --> EOD_Done : "FiscalManager.end_of_day(date) -> Z-Report"
    EOD_Done --> [*]
```

---

## 4. Provisioning & Boot Sync Lifecycle

```mermaid
flowchart LR
    Boot["Systemd Pre-Start / Boot"] --> Integrity["SQLite PRAGMA integrity_check"]
    Integrity --> Recover["SaleService.recover_incomplete_sales()"]
    Recover --> Sync["BootSynchronizer (Upload Diagnostics + Pull Signed Configs)"]
    Sync --> ProvCheck{"Provisioning Profile Changed?"}
    ProvCheck -->|Yes| RunProv["ProvisioningEngine.execute(profile)"]
    RunProv --> RebootCheck{"reboot.flag exists?"}
    RebootCheck -->|Yes| Reboot["Controlled Reboot & Resume"]
    RebootCheck -->|No| StartApp["Start POS & WayStation"]
    ProvCheck -->|No| StartApp
```

---

## 5. Core Database Entity-Relationship Diagram

```mermaid
erDiagram
    USERS ||--o{ SHIFTS : opens
    SHIFTS ||--o{ SALES : contains
    INVOICE_SEQUENCES ||--o{ SALES : numbers
    TERMINALS ||--o{ PROVISIONING_RUNS : records
    TERMINALS ||--o{ IDC_QUEUE : emits
    SHIFTS ||--o{ CASH_MOVEMENTS : tracks

    USERS {
        text username PK
        blob password_salt
        blob password_hash
        text role
    }
    SHIFTS {
        text shift_id PK
        text terminal_id
        text operator
        text business_date
        text status
        int opening_float_paise
        int closing_cash_paise
    }
    SALES {
        text sale_id PK
        text idempotency_key UK
        text invoice_no UK
        text financial_year
        text shift_id FK
        text status
        int total_paise
    }
    INVOICE_SEQUENCES {
        text financial_year PK
        int last_seq
    }
```
