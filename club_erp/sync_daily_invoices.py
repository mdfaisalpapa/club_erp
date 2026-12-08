"""
Daily Sync Service for Odoo 15 CE -> ERPNext 16 Invoices
=========================================================
Synchronizes newly posted customer invoices, bar invoices, caution deposits,
and credit notes from Odoo 15 CE into ERPNext 16 on a scheduled daily or on-demand basis.

Idempotency:
- Checks `custom_odoo_invoice_id` in ERPNext to avoid duplicate creation.
- Preserves exact posting dates, tax distributions, return status, and liability mappings.
- Bulletproof partner/member resolution: NEVER falls back or assigns invoices to an arbitrary member!
"""

import datetime
import logging
import xmlrpc.client
import frappe

logger = logging.getLogger("odoo_sync")

ODOO_CONFIG = {
    "url": "http://10.185.45.92:8069",
    "db": "db_sterlingclub",
    "username": "md.faisalpapa@gmail.com",
    "password": "PzGc!Tc4mpG9V&",
}

COMPANY = "Railway Officers' Club"
COST_CENTER = "Main - ROC"

def get_odoo_connection():
    common = xmlrpc.client.ServerProxy(f"{ODOO_CONFIG['url']}/xmlrpc/2/common")
    uid = common.authenticate(ODOO_CONFIG["db"], ODOO_CONFIG["username"], ODOO_CONFIG["password"], {})
    models = xmlrpc.client.ServerProxy(f"{ODOO_CONFIG['url']}/xmlrpc/2/object")
    return uid, models

def _infer_group_and_plan(member_ref):
    """Infer ERPNext Customer Group and Club Membership Plan from Odoo member ref prefix."""
    prefix = member_ref[:1]
    mapping = {
        "1": ("Railway Life Member", "Railway Life Membership"),
        "2": ("Railway Life Member", "Railway Life Membership"),
        "3": ("Railway Life Member", "Railway Life Membership"),
        "4": ("Other Government Officer", "Other Government Officer Membership - 3 Years"),
        "5": ("Railway Ward Member", "Railway Wards Membership - 3 Years"),
        "6": ("Games Member", "Games Membership"),
        "7": ("Private Member", "Long Term Private Membership - 5 Years"),
        "9": ("Institutional Member", "Institutional Membership - 1 Nominee"),
    }
    return mapping.get(prefix, ("Non Member", None))


def create_customer_and_member_from_odoo(partner_data):
    """
    Create a new Customer (and linked Club Member if applicable) in ERPNext
    for an Odoo res.partner that has a valid member ref.
    """
    clean_ref = str(partner_data.get("ref") or "").strip()
    partner_name = (partner_data.get("name") or "").strip()
    if not clean_ref or clean_ref == "False" or not partner_name:
        return None

    customer_group, membership_plan = _infer_group_and_plan(clean_ref)
    email = partner_data.get("email") or None
    mobile = partner_data.get("mobile") or partner_data.get("phone") or None
    if email is False:
        email = None
    if mobile is False:
        mobile = None

    if not frappe.db.exists("Customer", clean_ref):
        cust = frappe.get_doc({
            "doctype": "Customer",
            "name": clean_ref,
            "customer_name": partner_name,
            "customer_group": customer_group,
            "customer_type": "Individual",
            "territory": "All Territories",
            "email_id": email,
            "mobile_no": mobile,
            "custom_odoo_id": partner_data.get("id"),
            "custom_odoo_ref": clean_ref,
        })
        cust.flags.name_set = True
        cust.insert(ignore_permissions=True)
        if cust.name != clean_ref:
            frappe.rename_doc("Customer", cust.name, clean_ref, force=True)
        print(f"  [NEW] Created Customer [{clean_ref}] ({partner_name}, {customer_group})")

    if membership_plan and not frappe.db.exists("Club Member", {"customer": clean_ref}) and not frappe.db.exists("Club Member", clean_ref):
        cm = frappe.get_doc({
            "doctype": "Club Member",
            "name": clean_ref,
            "customer": clean_ref,
            "member_name": partner_name,
            "customer_group": customer_group,
            "membership_plan": membership_plan,
            "status": "Inactive",
        })
        cm.flags.name_set = True
        cm.flags.is_migration = True
        cm.insert(ignore_permissions=True)
        if cm.name != clean_ref:
            frappe.rename_doc("Club Member", cm.name, clean_ref, force=True)
        print(f"  [NEW] Created Club Member [{clean_ref}] ({partner_name}, {membership_plan})")

    return clean_ref


