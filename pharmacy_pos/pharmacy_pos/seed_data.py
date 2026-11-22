"""
Pharmacy POS — Sample Data Seeder
Run with: bench --site pharmacypos.cx execute pharmacy_pos_seed.seed_data
Or directly: bench --site pharmacypos.cx execute seed_data.seed_all
"""
import frappe
from frappe.utils import today, add_days, now_datetime, flt
import random

COMPANY    = "My Pharmacy"
WAREHOUSE  = "Stores - MP"
PRICE_LIST = "Standard Selling"

# ── Medicines ────────────────────────────────────────────────────────────────
MEDICINES = [
    # (item_code, item_name, generic_name, salt_composition, strength, dosage_form,
    #  manufacturer, standard_rate, is_otc, requires_rx, controlled, pack_size, storage)
    ("PARA-500", "Panadol 500mg", "Paracetamol", "Paracetamol 500mg",
     "500mg", "Tablet", "GlaxoSmithKline", 25.00, 1, 0, 0, "10 tablets/strip", "Room Temperature"),
    ("PARA-250S", "Calpol Syrup 250mg/5ml", "Paracetamol", "Paracetamol 250mg/5ml",
     "250mg/5ml", "Syrup", "GlaxoSmithKline", 85.00, 1, 0, 0, "60ml bottle", "Room Temperature"),
    ("AMOX-500", "Amoxil 500mg", "Amoxicillin", "Amoxicillin Trihydrate 500mg",
     "500mg", "Capsule", "Pfizer", 120.00, 0, 1, 0, "14 capsules/pack", "Room Temperature"),
    ("AMOX-250S", "Amoxil Syrup 250mg", "Amoxicillin", "Amoxicillin 250mg/5ml",
     "250mg/5ml", "Syrup", "Pfizer", 165.00, 0, 1, 0, "100ml bottle", "Room Temperature"),
    ("AUGM-625", "Augmentin 625mg", "Amoxicillin+Clavulanate", "Amoxicillin 500mg + Clavulanate 125mg",
     "625mg", "Tablet", "GlaxoSmithKline", 320.00, 0, 1, 0, "14 tablets/pack", "Room Temperature"),
    ("AZITH-500", "Zithromax 500mg", "Azithromycin", "Azithromycin 500mg",
     "500mg", "Tablet", "Pfizer", 280.00, 0, 1, 0, "3 tablets/pack", "Room Temperature"),
    ("CIPRO-500", "Cipro 500mg", "Ciprofloxacin", "Ciprofloxacin HCl 500mg",
     "500mg", "Tablet", "Bayer", 95.00, 0, 1, 0, "10 tablets/strip", "Room Temperature"),
    ("METRO-400", "Flagyl 400mg", "Metronidazole", "Metronidazole 400mg",
     "400mg", "Tablet", "Sanofi", 55.00, 0, 1, 0, "21 tablets/pack", "Room Temperature"),
    ("OMEP-20", "Risek 20mg", "Omeprazole", "Omeprazole 20mg",
     "20mg", "Capsule", "AGP Pharma", 180.00, 0, 1, 0, "14 capsules/pack", "Room Temperature"),
    ("OMEP-40", "Risek 40mg", "Omeprazole", "Omeprazole 40mg",
     "40mg", "Capsule", "AGP Pharma", 280.00, 0, 1, 0, "14 capsules/pack", "Room Temperature"),
    ("ESOM-40", "Nexium 40mg", "Esomeprazole", "Esomeprazole Magnesium 40mg",
     "40mg", "Capsule", "AstraZeneca", 420.00, 0, 1, 0, "14 capsules/pack", "Keep Away from Light"),
    ("METF-500", "Glucophage 500mg", "Metformin", "Metformin HCl 500mg",
     "500mg", "Tablet", "Merck", 65.00, 0, 1, 0, "30 tablets/pack", "Room Temperature"),
    ("METF-1000", "Glucophage 1000mg", "Metformin", "Metformin HCl 1000mg",
     "1000mg", "Tablet", "Merck", 120.00, 0, 1, 0, "30 tablets/pack", "Room Temperature"),
    ("GLIM-2", "Amaryl 2mg", "Glimepiride", "Glimepiride 2mg",
     "2mg", "Tablet", "Sanofi", 310.00, 0, 1, 0, "30 tablets/pack", "Room Temperature"),
    ("ATENV-50", "Tenormin 50mg", "Atenolol", "Atenolol 50mg",
     "50mg", "Tablet", "AstraZeneca", 85.00, 0, 1, 0, "28 tablets/pack", "Room Temperature"),
    ("AMLO-5", "Norvasc 5mg", "Amlodipine", "Amlodipine Besylate 5mg",
     "5mg", "Tablet", "Pfizer", 350.00, 0, 1, 0, "30 tablets/pack", "Room Temperature"),
    ("AMLO-10", "Norvasc 10mg", "Amlodipine", "Amlodipine Besylate 10mg",
     "10mg", "Tablet", "Pfizer", 580.00, 0, 1, 0, "30 tablets/pack", "Room Temperature"),
    ("LOSA-50", "Cozaar 50mg", "Losartan", "Losartan Potassium 50mg",
     "50mg", "Tablet", "MSD", 420.00, 0, 1, 0, "28 tablets/pack", "Room Temperature"),
    ("ATOR-20", "Lipitor 20mg", "Atorvastatin", "Atorvastatin Calcium 20mg",
     "20mg", "Tablet", "Pfizer", 480.00, 0, 1, 0, "30 tablets/pack", "Room Temperature"),
    ("IBUPR-400", "Brufen 400mg", "Ibuprofen", "Ibuprofen 400mg",
     "400mg", "Tablet", "Abbott", 55.00, 1, 0, 0, "10 tablets/strip", "Room Temperature"),
    ("DICLO-50", "Voltaren 50mg", "Diclofenac", "Diclofenac Sodium 50mg",
     "50mg", "Tablet", "Novartis", 65.00, 0, 1, 0, "20 tablets/pack", "Room Temperature"),
    ("DICLO-GEL", "Voltaren Gel 1%", "Diclofenac", "Diclofenac Diethylamine 1.16%",
     "1%", "Cream", "Novartis", 320.00, 1, 0, 0, "50g tube", "Room Temperature"),
    ("CHLOR-4", "Piriton 4mg", "Chlorpheniramine", "Chlorpheniramine Maleate 4mg",
     "4mg", "Tablet", "GlaxoSmithKline", 35.00, 1, 0, 0, "30 tablets/pack", "Room Temperature"),
    ("CETIR-10", "Zyrtec 10mg", "Cetirizine", "Cetirizine HCl 10mg",
     "10mg", "Tablet", "UCB Pharma", 180.00, 1, 0, 0, "10 tablets/strip", "Room Temperature"),
    ("MONTEL-10", "Singulair 10mg", "Montelukast", "Montelukast Sodium 10mg",
     "10mg", "Tablet", "MSD", 850.00, 0, 1, 0, "14 tablets/pack", "Keep Away from Light"),
    ("SALBU-INH", "Ventolin Inhaler", "Salbutamol", "Salbutamol Sulfate 100mcg/dose",
     "100mcg", "Inhaler", "GlaxoSmithKline", 480.00, 0, 1, 0, "200 doses", "Room Temperature"),
    ("INSULIN-N", "Humulin N 100IU", "Insulin NPH", "Human Insulin (NPH) 100IU/ml",
     "100IU/ml", "Injection", "Eli Lilly", 1250.00, 0, 1, 0, "10ml vial", "Refrigerate (2-8°C)"),
    ("INSULIN-R", "Humulin R 100IU", "Insulin Regular", "Human Insulin (Regular) 100IU/ml",
     "100IU/ml", "Injection", "Eli Lilly", 1250.00, 0, 1, 0, "10ml vial", "Refrigerate (2-8°C)"),
    ("VITS-B-CO", "Becosules Capsules", "Vitamin B Complex", "B1+B2+B6+B12+Niacin+Folic Acid",
     "Standard", "Capsule", "Pfizer", 220.00, 1, 0, 0, "30 capsules/pack", "Room Temperature"),
    ("VITC-500", "Redoxon 500mg", "Vitamin C", "Ascorbic Acid 500mg",
     "500mg", "Tablet", "Bayer", 185.00, 1, 0, 0, "10 tablets/strip", "Room Temperature"),
    ("CALCI-D3", "Calvit-D3 Sachets", "Calcium+Vitamin D3", "Calcium Carbonate 1000mg + Vit D3 400IU",
     "1000mg+400IU", "Powder", "Searle", 650.00, 1, 0, 0, "30 sachets/pack", "Room Temperature"),
    ("ORS-21", "Pedialyte ORS", "Oral Rehydration Salts", "Sodium+Potassium+Glucose",
     "Standard WHO", "Powder", "Abbott", 45.00, 1, 0, 0, "1 sachet", "Room Temperature"),
    ("ZOLE-40", "Pantopan 40mg", "Pantoprazole", "Pantoprazole Sodium 40mg",
     "40mg", "Tablet", "Himont", 95.00, 0, 1, 0, "14 tablets/pack", "Room Temperature"),
    ("TRAM-50", "Tramal 50mg", "Tramadol", "Tramadol HCl 50mg",
     "50mg", "Capsule", "Grunenthal", 180.00, 0, 1, 1, "10 capsules/pack", "Room Temperature"),
    ("ALPR-0.5", "Xanax 0.5mg", "Alprazolam", "Alprazolam 0.5mg",
     "0.5mg", "Tablet", "Pfizer", 220.00, 0, 1, 1, "30 tablets/pack", "Room Temperature"),
]

