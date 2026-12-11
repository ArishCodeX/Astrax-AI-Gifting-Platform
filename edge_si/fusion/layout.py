"""How the 10 agents of the Fusion swarm share Journe 2.0: what each reads and writes."""
SWARM = {
    "gifting_agent": {"reads": [], "writes": ["hamper"]},
    "esg_agent": {"reads": ["hamper"], "writes": ["esg"]},
    "csv_agent": {"reads": [], "writes": []},
    "quotation_agent": {"reads": [], "writes": []},
    "shipping_agent": {"reads": ["hamper"], "writes": ["shipping"]},
    "tax_agent": {"reads": ["hamper", "shipping"], "writes": ["tax"]},
    "inventory_agent": {"reads": ["hamper"], "writes": ["inventory"]},
    "vendor_agent": {"reads": ["hamper"], "writes": ["vendors"]},
    "greeting_card_agent": {"reads": [], "writes": ["cards"]},
    "compliance_agent": {"reads": ["hamper"], "writes": ["compliance"]},
}
