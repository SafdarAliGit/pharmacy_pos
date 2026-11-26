app_name = "pharmacy_pos"
app_title = "Pharmacy POS"
app_publisher = "Safdar Ali"
app_description = "Enterprise Pharmacy POS & Management Platform"
app_email = "safdar211@gmail.com"
app_license = "mit"

# Launch from ERPNext apps screen
add_to_apps_screen = [
	{
		"name": "pharmacy_pos",
		"logo": "/assets/pharmacy_pos/images/logo.svg",
		"title": "Pharmacy POS",
		"route": "/pharmacy",
		"has_permission": "pharmacy_pos.api.portal.has_app_permission",
	}
]

# SPA routing — all /pharmacy/* sub-paths load the portal shell
website_route_rules = [
	{"from_route": "/pharmacy/<path:path>", "to_route": "pharmacy"},
]

# Redirect pharmacy roles straight to the portal after login
role_home_page = {
	"Pharmacy Owner": "/pharmacy",
	"Pharmacy Manager": "/pharmacy",
	"Store Manager": "/pharmacy",
	"Pharmacist": "/pharmacy",
	"Cashier": "/pharmacy",
	"Picker": "/pharmacy",
	"Reviewer": "/pharmacy",
	"Handover Employee": "/pharmacy",
	"Purchase Manager": "/pharmacy",
	"Inventory Manager": "/pharmacy",
	"Accountant": "/pharmacy",
	"Auditor": "/pharmacy",
}

# Fixtures managed by this app
fixtures = [
	{
		"dt": "Role",
		"filters": [
			[
				"role_name",
				"in",
				[
					"Pharmacy Owner",
					"Pharmacy Manager",
					"Store Manager",
					"Pharmacist",
					"Cashier",
					"Picker",
					"Reviewer",
					"Handover Employee",
					"Purchase Manager",
					"Inventory Manager",
					"Auditor",
				],
			]
		],
	},
	{
		"dt": "Custom Field",
		"filters": [["name", "in", [
			"Item-ph_pharmacy_section",
			"Item-is_medicine",
			"Item-ph_col_break_pharma_1",
			"Item-is_otc",
			"Item-requires_prescription",
			"Item-controlled_substance",
			"Item-ph_generic_section",
			"Item-generic_name",
			"Item-salt_composition",
			"Item-ph_col_break_pharma_2",
			"Item-strength",
			"Item-dosage_form",
			"Item-ph_mfg_section",
			"Item-manufacturer",
			"Item-drug_registration_no",
			"Item-ph_col_break_pharma_3",
			"Item-atc_code",
			"Item-storage_condition",
			"Item-pack_size",
			"Item-ph_reorder_level",
			"Customer-ph_credit_limit",
			"Supplier-ocr_column_overrides",
		]]],
	},
	{
		"dt": "Mode of Payment",
		"filters": [["mode_of_payment", "in", [
			"Cash", "JazzCash", "Easypaisa", "Raast", "Card", "Credit",
		]]],
	},
]

# Post-install / post-migrate setup
after_install = "pharmacy_pos.setup.after_install"
after_migrate = "pharmacy_pos.setup.after_migrate"

# Keep the OCR mapping panel's field list in sync with schema edits. When a
# user customises Purchase Invoice/Receipt/Order Item (e.g., adds a field via
# Customize Form, or saves a Custom Field / Property Setter), invalidate the
# cache so the next panel open picks up the new field without a bench restart.
doc_events = {
	"Custom Field":    {"on_update": "pharmacy_pos.pharmacy_pos.api.ocr_purchase.on_schema_change",
	                    "on_trash":  "pharmacy_pos.pharmacy_pos.api.ocr_purchase.on_schema_change"},
	"Property Setter": {"on_update": "pharmacy_pos.pharmacy_pos.api.ocr_purchase.on_schema_change",
	                    "on_trash":  "pharmacy_pos.pharmacy_pos.api.ocr_purchase.on_schema_change"},
	"DocField":        {"on_update": "pharmacy_pos.pharmacy_pos.api.ocr_purchase.on_schema_change"},
}