SUPPLIERS = [
    ("Medico Pharma Distributors", "Pharmaceutical Distributors", "Pakistan"),
    ("National Pharma Wholesale", "Pharmaceutical Distributors", "Pakistan"),
    ("GlaxoSmithKline Pakistan Ltd", "Pharmaceutical Manufacturer", "Pakistan"),
    ("Pfizer Pakistan Ltd", "Pharmaceutical Manufacturer", "Pakistan"),
    ("Abbott Laboratories Pakistan", "Pharmaceutical Manufacturer", "Pakistan"),
]

CUSTOMERS = [
    ("Ahmad Ali", "Individual", "0300-1234567"),
    ("Fatima Malik", "Individual", "0321-9876543"),
    ("Muhammad Hassan", "Individual", "0333-4567890"),
    ("Sara Khan", "Individual", "0345-1122334"),
    ("Zulfiqar Ahmed", "Individual", "0311-5566778"),
    ("City Clinic", "Company", "051-2345678"),
    ("Al-Shifa Hospital", "Company", "042-3456789"),
    ("Walk-in Customer", "Individual", ""),
]


def seed_all(
    item_groups=True,
    suppliers=True,
    customers=True,
    medicines=True,
    stock=True,
    batches=True,
    orders=True,
    pos_profile=True,
    pos_opening=True,
    pos_closing=True,
):
    """Seed sample data. Pass False for any section you want to skip.

    Examples (from bench console):
        seed_all()                                                        # seed everything
        seed_all(orders=False)                                            # skip orders
        seed_all(pos_profile=True, pos_opening=True, pos_closing=True)   # only POS entries
    """
    print("\n=== Pharmacy POS Sample Data Seeder ===\n")
    if item_groups:  _seed_item_groups()
    if suppliers:    _seed_suppliers()
    if customers:    _seed_customers()
    if medicines:    _seed_medicines()
    if stock:        _seed_stock()
    if batches:      _seed_batches()
    if orders:       _seed_orders()
    if pos_profile:  _seed_pos_profile()
    if pos_opening:  _seed_pos_opening_entries()
    if pos_closing:  _seed_pos_closing_entries()
    frappe.db.commit()
    print("\n✓ Done!")