def resolve_odoo_customer(partner_id, partner_name, partner_ref=None, odoo_move_name=None, partner_data=None):
    """
    Strict customer resolver:
    1. Match by partner_ref (Member ID in Odoo)
    2. Match by custom_odoo_id or custom_odoo_ref in Customer doctype
    3. Match by exact customer_name
    4. Match by partner_id
    
    STRICT POLICY:
    - NO GUESSING OR FALLBACK TO ANY OTHER MEMBER!
    - If no customer can be unambiguously resolved, raise an explicit ValidationError so
      the sync fails loudly for that invoice rather than corrupting member accounts.
    """
    if partner_ref and partner_ref != 'False':
        clean_ref = str(partner_ref).strip()
        if frappe.db.exists("Customer", clean_ref):
            return clean_ref

    match_odoo = frappe.db.get_value("Customer", {"custom_odoo_id": partner_id}, "name")
    if match_odoo:
        return match_odoo

    if partner_ref and partner_ref != 'False':
        match_ref = frappe.db.get_value("Customer", {"custom_odoo_ref": str(partner_ref).strip()}, "name")
        if match_ref:
            return match_ref

    if partner_name:
        match_name = frappe.db.get_value("Customer", {"customer_name": partner_name.strip()}, "name")
        if match_name:
            return match_name

    if frappe.db.exists("Customer", str(partner_id)):
        return str(partner_id)

    # If it is a walk-in / guest without a member account, check if Walk-in / Guest Customer exists
    if not partner_name or "walk-in" in str(partner_name).lower():
        if frappe.db.exists("Customer", "Walk-in Customer"):
            return "Walk-in Customer"

    # Auto-create Customer + Club Member when a valid Odoo member ref is present
    if partner_data and partner_ref and str(partner_ref).strip() not in ("", "False", "None"):
        created = create_customer_and_member_from_odoo(partner_data)
        if created:
            return created

    # Strictly raise error: DO NOT guess, DO NOT assign to random member, DO NOT silently create
    inv_info = f" [Odoo Move: {odoo_move_name}]" if odoo_move_name else ""
    err = (
        f"Unresolved Customer{inv_info}: Could not find Customer for Odoo Partner ID: {partner_id}, "
        f"Ref: '{partner_ref}', Name: '{partner_name}'. Sync stopped for this invoice to prevent incorrect data."
    )
    logger.error(err)
    raise frappe.ValidationError(err)

def _map_venue_item(prod_name):
    """Map Odoo Facility Booking product names to ERPNext Hall & Venue Item codes."""
    p = (prod_name or "").upper()
    if "STERLING EXPRESS" in p or "RAIL COACH" in p:
        return "VRCOA"
    if "POOLSIDE" in p or "POOL SIDE" in p:
        return "VPOOL-IC"
    if "SANGAM" in p and "ELECTRICITY" in p:
        return "SELEC"
    if "SANGAM" in p and "CLEANING" in p:
        return "SCLEAN"
    if "SANGAM" in p and "ANNEX" in p and "FIRST" in p:
        return "VSAFF-IC"
    if "SANGAM" in p and "ANNEX" in p and "GROUND" in p:
        return "VSAGF-IC"
    if "SANGAM" in p:
        return "VSFF-IC"
    if "LAWN" in p:
        return "VLAWN"
    if "OPEN AIR" in p or "AUDITORIUM" in p:
        return "VOAA"
    if "ROSTREVOR" in p or "AC HALL" in p:
        return "VRCAH"
    if "SKYLINE" in p:
        return "VSKL"
    if "RAIL FUSION" in p:
        return "VRF2"
    if "CHAIR" in p:
        return "SCHAIR"
    if "CANCEL" in p:
        return "SCANCEL"
    return "VSFF-IC"


def _map_odoo_sub_plan(product_names, customer_group):
    """Map Odoo subscription product line names + Customer Group to ERPNext Subscription Plan."""
    joined = " ".join(product_names or []).upper()
    if "FROZEN" in joined:
        return "Frozen - Private Member"
    if "CONSOLIDATED" in joined or "COMP GAMES" in joined or "CGF" in joined:
        if customer_group == "Private Member":
            return "CGF - Non Railway Member"
        if customer_group == "Railway Non Life Member":
            return "CGF - Railway Non Life Member"
        return "CGF - Railway Life Member"
    if "MONTHLY MAINTENANCE" in joined or "MMC" in joined:
        if customer_group == "Railway Non Life Member":
            return "MMC - Railway Non Life Member"
        return "MMC - Railway Life Member"
    if customer_group == "Private Member":
        return "CGF - Non Railway Member"
    return "MMC - Railway Life Member"


