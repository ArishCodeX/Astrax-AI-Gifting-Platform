# Fusion engine: the 10-agent swarm

Each agent runs on its own: own tool, own CRAG grader, own per-agent lock, own DevOps health record.
The only thing they share is **Journe 2.0**, the per-conversation memory stack. Arrows into Journe are writes, arrows out are reads.

```mermaid
flowchart LR
    ORG["Sub-Organizer Pool<br/>5 to 10, scaled by Zenith"]

    subgraph CORE["Core agents (Parts 1-8)"]
        direction TB
        GIFT["Gifting Agent<br/>OR-Tools CP-SAT knapsack"]
        ESG["ESG Agent<br/>carbon + plastic calculator"]
        CSV["CSV Agent<br/>employee lists"]
        QUOTE["Quotation Agent<br/>quotes, POs, approvals"]
    end

    subgraph FUSION["Fusion agents (new)"]
        direction TB
        SHIP["Shipping Agent<br/>courier cost, zones, days"]
        TAX["Tax Agent<br/>CGST / SGST / IGST"]
        INV["Inventory Agent<br/>stock + eco substitutes"]
        VEN["Vendor Agent<br/>certified suppliers, lead time"]
        CARD["Greeting Card Agent<br/>occasion messages"]
        COMP["Compliance Agent<br/>gift policy + greenwashing"]
    end

    subgraph JOURNE["Journe 2.0 shared memory stack (per conversation)"]
        direction TB
        H[("hamper")]
        S[("shipping")]
        T[("tax")]
        I[("inventory")]
        V[("vendors")]
        C[("cards")]
        E[("esg")]
        K[("compliance")]
    end

    HSI["Human SI<br/>CEO queue"]

    ORG --> CORE
    ORG --> FUSION

    GIFT -->|writes| H
    H -->|reads| ESG
    ESG -->|writes| E
    H -->|reads| SHIP
    SHIP -->|writes| S
    H -->|reads| TAX
    S -->|reads| TAX
    TAX -->|writes| T
    H -->|reads| INV
    INV -->|writes| I
    H -->|reads| VEN
    VEN -->|writes| V
    CARD -->|writes| C
    H -->|reads| COMP
    COMP -->|writes| K
    COMP -->|"policy block: needs_human"| HSI

    classDef core fill:#E8F5E9,stroke:#2E7D32,stroke-width:2px,color:#1B5E20
    classDef fusion fill:#E3F2FD,stroke:#1565C0,stroke-width:2px,color:#0D47A1
    classDef mem fill:#FFF3E0,stroke:#E65100,stroke-width:2px,color:#BF360C
    classDef org fill:#EDE7F6,stroke:#5E35B1,stroke-width:2px,color:#311B92
    classDef human fill:#FCE4EC,stroke:#AD1457,stroke-width:3px,color:#880E4F
    class GIFT,ESG,CSV,QUOTE core
    class SHIP,TAX,INV,VEN,CARD,COMP fusion
    class H,S,T,I,V,C,E,K mem
    class ORG org
    class HSI human
```

| Agent | Tool | Reads from Journe | Writes to Journe | What its CRAG grader re-checks |
|---|---|---|---|---|
| Gifting | `optimize_hamper` (OR-Tools) | - | hamper | budget, eco tag, stock |
| ESG | `calculate_esg` | hamper | esg | totals against catalog values |
| CSV | LLM only | - | - | - |
| Quotation | LLM only | - | - | - |
| Shipping | `estimate_shipping` | hamper | shipping | weight from the catalog, total = per hamper x quantity |
| Tax | `calculate_gst` | hamper, shipping | tax | prices from the catalog, tax and CGST/SGST split add up |
| Inventory | `check_stock` | hamper | inventory | every item checked, stock matches catalog, substitutes in stock |
| Vendor | `find_vendors` | hamper | vendors | every category answered, vendor MOQ and capacity fit the order |
| Greeting Card | `write_cards` | - | cards | length limit, `{first_name}` merge field, no greenwashing words |
| Compliance | `check_compliance` | hamper | compliance | every item checked, value matches catalog; a policy block goes to the CEO |

Courier rates, GST rates, the vendor directory and the gift policy in `edge_si/fusion/tools.py` are **sample data**. Replace them with real figures before using them with a customer.