def _seed_item_groups():
    print("Creating item groups...")
    groups = ["Antibiotics", "Analgesics", "Antidiabetics", "Cardiovascular",
              "Vitamins & Supplements", "Respiratory", "Gastrointestinal", "Controlled Substances"]
    for g in groups:
        if not frappe.db.exists("Item Group", g):
            doc = frappe.new_doc("Item Group")
            doc.item_group_name = g
            doc.parent_item_group = "Products"
            doc.flags.ignore_permissions = True
            doc.insert()
    print(f"  → {len(groups)} item groups ready")


def _seed_suppliers():
    print("Creating suppliers...")
    count = 0
    for name, group, country in SUPPLIERS:
        if not frappe.db.exists("Supplier", name):
            doc = frappe.new_doc("Supplier")
            doc.supplier_name = name
            doc.supplier_group = "All Supplier Groups"
            doc.country = country
            doc.flags.ignore_permissions = True
            doc.insert()
            count += 1
    print(f"  → {count} suppliers created")


def _seed_customers():
    print("Creating customers...")
    count = 0
    for cname, ctype, mobile in CUSTOMERS:
        if not frappe.db.exists("Customer", cname):
            doc = frappe.new_doc("Customer")
            doc.customer_name = cname
            doc.customer_type = ctype
            doc.customer_group = "All Customer Groups"
            doc.territory = "All Territories"
            if mobile:
                doc.mobile_no = mobile
            doc.flags.ignore_permissions = True
            doc.insert()
            count += 1
    print(f"  → {count} customers created")