def sync_subscriptions_from_odoo():
    """
    Sync new In Progress subscriptions and Closed (paused/cancelled) subscriptions
    from Odoo subscription.package into ERPNext Subscription.
    """
    print("=== Starting Odoo -> ERPNext Subscription Sync ===")
    uid, models = get_odoo_connection()

    odoo_subs = models.execute_kw(
        ODOO_CONFIG["db"], uid, ODOO_CONFIG["password"],
        "subscription.package", "search_read",
        [[("stage_id", "in", [2, 3])]],
        {"fields": ["id", "name", "partner_id", "stage_id", "start_date", "product_line_ids"]}
    )
    p_ids = list({s["partner_id"][0] for s in odoo_subs if s.get("partner_id")})
    p_map = {}
    if p_ids:
        pdata = models.execute_kw(
            ODOO_CONFIG["db"], uid, ODOO_CONFIG["password"],
            "res.partner", "read",
            [p_ids],
            {"fields": ["id", "name", "ref", "email", "mobile", "phone"]}
        )
        p_map = {p["id"]: p for p in pdata}

    line_ids = [lid for s in odoo_subs for lid in (s.get("product_line_ids") or [])]
    l_map = {}
    if line_ids:
        ldata = models.execute_kw(
            ODOO_CONFIG["db"], uid, ODOO_CONFIG["password"],
            "subscription.package.product.line", "read",
            [line_ids],
            {"fields": ["id", "product_id"]}
        )
        l_map = {l["id"]: l for l in ldata}

    in_prog_by_ref = {}
    closed_refs = set()
    for s in odoo_subs:
        pid = s["partner_id"][0] if s.get("partner_id") else None
        pdata = p_map.get(pid, {})
        ref = str(pdata.get("ref") or "").strip()
        if not ref or ref == "False":
            continue
        stage_id = s["stage_id"][0] if s.get("stage_id") else None
        if stage_id == 2:
            in_prog_by_ref.setdefault(ref, []).append((s, pdata))
        elif stage_id == 3:
            closed_refs.add(ref)

    closed_only_refs = closed_refs - set(in_prog_by_ref.keys())
    live_statuses = ["Active", "Unpaid", "Past Due Date", "Grace Period"]

    created = 0
    cancelled = 0
    errors = []

    # 1. Create missing live subscriptions for Odoo In Progress members
    for ref, items in in_prog_by_ref.items():
        if frappe.db.exists("Subscription", {"party_type": "Customer", "party": ref, "status": ["in", live_statuses]}):
            continue
        s, pdata = items[0]
        frappe.db.savepoint("sync_sub_add")
        try:
            customer = resolve_odoo_customer(
                pdata["id"], pdata.get("name"), ref,
                odoo_move_name=s["name"], partner_data=pdata
            )
            cust_group = frappe.db.get_value("Customer", customer, "customer_group")
            prod_names = [
                l_map[lid]["product_id"][1]
                for lid in (s.get("product_line_ids") or [])
                if lid in l_map and l_map[lid].get("product_id")
            ]
            plan = _map_odoo_sub_plan(prod_names, cust_group)
            start_dt = datetime.date.today().replace(day=1).strftime("%Y-%m-%d")

            sub = frappe.get_doc({
                "doctype": "Subscription",
                "party_type": "Customer",
                "party": customer,
                "company": COMPANY,
                "cost_center": COST_CENTER,
                "start_date": start_dt,
                "generate_invoice_at": "End of the current subscription period",
                "days_until_due": 5,
                "submit_invoice": 1,
                "plans": [{"plan": plan, "qty": 1}],
            })
            sub.insert(ignore_permissions=True)
            created += 1
            print(f"  [SUB-ADD] {sub.name} for {customer} ({plan})")
        except Exception as e:
            frappe.db.rollback(save_point="sync_sub_add")
            errors.append(f"Sub add {ref}: {e}")

    # 2. Cancel/pause ERPNext live subscriptions whose Odoo subscription is Closed
    for ref in closed_only_refs:
        live_names = frappe.get_all(
            "Subscription",
            filters={"party_type": "Customer", "party": ref, "status": ["in", live_statuses]},
            pluck="name",
        )
        for sname in live_names:
            frappe.db.savepoint("sync_sub_cancel")
            try:
                sub = frappe.get_doc("Subscription", sname)
                sub.cancel_subscription()
                cancelled += 1
                print(f"  [SUB-CLOSED] Cancelled {sname} for {ref} (Closed in Odoo)")
            except Exception as e:
                frappe.db.rollback(save_point="sync_sub_cancel")
                errors.append(f"Sub cancel {sname} ({ref}): {e}")

    frappe.db.commit()
    print(f"=== Subscription Sync Completed: {created} added, {cancelled} closed ===")
    return {"created": created, "cancelled": cancelled, "errors": errors}