def _seed_medicines():
    print("Creating medicines...")
    count = 0
    for row in MEDICINES:
        (code, name, generic, salt, strength, dosage_form,
         mfr, rate, is_otc, requires_rx, controlled, pack_size, storage) = row

        if frappe.db.exists("Item", code):
            continue

        doc = frappe.new_doc("Item")
        doc.item_code = code
        doc.item_name = name
        doc.item_group = "Products"
        doc.stock_uom = "Nos"
        doc.is_stock_item = 1
        doc.standard_rate = rate

        # Custom pharmacy fields
        doc.is_medicine = 1
        doc.generic_name = generic
        doc.salt_composition = salt
        doc.strength = strength
        doc.dosage_form = dosage_form
        doc.manufacturer = mfr
        doc.pack_size = pack_size
        doc.storage_condition = storage
        doc.is_otc = is_otc
        doc.requires_prescription = requires_rx
        doc.controlled_substance = controlled

        # drug registration
        doc.drug_registration_no = f"DRAP-{code}-2024"

        # ATC codes for common drugs
        atc_map = {
            "Tablet": "N02", "Capsule": "J01", "Syrup": "N02BE",
            "Injection": "A10", "Inhaler": "R03", "Cream": "M02",
            "Powder": "A07",
        }
        doc.atc_code = atc_map.get(dosage_form, "V03")

        doc.flags.ignore_permissions = True
        doc.flags.ignore_mandatory = True
        doc.insert()

        # Add item price
        try:
            if not frappe.db.exists("Item Price", {"item_code": code, "price_list": PRICE_LIST}):
                ip = frappe.new_doc("Item Price")
                ip.item_code = code
                ip.price_list = PRICE_LIST
                ip.selling = 1
                ip.price_list_rate = rate
                ip.flags.ignore_permissions = True
                ip.insert()
        except Exception:
            pass

        count += 1

    print(f"  → {count} medicines created")


def _seed_stock():
    """Create opening stock entries for medicines."""
    print("Creating stock levels...")

    stock_data = [
        ("PARA-500",   200), ("PARA-250S",   50), ("AMOX-500",  120),
        ("AMOX-250S",   40), ("AUGM-625",     80), ("AZITH-500",  60),
        ("CIPRO-500",  100), ("METRO-400",    90), ("OMEP-20",   150),
        ("OMEP-40",    100), ("ESOM-40",       60), ("METF-500",  180),
        ("METF-1000",  120), ("GLIM-2",        70), ("ATENV-50",  110),
        ("AMLO-5",      90), ("AMLO-10",       60), ("LOSA-50",    80),
        ("ATOR-20",     95), ("IBUPR-400",    200), ("DICLO-50",   75),
        ("DICLO-GEL",   45), ("CHLOR-4",      130), ("CETIR-10",  100),
        ("MONTEL-10",   50), ("SALBU-INH",     35), ("INSULIN-N",  20),
        ("INSULIN-R",   18), ("VITS-B-CO",    160), ("VITC-500",  200),
        ("CALCI-D3",    80), ("ORS-21",       300), ("ZOLE-40",   120),
        ("TRAM-50",     30), ("ALPR-0.5",      25),
    ]

    count = 0
    for item_code, qty in stock_data:
        if not frappe.db.exists("Item", item_code):
            continue
        # Check if stock already exists
        existing = frappe.db.sql(
            "SELECT actual_qty FROM `tabBin` WHERE item_code=%s AND warehouse=%s",
            (item_code, WAREHOUSE)
        )
        if existing and flt(existing[0][0]) > 0:
            continue

        try:
            se = frappe.new_doc("Stock Entry")
            se.stock_entry_type = "Material Receipt"
            se.company = COMPANY
            se.posting_date = add_days(today(), -30)
            se.append("items", {
                "item_code": item_code,
                "qty": qty,
                "uom": "Nos",
                "stock_uom": "Nos",
                "t_warehouse": WAREHOUSE,
                "basic_rate": frappe.db.get_value("Item", item_code, "standard_rate") or 10,
            })
            se.flags.ignore_permissions = True
            se.flags.ignore_mandatory = True
            se.insert()
            se.submit()
            count += 1
        except Exception as e:
            frappe.log_error(f"Stock seeding error for {item_code}: {e}", "Seed Data")

    print(f"  → {count} stock entries created")


def _seed_batches():
    """Create batches with varying expiry dates for testing."""
    print("Creating batches (including near-expiry)...")

    batch_items = [
        # (item_code, batch_id, mfg_date, expiry_date)  — some near expiry, some expired
        ("AMOX-500",  "AMOX-B001", add_days(today(), -300), add_days(today(),  20)),   # near expiry
        ("AMOX-500",  "AMOX-B002", add_days(today(), -100), add_days(today(), 180)),   # ok
        ("INSULIN-N", "INS-N001",  add_days(today(),  -60), add_days(today(),  10)),   # near expiry
        ("INSULIN-R", "INS-R001",  add_days(today(),  -60), add_days(today(),  -5)),   # EXPIRED
        ("METF-500",  "MET-B001",  add_days(today(), -200), add_days(today(), 150)),   # ok
        ("ESOM-40",   "ESO-B001",  add_days(today(), -180), add_days(today(),  45)),   # near expiry
        ("MONTEL-10", "MON-B001",  add_days(today(), -120), add_days(today(), 240)),   # ok
        ("ATOR-20",   "ATV-B001",  add_days(today(), -365), add_days(today(),  -30)),  # EXPIRED
        ("SALBU-INH", "SAL-B001",  add_days(today(),  -90), add_days(today(),  60)),   # near expiry
        ("TRAM-50",   "TRM-B001",  add_days(today(), -100), add_days(today(), 200)),   # ok
        ("ALPR-0.5",  "ALP-B001",  add_days(today(), -100), add_days(today(), 365)),   # ok
        ("VITS-B-CO", "VIT-B001",  add_days(today(), -200), add_days(today(), 100)),   # ok
    ]

    count = 0
    for item_code, batch_id, mfg_date, expiry_date in batch_items:
        if not frappe.db.exists("Item", item_code):
            continue
        if frappe.db.exists("Batch", batch_id):
            continue
        try:
            b = frappe.new_doc("Batch")
            b.batch_id = batch_id
            b.item = item_code
            b.manufacturing_date = mfg_date
            b.expiry_date = expiry_date
            b.flags.ignore_permissions = True
            b.insert()
            count += 1
        except Exception as e:
            frappe.log_error(f"Batch error {batch_id}: {e}", "Seed Data")

    print(f"  → {count} batches created")