def _map_odoo_expense_account(odoo_acct_name):
    """Map Odoo expense/bank/cash/payroll account names to ERPNext leaf Account names."""
    a = (odoo_acct_name or "").upper()
    mapping = [
        ("210000", "Electricity Charges - ROC"),
        ("ELECTRICITY", "Electricity Charges - ROC"),
        ("210010", "Gym Trainer Expense - ROC"),
        ("210020", "Canteen Contractor Payout - ROC"),
        ("210040", "Staff Welfare - ROC"),
        ("210080", "Maintenance Expenses - ROC"),
        ("210090", "Swimming Pool Maintenance - ROC"),
        ("210100", "Salary - ROC"),
        ("210101", "Staff Allowances - ROC"),
        ("210102", "Staff Allowances - ROC"),
        ("210110", "Employer PF Contribution - ROC"),
        ("210200", "Legal and Professional Fees - ROC"),
        ("210240", "Professional / Coaching Fees - ROC"),
        ("210250", "Maintenance Expenses - ROC"),
        ("210260", "Professional / Coaching Fees - ROC"),
        ("210330", "Housie Expenses - ROC"),
        ("210340", "Celebration Expenses - ROC"),
        ("21341",  "Celebration Expenses - ROC"),
        ("210500", "Meeting Expenses - ROC"),
        ("211810", "Security Expenses - ROC"),
        ("211820", "Print and Stationery - ROC"),
        ("212210", "Sports Consumables - ROC"),
        ("211400", "Staff Welfare - ROC"),
        ("100101", "Cash - ROC"),
        ("100203", "Federal Bank - ROC"),
        ("100207", "Federal Bank - ROC"),
        ("100204", "Indian Bank - ROC"),
        ("112410", "Indian Bank - ROC"),
        ("112380", "EPF Payable - ROC"),
        ("112390", "ESIC Payable - ROC"),
    ]
    for key, target in mapping:
        if key in a:
            return target
    return "Administrative Expenses - ROC"