def _seed_orders():
    """Create completed Pharmacy Orders to populate reports and history."""
    print("Creating sample pharmacy orders...")

    customers = ["Ahmad Ali", "Fatima Malik", "Muhammad Hassan",
                 "Sara Khan", "Walk-in Customer", "City Clinic"]

    order_templates = [
        # (customer, payment_method, days_ago, items)
        ("Ahmad Ali",       "Cash",      1,  [("PARA-500", 2, 25.00), ("IBUPR-400", 1, 55.00)]),
        ("Fatima Malik",    "JazzCash",  1,  [("AMOX-500", 1, 120.00), ("OMEP-20", 1, 180.00)]),
        ("Muhammad Hassan", "Cash",      2,  [("METF-500", 2, 65.00), ("ATENV-50", 1, 85.00), ("ATOR-20", 1, 480.00)]),
        ("Sara Khan",       "Card",      2,  [("CETIR-10", 2, 180.00), ("VITC-500", 1, 185.00)]),
        ("Walk-in Customer","Cash",      3,  [("PARA-500", 3, 25.00), ("ORS-21", 5, 45.00)]),
        ("Ahmad Ali",       "Easypaisa", 3,  [("AUGM-625", 1, 320.00), ("ZOLE-40", 1, 95.00)]),
        ("City Clinic",     "Credit",    4,  [("AMOX-500", 10, 120.00), ("AMOX-250S", 5, 165.00), ("AZITH-500", 3, 280.00)]),
        ("Fatima Malik",    "Cash",      5,  [("INSULIN-N", 1, 1250.00), ("METF-1000", 2, 120.00)]),
        ("Muhammad Hassan", "JazzCash",  5,  [("AMLO-5", 1, 350.00), ("LOSA-50", 1, 420.00)]),
        ("Walk-in Customer","Cash",      6,  [("CHLOR-4", 2, 35.00), ("PARA-250S", 1, 85.00)]),
        ("Sara Khan",       "Raast",     7,  [("MONTEL-10", 1, 850.00), ("SALBU-INH", 1, 480.00)]),
        ("Ahmad Ali",       "Cash",      8,  [("VITS-B-CO", 2, 220.00), ("CALCI-D3", 1, 650.00), ("VITC-500", 2, 185.00)]),
        ("City Clinic",     "Card",      10, [("CIPRO-500", 20, 95.00), ("METRO-400", 10, 55.00)]),
        ("Walk-in Customer","Cash",      12, [("DICLO-GEL", 1, 320.00), ("IBUPR-400", 2, 55.00)]),
        ("Muhammad Hassan", "Cash",      15, [("GLIM-2", 1, 310.00), ("METF-500", 3, 65.00), ("OMEP-40", 1, 280.00)]),
        ("Fatima Malik",    "JazzCash",  18, [("ESOM-40", 2, 420.00), ("ZOLE-40", 2, 95.00)]),
        ("Ahmad Ali",       "Cash",      20, [("PARA-500", 5, 25.00), ("VITC-500", 3, 185.00)]),
        ("Sara Khan",       "Card",      22, [("AMLO-10", 1, 580.00), ("ATOR-20", 1, 480.00), ("LOSA-50", 1, 420.00)]),
        ("Walk-in Customer","Cash",      25, [("ORS-21", 10, 45.00), ("PARA-500", 4, 25.00)]),
        ("City Clinic",     "Credit",    28, [("AUGM-625", 5, 320.00), ("AZITH-500", 5, 280.00), ("CIPRO-500", 5, 95.00)]),
    ]

    count = 0
    for customer, payment_method, days_ago, items in order_templates:
        try:
            order = frappe.new_doc("Pharmacy Order")
            order.customer_name = customer
            order.posting_date = add_days(today(), -days_ago)
            order.posting_time = f"{random.randint(8,19):02d}:{random.randint(0,59):02d}:00"
            order.payment_method = payment_method
            order.workflow_state = "Complete"
            order.cashier = "Administrator"
            order.is_return = 0

            net = 0
            for item_code, qty, rate in items:
                if not frappe.db.exists("Item", item_code):
                    continue
                item_doc = frappe.get_doc("Item", item_code)
                amount = qty * rate
                net += amount
                order.append("order_items", {
                    "item_code": item_code,
                    "item_name": item_doc.item_name,
                    "generic_name": getattr(item_doc, "generic_name", "") or "",
                    "dosage_form": getattr(item_doc, "dosage_form", "") or "",
                    "qty": qty,
                    "uom": "Nos",
                    "rate": rate,
                    "amount": amount,
                    "warehouse": WAREHOUSE,
                    "requires_prescription": getattr(item_doc, "requires_prescription", 0),
                })

            order.net_total = net
            order.grand_total = net
            order.amount_paid = net
            order.change_amount = 0

            order.flags.ignore_permissions = True
            order.flags.ignore_mandatory = True
            order.insert()
            count += 1
        except Exception as e:
            frappe.log_error(f"Order seeding error: {e}", "Seed Data")

    print(f"  → {count} pharmacy orders created")


# ── POS Profile / Opening / Closing ──────────────────────────────────────────

POS_PROFILE_NAME = "Pharmacy Counter"

PAYMENT_METHODS = ["Cash", "JazzCash", "Easypaisa", "Raast", "Card", "Credit Card"]


def _ensure_mop_accounts():
    """Make sure every payment method has a default account for the company."""
    fallback = frappe.db.get_value(
        "Account",
        {"account_type": "Cash", "company": COMPANY, "is_group": 0},
        "name",
    )
    if not fallback:
        return
    for mop_name in PAYMENT_METHODS:
        if not frappe.db.exists("Mode of Payment", mop_name):
            mop = frappe.new_doc("Mode of Payment")
            mop.mode_of_payment = mop_name
            mop.type = "Cash" if mop_name == "Cash" else "General"
            mop.flags.ignore_permissions = True
            mop.insert()
        existing = frappe.db.get_value(
            "Mode of Payment Account",
            {"parent": mop_name, "company": COMPANY},
            "name",
        )
        if not existing:
            mop_doc = frappe.get_doc("Mode of Payment", mop_name)
            mop_doc.append("accounts", {"company": COMPANY, "default_account": fallback})
            mop_doc.flags.ignore_permissions = True
            mop_doc.save()


def _seed_pos_profile():
    print("Creating POS Profile...")
    if frappe.db.exists("POS Profile", POS_PROFILE_NAME):
        print(f"  → POS Profile '{POS_PROFILE_NAME}' already exists")
        return

    _ensure_mop_accounts()

    cash_acc = frappe.db.get_value(
        "Account", {"account_type": "Cash", "company": COMPANY, "is_group": 0}, "name"
    )

    p = frappe.new_doc("POS Profile")
    p.name = POS_PROFILE_NAME
    p.company = COMPANY
    p.warehouse = WAREHOUSE
    p.currency = frappe.db.get_value("Company", COMPANY, "default_currency") or "PKR"
    p.selling_price_list = PRICE_LIST
    p.write_off_account = frappe.db.get_value(
        "Account", {"account_name": ["like", "%Write%"], "company": COMPANY}, "name"
    ) or ""
    p.write_off_cost_center = frappe.db.get_value(
        "Cost Center", {"company": COMPANY, "is_group": 0}, "name"
    ) or ""
    p.write_off_limit = 5.0
    p.validate_stock_on_save = 1
    p.hide_unavailable_items = 0

    for mop_name in PAYMENT_METHODS:
        acc = frappe.db.get_value(
            "Mode of Payment Account",
            {"parent": mop_name, "company": COMPANY},
            "default_account",
        ) or cash_acc
        p.append("payments", {
            "mode_of_payment": mop_name,
            "account": acc,
            "default": 1 if mop_name == "Cash" else 0,
        })

    p.flags.ignore_permissions = True
    p.flags.ignore_mandatory = True
    p.insert()
    print(f"  → POS Profile '{POS_PROFILE_NAME}' created")