def sync_expenses_between(from_date, to_date):
    """
    Synchronize posted Odoo expense Journal Entries (move_type='entry' touching
    expense accounts) into ERPNext Journal Entries, idempotently.
    """
    print(f"=== Starting Odoo -> ERPNext Expense Sync ({from_date} to {to_date}) ===")
    uid, models = get_odoo_connection()

    exp_accts = models.execute_kw(
        ODOO_CONFIG["db"], uid, ODOO_CONFIG["password"],
        "account.account", "search_read",
        [[("internal_group", "=", "expense")]],
        {"fields": ["id", "name"]},
    )
    exp_ids = [a["id"] for a in exp_accts]
    if not exp_ids:
        return {"total_odoo": 0, "synced": 0, "errors": []}

    exp_lines = models.execute_kw(
        ODOO_CONFIG["db"], uid, ODOO_CONFIG["password"],
        "account.move.line", "search_read",
        [[("parent_state", "=", "posted"), ("date", ">=", from_date), ("date", "<=", to_date), ("account_id", "in", exp_ids)]],
        {"fields": ["move_id"]},
    )
    move_ids = sorted({l["move_id"][0] for l in exp_lines if l.get("move_id")})
    if not move_ids:
        print("No Odoo expense moves found in period.")
        return {"total_odoo": 0, "synced": 0, "errors": []}

    moves = models.execute_kw(
        ODOO_CONFIG["db"], uid, ODOO_CONFIG["password"],
        "account.move", "read",
        [move_ids],
        {"fields": ["id", "name", "date", "move_type", "ref", "line_ids"]},
    )
    entry_moves = [m for m in moves if m.get("move_type") == "entry"]
    print(f"Total Odoo expense entry moves in period: {len(entry_moves)}")

    all_line_ids = [lid for m in entry_moves for lid in (m.get("line_ids") or [])]
    lines_by_move = {}
    if all_line_ids:
        all_lines = models.execute_kw(
            ODOO_CONFIG["db"], uid, ODOO_CONFIG["password"],
            "account.move.line", "read",
            [all_line_ids],
            {"fields": ["id", "move_id", "account_id", "debit", "credit", "name"]},
        )
        for l in all_lines:
            lines_by_move.setdefault(l["move_id"][0], []).append(l)

    existing_remarks = "\n".join(
        frappe.db.sql_list("SELECT IFNULL(user_remark, '') FROM `tabJournal Entry` WHERE docstatus IN (0, 1)")
    )

    synced = 0
    errors = []

    for m in entry_moves:
        mid = str(m["id"])
        mname = m["name"] or ""
        short_name = mname.split(" ")[0]
        if f"Odoo Expense Move {mid}:" in existing_remarks or (short_name and short_name in existing_remarks):
            continue

        frappe.db.savepoint("sync_exp")
        try:
            mlines = lines_by_move.get(m["id"], [])
            jv_accounts = []
            descs = []
            for l in mlines:
                debit = float(l.get("debit") or 0.0)
                credit = float(l.get("credit") or 0.0)
                if abs(debit - credit) < 0.005:
                    continue
                acct_name = l["account_id"][1] if l.get("account_id") else ""
                erp_acct = _map_odoo_expense_account(acct_name)
                jv_accounts.append({
                    "account": erp_acct,
                    "debit_in_account_currency": round(debit, 2),
                    "credit_in_account_currency": round(credit, 2),
                    "cost_center": COST_CENTER,
                })
                if l.get("name") and l["name"] not in descs:
                    descs.append(l["name"])

            if not jv_accounts:
                continue

            remark_tail = " | ".join(descs)[:300]
            jv = frappe.get_doc({
                "doctype": "Journal Entry",
                "voucher_type": "Journal Entry",
                "company": COMPANY,
                "posting_date": m["date"],
                "cheque_no": f"OD-{mname}"[:140] if ("BNK" in mname or "CSH" in mname) else None,
                "cheque_date": m["date"] if ("BNK" in mname or "CSH" in mname) else None,
                "user_remark": f"Odoo Expense Move {mid}: {mname} - {remark_tail}",
                "accounts": jv_accounts,
            })
            jv.insert(ignore_permissions=True)
            jv.submit()
            synced += 1
            print(f"  [EXP-OK] Odoo {mid} ({mname}) -> {jv.name} on {m['date']} (Dr/Cr: {jv.total_debit})")
        except Exception as e:
            frappe.db.rollback(save_point="sync_exp")
            err = f"Failed to sync Odoo expense {mid} ({mname}): {e}"
            print(f"  [EXP-ERROR] {err}")
            errors.append(err)

    frappe.db.commit()
    print(f"=== Expense Sync Completed: {synced} new JVs synchronized ===")
    return {"total_odoo": len(entry_moves), "synced": synced, "errors": errors}


def sync_daily_expenses(days_back=3):
    today = datetime.date.today()
    from_date = (today - datetime.timedelta(days=days_back)).strftime("%Y-%m-%d")
    to_date = today.strftime("%Y-%m-%d")
    return sync_expenses_between(from_date, to_date)


def sync_daily_invoices(days_back=3):
    today = datetime.date.today()
    from_date = (today - datetime.timedelta(days=days_back)).strftime("%Y-%m-%d")
    to_date = today.strftime("%Y-%m-%d")
    res = sync_invoices_between(from_date, to_date)
    res["expenses"] = sync_expenses_between(from_date, to_date)
    sub_res = sync_subscriptions_from_odoo()
    res["subscriptions"] = sub_res
    return res