def _make_opening_entry(date, cash, status="Open"):
    oe = frappe.new_doc("POS Opening Entry")
    oe.pos_profile = POS_PROFILE_NAME
    oe.company = COMPANY
    oe.user = "Administrator"
    oe.posting_date = date
    oe.period_start_date = f"{date} 09:00:00"
    oe.status = status
    for mop_name in PAYMENT_METHODS:
        oe.append("balance_details", {
            "mode_of_payment": mop_name,
            "opening_amount": cash if mop_name == "Cash" else 0,
        })
    oe.flags.ignore_permissions = True
    oe.flags.ignore_mandatory = True
    oe.insert()
    return oe.name


def _seed_pos_opening_entries():
    print("Creating POS Opening Entries...")
    if not frappe.db.exists("POS Profile", POS_PROFILE_NAME):
        print("  → Skipped: POS Profile not found")
        return

    count = 0
    sessions = [(5, 10000), (4, 8000), (3, 12000), (2, 9000), (1, 11000)]
    for days_ago, cash in sessions:
        date = add_days(today(), -days_ago)
        if frappe.db.get_value("POS Opening Entry", {"pos_profile": POS_PROFILE_NAME, "posting_date": date}, "name"):
            continue
        # Create as Open; _seed_pos_closing_entries will mark them Closed after linking
        _make_opening_entry(date, cash, status="Open")
        count += 1

    # Today's open session
    if not frappe.db.get_value("POS Opening Entry", {"pos_profile": POS_PROFILE_NAME, "posting_date": today(), "status": "Open"}, "name"):
        _make_opening_entry(today(), 10000, status="Open")
        count += 1

    print(f"  → {count} POS Opening Entries created")


def _seed_pos_closing_entries():
    print("Creating POS Closing Entries...")
    if not frappe.db.exists("POS Profile", POS_PROFILE_NAME):
        print("  → Skipped: POS Profile not found")
        return

    # Only close historical sessions (not today's open one)
    historical_openings = frappe.db.get_all(
        "POS Opening Entry",
        filters={"pos_profile": POS_PROFILE_NAME, "posting_date": ["<", today()]},
        fields=["name", "posting_date", "period_start_date"],
        order_by="posting_date asc",
    )

    count = 0
    daily_takings = [
        (8500, 4200), (7200, 3800), (11000, 5500), (9300, 4100), (10200, 6000),
    ]

    for i, opening in enumerate(historical_openings):
        if frappe.db.get_value("POS Closing Entry", {"pos_opening_entry": opening.name}, "name"):
            continue

        takings = daily_takings[i % len(daily_takings)]
        end_date = opening.posting_date
        end_dt = f"{end_date} 21:00:00"

        ce = frappe.new_doc("POS Closing Entry")
        ce.pos_opening_entry = opening.name
        ce.pos_profile = POS_PROFILE_NAME
        ce.company = COMPANY
        ce.user = "Administrator"
        ce.posting_date = end_date
        ce.posting_time = "21:00:00"
        ce.period_start_date = opening.period_start_date
        ce.period_end_date = end_dt
        ce.status = "Submitted"

        for mop_name in PAYMENT_METHODS:
            if mop_name == "Cash":
                opening_amt = 10000
                expected = opening_amt + takings[0]
                closing = expected - random.randint(0, 200)
            else:
                expected = takings[1] // (len(PAYMENT_METHODS) - 1)
                closing = expected
                opening_amt = 0
            ce.append("payment_reconciliation", {
                "mode_of_payment": mop_name,
                "opening_amount": opening_amt,
                "expected_amount": expected,
                "closing_amount": closing,
                "difference": closing - expected,
            })

        ce.grand_total = takings[0] + takings[1]
        ce.net_total = ce.grand_total
        ce.flags.ignore_permissions = True
        ce.flags.ignore_mandatory = True
        ce.insert()

        # Mark the opening entry as Closed now that the closing entry exists
        frappe.db.set_value("POS Opening Entry", opening.name, "status", "Closed")
        count += 1

    print(f"  → {count} POS Closing Entries created")