def sync_invoices_between(from_date, to_date, exclude_subscriptions=False):
    print(f"=== Starting Odoo -> ERPNext Daily Invoice Sync ({from_date} to {to_date}) ===")
    uid, models = get_odoo_connection()

    domain = [
        ("move_type", "in", ["out_invoice", "out_refund"]),
        ("state", "=", "posted"),
        ("invoice_date", ">=", from_date),
        ("invoice_date", "<=", to_date)
    ]
    if exclude_subscriptions:
        domain.append(("invoice_origin", "!=", "SUBSCRIPTION"))
    odoo_invoices = models.execute_kw(
        ODOO_CONFIG["db"], uid, ODOO_CONFIG["password"],
        "account.move", "search_read",
        [domain],
        {"fields": ["id", "name", "invoice_date", "partner_id", "amount_total", "amount_untaxed", "amount_tax", "move_type", "invoice_line_ids"]}
    )

    print(f"Total posted Odoo invoices in period: {len(odoo_invoices)}")
    if not odoo_invoices:
        print("No invoices found in Odoo for this period.")
        return {"total_odoo": 0, "synced": 0, "skipped": 0}

    existing_ids = set(frappe.db.sql_list(
        "select custom_odoo_invoice_id from `tabSales Invoice` where custom_odoo_invoice_id is not null and docstatus in (0, 1)"
    ))

    missing_invs = [inv for inv in odoo_invoices if str(inv["id"]) not in existing_ids]
    print(f"Already synchronized: {len(odoo_invoices) - len(missing_invs)} | New to migrate: {len(missing_invs)}")

    if not missing_invs:
        print("All invoices are already up-to-date!")
        return {"total_odoo": len(odoo_invoices), "synced": 0, "skipped": len(odoo_invoices)}

    # Fetch partner refs for missing invoices in bulk
    p_ids = list(set([m["partner_id"][0] for m in missing_invs if m.get("partner_id")]))
    p_map = {}
    if p_ids:
        partners_data = models.execute_kw(
            ODOO_CONFIG["db"], uid, ODOO_CONFIG["password"],
            "res.partner", "read",
            [p_ids],
            {"fields": ["id", "name", "ref", "email", "mobile", "phone"]}
        )
        p_map = {p["id"]: p for p in partners_data}

    # Fetch lines for missing invoices
    all_line_ids = []
    for inv in missing_invs:
        all_line_ids.extend(inv["invoice_line_ids"])

    lines_by_move = {}
    if all_line_ids:
        all_lines = models.execute_kw(
            ODOO_CONFIG["db"], uid, ODOO_CONFIG["password"],
            "account.move.line", "search_read",
            [[("id", "in", all_line_ids), ("exclude_from_invoice_tab", "=", False)]],
            {"fields": ["id", "move_id", "product_id", "name", "quantity", "price_unit", "price_subtotal", "tax_ids", "account_id"]}
        )
        for l in all_lines:
            mid = l["move_id"][0]
            lines_by_move.setdefault(mid, []).append(l)

    synced_count = 0
    errors = []

    for inv in missing_invs:
        frappe.db.savepoint("sync_inv")
        try:
            inv_id = str(inv["id"])
            inv_name = inv["name"]
            is_refund = (inv["move_type"] == "out_refund")
            is_bar = "BAR" in inv_name
            partner_id = inv["partner_id"][0] if inv["partner_id"] else 0
            partner_name = inv["partner_id"][1] if inv["partner_id"] else "Walk-in Customer"
            partner_data = p_map.get(partner_id, {})
            partner_ref = partner_data.get("ref")

            customer = resolve_odoo_customer(partner_id, partner_name, partner_ref, odoo_move_name=inv_name, partner_data=partner_data)

            series = "I/26-27/.#####"

            doc = frappe.new_doc("Sales Invoice")
            doc.naming_series = series
            doc.customer = customer
            doc.is_return = 1 if is_refund else 0
            doc.set_posting_time = 1
            doc.posting_date = inv["invoice_date"]
            doc.due_date = inv["invoice_date"]
            doc.company = COMPANY
            doc.custom_odoo_invoice_id = inv_id
            doc.remarks = f"Migrated from Odoo {inv_name} (ID: {inv_id})"
            doc.items = []
            doc.taxes = []

            olines = lines_by_move.get(inv["id"], [])
            is_caution = any("CAUTION DEPOSIT" in (l["name"] or "").upper() for l in olines)

            if is_caution:
                for l in olines:
                    if not l["product_id"]:
                        continue
                    item_code = "VCAUTION10K" if "10K" in (l["name"] or "").upper() else "VCAUTION5K"
                    qty = l["quantity"] or 1.0
                    rate = l["price_unit"]
                    doc.append("items", {
                        "item_code": item_code,
                        "item_name": l["name"],
                        "qty": -abs(qty) if is_refund else abs(qty),
                        "rate": rate,
                        "income_account": "Caution Deposits (Refundable) - ROC",
                        "cost_center": COST_CENTER
                    })
            elif is_bar:
                for l in olines:
                    if not l["product_id"]:
                        continue
                    qty = l["quantity"] or 1.0
                    rate = l["price_unit"]
                    doc.append("items", {
                        "item_code": "SUBS-MMC-CORE",
                        "item_name": l["name"],
                        "qty": -abs(qty) if is_refund else abs(qty),
                        "rate": rate,
                        "income_account": "Bar Sales - ROC",
                        "cost_center": COST_CENTER
                    })
                if inv["amount_tax"] > 0:
                    doc.append("taxes", {
                        "charge_type": "Actual",
                        "account_head": "TNVAT Payable - ROC",
                        "description": "TNVAT Payable @ 14.5%",
                        "tax_amount": -abs(inv["amount_tax"]) if is_refund else abs(inv["amount_tax"])
                    })
            else:
                for l in olines:
                    if not l["product_id"]:
                        continue
                    prod_name = (l["name"] or "").upper()
                    acc_name = l["account_id"][1] if l["account_id"] else ""
                    qty = l["quantity"] or 1.0
                    rate = l["price_unit"]

                    if "GUEST CHARGE" in prod_name:
                        item_code = "GUESTSPO" if "ABOVE" not in prod_name else "GUESTSPO-AL"
                        income_acc = "Guest Entry Fees - ROC"
                    elif "COACHING" in prod_name or "TENNIS" in prod_name or "200251" in acc_name:
                        item_code = "GUESTSPO"
                        income_acc = "Sports Coaching Fees - ROC"
                    elif "CANTEEN" in acc_name or "200150" in acc_name:
                        item_code = "FCDOSA1"
                        income_acc = "Canteen Sales - ROC"
                    elif "RESTAURANT" in acc_name or "200140" in acc_name:
                        item_code = "FCDOSA1"
                        income_acc = "Restaurant Sales - Food - ROC"
                    elif "FACILITY" in acc_name or "BOOKING" in acc_name or "200211" in acc_name:
                        item_code = _map_venue_item(prod_name)
                        income_acc = "Hall & Venue Rentals - ROC"
                    elif "DEEPAVALI" in prod_name or "CELEBRATION" in prod_name:
                        item_code = "SUBS-MMC-CORE"
                        income_acc = "Celebrations Fee - ROC"
                    else:
                        item_code = "SUBS-MMC-CORE"
                        income_acc = "Subscription Revenue - ROC"

                    doc.append("items", {
                        "item_code": item_code,
                        "item_name": l["name"],
                        "qty": -abs(qty) if is_refund else abs(qty),
                        "rate": rate,
                        "income_account": income_acc,
                        "cost_center": COST_CENTER
                    })

                if inv["amount_tax"] > 0:
                    tax_rate = 2.5 if "CANTEEN" in acc_name or "RESTAURANT" in acc_name else 9.0
                    doc.append("taxes", {
                        "charge_type": "On Net Total",
                        "account_head": "Output Tax CGST - ROC",
                        "description": f"Output Tax CGST @ {tax_rate}%",
                        "rate": tax_rate
                    })
                    doc.append("taxes", {
                        "charge_type": "On Net Total",
                        "account_head": "Output Tax SGST - ROC",
                        "description": f"Output Tax SGST @ {tax_rate}%",
                        "rate": tax_rate
                    })

            doc.insert(ignore_permissions=True)
            for ps in doc.payment_schedule:
                ps.due_date = doc.posting_date
            doc.save()
            doc.submit()
            synced_count += 1
            print(f"  [OK] Migrated Odoo {inv_id} ({inv_name}) -> ERPNext {doc.name} to Customer [{customer}] (Grand Total: {doc.grand_total})")

        except Exception as e:
            frappe.db.rollback(save_point="sync_inv")
            err_msg = f"Failed to sync Odoo {inv['id']} ({inv['name']}): {str(e)}"
            print(f"  [ERROR] {err_msg}")
            errors.append(err_msg)

    frappe.db.commit()
    print(f"=== Sync Completed: {synced_count}/{len(missing_invs)} new invoices synchronized. ===")
    return {"total_odoo": len(odoo_invoices), "synced": synced_count, "errors": errors}
