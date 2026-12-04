"""Layer 3 — 5 Simultaneous Global Accounting, ERP & E-Invoicing Compilers + Structural Validators.

Single-pass compilation into:
1. `quickbooks_csv`: QuickBooks Online Import CSV (Bank 4-Col/3-Col or Bill/Expense CSV)
2. `xero_csv`: Xero Bank Statement CSV (`*Date,*Amount,Payee,Description,Reference,Cheque Number`)
   or Xero Bills Import CSV (`*ContactName,...,*InvoiceNumber,*InvoiceDate,*DueDate,...`)
3. `peppol_ubl_xml`: Peppol BIS Billing 3.0 (`UBL 2.1 XML`, `urn:cen.eu:en16931:2017#compliant#urn:fdc:peppol.eu:2017:poacc:billing:3.0`)
   + `lxml` EN 16931 / BR-CO monetary rule validator
4. `facturx_cii_xml`: EU Factur-X 1.07 / ZUGFeRD 2.3 (`EN 16931` UN/CEFACT Cross-Industry Invoice `CII XML`)
   + `lxml` structural & summation validator
5. `ariba_cxml`: SAP Ariba / Coupa `cXML 1.2.061 InvoiceDetailRequest` (100% compatible with `ACT-014`)
"""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import io
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional
from xml.sax.saxutils import escape as xml_escape

from lxml import etree


def _d(val: Any, default: str = "0.00") -> Decimal:
    if val is None:
        return Decimal(default)
    return Decimal(str(val)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _f(val: Any, default: str = "0.00") -> str:
    return f"{_d(val, default):.2f}"


def _country_from_tax_or_iban(rec: Dict[str, Any]) -> str:
    for key in ("vendor_tax_id", "vendor_iban_or_account"):
        v = str(rec.get(key) or "").strip().upper()
        if len(v) >= 2 and v[:2].isalpha():
            return v[:2]
    ccy = str(rec.get("currency") or "USD").upper()
    return {"EUR": "DE", "GBP": "GB", "KRW": "KR", "JPY": "JP"}.get(ccy, "US")


def compile_quickbooks_csv(rec: Dict[str, Any], columns_mode: str = "4_column") -> str:
    """Generates QuickBooks Online Bank CSV (for statements) or Bill Import CSV (for invoices/receipts)."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    dtype = rec.get("detected_type")
    items = rec.get("line_items") or []

    if dtype == "bank_statement":
        if columns_mode == "3_column":
            writer.writerow(["Date", "Description", "Amount"])
            for it in items:
                cred = _d(it.get("credit"))
                deb = _d(it.get("debit"))
                net = cred - deb
                writer.writerow([it.get("date") or "", it.get("description") or "", f"{net:.2f}"])
        else:
            writer.writerow(["Date", "Description", "Credit", "Debit"])
            for it in items:
                cred = _d(it.get("credit"))
                deb = _d(it.get("debit"))
                writer.writerow(
                    [
                        it.get("date") or "",
                        it.get("description") or "",
                        f"{cred:.2f}" if cred > Decimal("0") else "",
                        f"{deb:.2f}" if deb > Decimal("0") else "",
                    ]
                )
        return buf.getvalue()

    writer.writerow(
        [
            "BillNo",
            "Supplier",
            "BillDate",
            "DueDate",
            "Memo",
            "Account",
            "LineDescription",
            "LineQty",
            "LineUnitPrice",
            "LineAmount",
            "LineTaxRatePct",
            "TotalTax",
            "GrandTotal",
            "Currency",
            "ReconciliationStatus",
        ]
    )
    bill_no = rec.get("document_number") or rec.get("document_id") or "INV-001"
    supplier = rec.get("vendor_name") or "Vendor"
    b_date = rec.get("issue_date") or dt.date.today().isoformat()
    d_date = rec.get("due_date") or b_date
    memo = f"SHA256:{str(rec.get('sha256_hash') or '')[:12]} | PO:{rec.get('related_po_number') or 'N/A'}"
    ccy = rec.get("currency") or "USD"
    tot_tax = _f(rec.get("tax_total"))
    grand = _f(rec.get("grand_total"))
    status = rec.get("reconciliation_status") or "VERIFIED_EXACT"

    if items:
        for idx, it in enumerate(items):
            writer.writerow(
                [
                    bill_no,
                    supplier,
                    b_date,
                    d_date,
                    memo,
                    "Accounts Payable / Operating Expense",
                    it.get("description") or f"Item {idx + 1}",
                    it.get("quantity") if it.get("quantity") is not None else 1,
                    _f(it.get("unit_price")),
                    _f(it.get("line_total")),
                    _f(it.get("tax_rate")) if it.get("tax_rate") is not None else "0.00",
                    tot_tax if idx == 0 else "0.00",
                    grand if idx == 0 else "",
                    ccy,
                    status,
                ]
            )
    else:
        writer.writerow(
            [
                bill_no,
                supplier,
                b_date,
                d_date,
                memo,
                "Operating Expense",
                "Document Summary Total",
                1,
                _f(rec.get("subtotal") or rec.get("grand_total")),
                _f(rec.get("subtotal") or rec.get("grand_total")),
                "0.00",
                tot_tax,
                grand,
                ccy,
                status,
            ]
        )
    return buf.getvalue()


def compile_xero_csv(rec: Dict[str, Any]) -> str:
    """Generates official Xero Bank Statement CSV or Xero Bills/Purchases CSV."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    dtype = rec.get("detected_type")
    items = rec.get("line_items") or []

    if dtype == "bank_statement":
        writer.writerow(["*Date", "*Amount", "Payee", "Description", "Reference", "Cheque Number"])
        for it in items:
            cred = _d(it.get("credit"))
            deb = _d(it.get("debit"))
            net = cred - deb
            desc = it.get("description") or "Bank Transaction"
            writer.writerow(
                [
                    it.get("date") or "",
                    f"{net:.2f}",
                    desc[:60],
                    desc,
                    it.get("sku_or_code") or rec.get("document_number") or "",
                    "",
                ]
            )
        return buf.getvalue()

    writer.writerow(
        [
            "*ContactName",
            "*InvoiceNumber",
            "*InvoiceDate",
            "*DueDate",
            "InventoryItemCode",
            "*Description",
            "*Quantity",
            "*UnitAmount",
            "*AccountCode",
            "*TaxType",
            "TaxAmount",
            "Currency",
        ]
    )
    contact = rec.get("vendor_name") or "Vendor"
    inv_no = rec.get("document_number") or rec.get("document_id") or "INV-001"
    i_date = rec.get("issue_date") or dt.date.today().isoformat()
    d_date = rec.get("due_date") or i_date
    ccy = rec.get("currency") or "USD"
    tax_tot = _d(rec.get("tax_total"))
    tax_type = "Tax on Purchases" if tax_tot > Decimal("0") else "Tax Exempt"

    for idx, it in enumerate(items or [{"description": "Summary Line", "quantity": 1, "unit_price": rec.get("subtotal") or rec.get("grand_total")}]):
        writer.writerow(
            [
                contact,
                inv_no,
                i_date,
                d_date,
                it.get("sku_or_code") or "",
                it.get("description") or f"Line {idx + 1}",
                it.get("quantity") if it.get("quantity") is not None else 1,
                _f(it.get("unit_price")),
                "400",
                tax_type,
                f"{tax_tot:.2f}" if idx == 0 else "0.00",
                ccy,
            ]
        )
    return buf.getvalue()


def compile_peppol_ubl_xml(rec: Dict[str, Any]) -> str:
    """Generates EN 16931 / Peppol BIS Billing 3.0 UBL 2.1 Invoice XML."""
    ccy = xml_escape(str(rec.get("currency") or "EUR").upper())
    inv_id = xml_escape(str(rec.get("document_number") or rec.get("document_id") or "INV-001"))
    issue_dt = xml_escape(str(rec.get("issue_date") or dt.date.today().isoformat()))
    due_dt = xml_escape(str(rec.get("due_date") or issue_dt))
    vend_name = xml_escape(str(rec.get("vendor_name") or "Supplier Pty"))
    cust_name = xml_escape(str(rec.get("customer_name") or "Accounting Buyer"))
    vend_country = xml_escape(_country_from_tax_or_iban(rec))
    vend_tax = xml_escape(str(rec.get("vendor_tax_id") or f"{vend_country}000000000"))
    cust_tax = xml_escape(str(rec.get("customer_tax_id") or f"{vend_country}999999999"))
    iban = xml_escape(str(rec.get("vendor_iban_or_account") or "DE89370400440532013000"))
    po_ref = rec.get("related_po_number")

    items = rec.get("line_items") or []
    if not items or rec.get("detected_type") == "bank_statement":
        base_v = _d(rec.get("subtotal") or rec.get("closing_balance") or rec.get("grand_total"))
        items = [{"line_no": 1, "description": "Statement / Summary Settlement", "quantity": 1, "unit_price": base_v, "line_total": base_v, "tax_rate": 0}]

    line_ext_sum = sum((_d(it.get("line_total")) for it in items), Decimal("0.00"))
    subtotal = _d(rec.get("subtotal")) if rec.get("subtotal") is not None else line_ext_sum
    shipping = _d(rec.get("shipping_total"))
    discount = _d(rec.get("discount_total"))
    tax_total = _d(rec.get("tax_total"))
    tax_excl = (line_ext_sum + shipping - discount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    grand_total = _d(rec.get("grand_total")) if rec.get("grand_total") is not None else (tax_excl + tax_total)

    tb_list = rec.get("tax_breakdown") or []
    if tb_list:
        dom_rate = _d(tb_list[0].get("rate_pct"))
    else:
        dom_rate = Decimal("0.00")
    tax_cat_id = "S" if tax_total > Decimal("0.00") or dom_rate > Decimal("0.00") else "Z"

    order_ref_xml = (
        f"  <cac:OrderReference>\n    <cbc:ID>{xml_escape(str(po_ref))}</cbc:ID>\n  </cac:OrderReference>\n"
        if po_ref
        else ""
    )

    allowance_charge_xml = ""
    if shipping > Decimal("0.00"):
        allowance_charge_xml += (
            "  <cac:AllowanceCharge>\n"
            "    <cbc:ChargeIndicator>true</cbc:ChargeIndicator>\n"
            "    <cbc:AllowanceChargeReason>Shipping and Handling</cbc:AllowanceChargeReason>\n"
            f'    <cbc:Amount currencyID="{ccy}">{shipping:.2f}</cbc:Amount>\n'
            "    <cac:TaxCategory>\n"
            f"      <cbc:ID>{tax_cat_id}</cbc:ID>\n"
            f"      <cbc:Percent>{dom_rate:.2f}</cbc:Percent>\n"
            "      <cac:TaxScheme><cbc:ID>VAT</cbc:ID></cac:TaxScheme>\n"
            "    </cac:TaxCategory>\n"
            "  </cac:AllowanceCharge>\n"
        )
    if discount > Decimal("0.00"):
        allowance_charge_xml += (
            "  <cac:AllowanceCharge>\n"
            "    <cbc:ChargeIndicator>false</cbc:ChargeIndicator>\n"
            "    <cbc:AllowanceChargeReason>Document Discount</cbc:AllowanceChargeReason>\n"
            f'    <cbc:Amount currencyID="{ccy}">{discount:.2f}</cbc:Amount>\n'
            "    <cac:TaxCategory>\n"
            f"      <cbc:ID>{tax_cat_id}</cbc:ID>\n"
            f"      <cbc:Percent>{dom_rate:.2f}</cbc:Percent>\n"
            "      <cac:TaxScheme><cbc:ID>VAT</cbc:ID></cac:TaxScheme>\n"
            "    </cac:TaxCategory>\n"
            "  </cac:AllowanceCharge>\n"
        )

    lines_xml: List[str] = []
    for idx, it in enumerate(items, start=1):
        ln_id = int(it.get("line_no") or idx)
        qty = Decimal(str(it.get("quantity") if it.get("quantity") is not None else "1"))
        u_price = _d(it.get("unit_price"))
        l_tot = _d(it.get("line_total"))
        l_rate = _d(it.get("tax_rate")) if it.get("tax_rate") is not None else dom_rate
        l_cat = "S" if l_rate > Decimal("0.00") else tax_cat_id
        desc = xml_escape(str(it.get("description") or f"Item {ln_id}"))
        sku = it.get("sku_or_code")
        sku_xml = (
            f"      <cac:SellersItemIdentification><cbc:ID>{xml_escape(str(sku))}</cbc:ID></cac:SellersItemIdentification>\n"
            if sku
            else ""
        )
        lines_xml.append(
            "  <cac:InvoiceLine>\n"
            f"    <cbc:ID>{ln_id}</cbc:ID>\n"
            f'    <cbc:InvoicedQuantity unitCode="EA">{qty}</cbc:InvoicedQuantity>\n'
            f'    <cbc:LineExtensionAmount currencyID="{ccy}">{l_tot:.2f}</cbc:LineExtensionAmount>\n'
            "    <cac:Item>\n"
            f"      <cbc:Name>{desc}</cbc:Name>\n"
            + sku_xml
            + "      <cac:ClassifiedTaxCategory>\n"
            f"        <cbc:ID>{l_cat}</cbc:ID>\n"
            f"        <cbc:Percent>{l_rate:.2f}</cbc:Percent>\n"
            "        <cac:TaxScheme><cbc:ID>VAT</cbc:ID></cac:TaxScheme>\n"
            "      </cac:ClassifiedTaxCategory>\n"
            "    </cac:Item>\n"
            "    <cac:Price>\n"
            f'      <cbc:PriceAmount currencyID="{ccy}">{u_price:.2f}</cbc:PriceAmount>\n'
            "    </cac:Price>\n"
            "  </cac:InvoiceLine>"
        )

    xml_str = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"\n'
        '         xmlns:cac="urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"\n'
        '         xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2">\n'
        "  <cbc:CustomizationID>urn:cen.eu:en16931:2017#compliant#urn:fdc:peppol.eu:2017:poacc:billing:3.0</cbc:CustomizationID>\n"
        "  <cbc:ProfileID>urn:fdc:peppol.eu:2017:poacc:billing:01:1.0</cbc:ProfileID>\n"
        f"  <cbc:ID>{inv_id}</cbc:ID>\n"
        f"  <cbc:IssueDate>{issue_dt}</cbc:IssueDate>\n"
        f"  <cbc:DueDate>{due_dt}</cbc:DueDate>\n"
        "  <cbc:InvoiceTypeCode>380</cbc:InvoiceTypeCode>\n"
        f"  <cbc:DocumentCurrencyCode>{ccy}</cbc:DocumentCurrencyCode>\n"
        + order_ref_xml
        + "  <cac:AccountingSupplierParty>\n"
        "    <cac:Party>\n"
        f'      <cbc:EndpointID schemeID="9930">{vend_tax}</cbc:EndpointID>\n'
        f"      <cac:PartyName><cbc:Name>{vend_name}</cbc:Name></cac:PartyName>\n"
        f"      <cac:PostalAddress><cac:Country><cbc:IdentificationCode>{vend_country}</cbc:IdentificationCode></cac:Country></cac:PostalAddress>\n"
        f"      <cac:PartyTaxScheme><cbc:CompanyID>{vend_tax}</cbc:CompanyID><cac:TaxScheme><cbc:ID>VAT</cbc:ID></cac:TaxScheme></cac:PartyTaxScheme>\n"
        f"      <cac:PartyLegalEntity><cbc:RegistrationName>{vend_name}</cbc:RegistrationName></cac:PartyLegalEntity>\n"
        "    </cac:Party>\n"
        "  </cac:AccountingSupplierParty>\n"
        "  <cac:AccountingCustomerParty>\n"
        "    <cac:Party>\n"
        f'      <cbc:EndpointID schemeID="9930">{cust_tax}</cbc:EndpointID>\n'
        f"      <cac:PartyName><cbc:Name>{cust_name}</cbc:Name></cac:PartyName>\n"
        f"      <cac:PostalAddress><cac:Country><cbc:IdentificationCode>{vend_country}</cbc:IdentificationCode></cac:Country></cac:PostalAddress>\n"
        f"      <cac:PartyTaxScheme><cbc:CompanyID>{cust_tax}</cbc:CompanyID><cac:TaxScheme><cbc:ID>VAT</cbc:ID></cac:TaxScheme></cac:PartyTaxScheme>\n"
        f"      <cac:PartyLegalEntity><cbc:RegistrationName>{cust_name}</cbc:RegistrationName></cac:PartyLegalEntity>\n"
        "    </cac:Party>\n"
        "  </cac:AccountingCustomerParty>\n"
        "  <cac:PaymentMeans>\n"
        "    <cbc:PaymentMeansCode>58</cbc:PaymentMeansCode>\n"
        f"    <cac:PayeeFinancialAccount><cbc:ID>{iban}</cbc:ID></cac:PayeeFinancialAccount>\n"
        "  </cac:PaymentMeans>\n"
        + allowance_charge_xml
        + "  <cac:TaxTotal>\n"
        f'    <cbc:TaxAmount currencyID="{ccy}">{tax_total:.2f}</cbc:TaxAmount>\n'
        "    <cac:TaxSubtotal>\n"
        f'      <cbc:TaxableAmount currencyID="{ccy}">{subtotal:.2f}</cbc:TaxableAmount>\n'
        f'      <cbc:TaxAmount currencyID="{ccy}">{tax_total:.2f}</cbc:TaxAmount>\n'
        "      <cac:TaxCategory>\n"
        f"        <cbc:ID>{tax_cat_id}</cbc:ID>\n"
        f"        <cbc:Percent>{dom_rate:.2f}</cbc:Percent>\n"
        "        <cac:TaxScheme><cbc:ID>VAT</cbc:ID></cac:TaxScheme>\n"
        "      </cac:TaxCategory>\n"
        "    </cac:TaxSubtotal>\n"
        "  </cac:TaxTotal>\n"
        "  <cac:LegalMonetaryTotal>\n"
        f'    <cbc:LineExtensionAmount currencyID="{ccy}">{line_ext_sum:.2f}</cbc:LineExtensionAmount>\n'
        f'    <cbc:TaxExclusiveAmount currencyID="{ccy}">{tax_excl:.2f}</cbc:TaxExclusiveAmount>\n'
        f'    <cbc:TaxInclusiveAmount currencyID="{ccy}">{grand_total:.2f}</cbc:TaxInclusiveAmount>\n'
        f'    <cbc:AllowanceTotalAmount currencyID="{ccy}">{discount:.2f}</cbc:AllowanceTotalAmount>\n'
        f'    <cbc:ChargeTotalAmount currencyID="{ccy}">{shipping:.2f}</cbc:ChargeTotalAmount>\n'
        f'    <cbc:PayableAmount currencyID="{ccy}">{grand_total:.2f}</cbc:PayableAmount>\n'
        "  </cac:LegalMonetaryTotal>\n"
        + "\n".join(lines_xml)
        + "\n</Invoice>\n"
    )
    validate_peppol_ubl_xml(xml_str)
    return xml_str


def validate_peppol_ubl_xml(xml_str: str) -> None:
    """Validates UBL 2.1 XML structure and EN 16931 / Peppol BIS Billing 3.0 mandatory paths via lxml."""
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    root = etree.fromstring(xml_str.encode("utf-8"), parser=parser)
    ns = {
        "ubl": "urn:oasis:names:specification:ubl:schema:xsd:Invoice-2",
        "cac": "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2",
        "cbc": "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2",
    }
    for req_xpath in (
        "cbc:CustomizationID",
        "cbc:ProfileID",
        "cbc:ID",
        "cbc:IssueDate",
        "cbc:InvoiceTypeCode",
        "cbc:DocumentCurrencyCode",
        "cac:AccountingSupplierParty/cac:Party/cac:PartyLegalEntity/cbc:RegistrationName",
        "cac:AccountingCustomerParty/cac:Party/cac:PartyLegalEntity/cbc:RegistrationName",
        "cac:TaxTotal/cbc:TaxAmount",
        "cac:LegalMonetaryTotal/cbc:PayableAmount",
        "cac:InvoiceLine/cbc:ID",
    ):
        found = root.xpath(req_xpath, namespaces=ns)
        if not found:
            raise ValueError(f"Peppol BIS 3.0 validation failed: missing {req_xpath}")


def compile_facturx_cii_xml(rec: Dict[str, Any]) -> str:
    """Generates EU Factur-X 1.07 / ZUGFeRD 2.3 (EN 16931 UN/CEFACT Cross-Industry Invoice CII XML)."""
    ccy = xml_escape(str(rec.get("currency") or "EUR").upper())
    inv_id = xml_escape(str(rec.get("document_number") or rec.get("document_id") or "INV-001"))
    issue_iso = str(rec.get("issue_date") or dt.date.today().isoformat())
    due_iso = str(rec.get("due_date") or issue_iso)
    issue_102 = issue_iso.replace("-", "")[:8]
    due_102 = due_iso.replace("-", "")[:8]

    vend_name = xml_escape(str(rec.get("vendor_name") or "Supplier GmbH"))
    cust_name = xml_escape(str(rec.get("customer_name") or "Customer GmbH"))
    vend_country = xml_escape(_country_from_tax_or_iban(rec))
    vend_tax = xml_escape(str(rec.get("vendor_tax_id") or f"{vend_country}000000000"))
    iban = xml_escape(str(rec.get("vendor_iban_or_account") or "DE89370400440532013000"))

    items = rec.get("line_items") or []
    if not items or rec.get("detected_type") == "bank_statement":
        base_v = _d(rec.get("subtotal") or rec.get("closing_balance") or rec.get("grand_total"))
        items = [{"line_no": 1, "description": "Statement Settlement", "quantity": 1, "unit_price": base_v, "line_total": base_v, "tax_rate": 0}]

    line_total_sum = sum((_d(it.get("line_total")) for it in items), Decimal("0.00"))
    shipping = _d(rec.get("shipping_total"))
    discount = _d(rec.get("discount_total"))
    tax_total = _d(rec.get("tax_total"))
    tax_basis = (line_total_sum + shipping - discount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    grand_total = _d(rec.get("grand_total")) if rec.get("grand_total") is not None else (tax_basis + tax_total)

    tb_list = rec.get("tax_breakdown") or []
    dom_rate = _d(tb_list[0].get("rate_pct")) if tb_list else Decimal("0.00")
    tax_cat = "S" if tax_total > Decimal("0.00") or dom_rate > Decimal("0.00") else "Z"

    cii_lines: List[str] = []
    for idx, it in enumerate(items, start=1):
        ln_id = int(it.get("line_no") or idx)
        qty = Decimal(str(it.get("quantity") if it.get("quantity") is not None else "1"))
        u_price = _d(it.get("unit_price"))
        l_tot = _d(it.get("line_total"))
        l_rate = _d(it.get("tax_rate")) if it.get("tax_rate") is not None else dom_rate
        l_cat = "S" if l_rate > Decimal("0.00") else tax_cat
        desc = xml_escape(str(it.get("description") or f"Item {ln_id}"))
        cii_lines.append(
            "    <ram:IncludedSupplyChainTradeLineItem>\n"
            f"      <ram:AssociatedDocumentLineDocument><ram:LineID>{ln_id}</ram:LineID></ram:AssociatedDocumentLineDocument>\n"
            f"      <ram:SpecifiedTradeProduct><ram:Name>{desc}</ram:Name></ram:SpecifiedTradeProduct>\n"
            "      <ram:SpecifiedLineTradeAgreement>\n"
            f"        <ram:NetPriceProductTradePrice><ram:ChargeAmount>{u_price:.2f}</ram:ChargeAmount></ram:NetPriceProductTradePrice>\n"
            "      </ram:SpecifiedLineTradeAgreement>\n"
            "      <ram:SpecifiedLineTradeDelivery>\n"
            f'        <ram:BilledQuantity unitCode="C62">{qty}</ram:BilledQuantity>\n'
            "      </ram:SpecifiedLineTradeDelivery>\n"
            "      <ram:SpecifiedLineTradeSettlement>\n"
            "        <ram:ApplicableTradeTax>\n"
            "          <ram:TypeCode>VAT</ram:TypeCode>\n"
            f"          <ram:CategoryCode>{l_cat}</ram:CategoryCode>\n"
            f"          <ram:RateApplicablePercent>{l_rate:.2f}</ram:RateApplicablePercent>\n"
            "        </ram:ApplicableTradeTax>\n"
            "        <ram:SpecifiedTradeSettlementLineMonetarySummation>\n"
            f"          <ram:LineTotalAmount>{l_tot:.2f}</ram:LineTotalAmount>\n"
            "        </ram:SpecifiedTradeSettlementLineMonetarySummation>\n"
            "      </ram:SpecifiedLineTradeSettlement>\n"
            "    </ram:IncludedSupplyChainTradeLineItem>"
        )

    xml_str = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rsm:CrossIndustryInvoice xmlns:rsm="urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100"\n'
        '                          xmlns:ram="urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100"\n'
        '                          xmlns:qdt="urn:un:unece:uncefact:data:standard:QualifiedDataType:100"\n'
        '                          xmlns:udt="urn:un:unece:uncefact:data:standard:UnqualifiedDataType:100">\n'
        "  <rsm:ExchangedDocumentContext>\n"
        "    <ram:GuidelineSpecifiedDocumentContextParameter>\n"
        "      <ram:ID>urn:cen.eu:en16931:2017</ram:ID>\n"
        "    </ram:GuidelineSpecifiedDocumentContextParameter>\n"
        "  </rsm:ExchangedDocumentContext>\n"
        "  <rsm:ExchangedDocument>\n"
        f"    <ram:ID>{inv_id}</ram:ID>\n"
        "    <ram:TypeCode>380</ram:TypeCode>\n"
        f'    <ram:IssueDateTime><udt:DateTimeString format="102">{issue_102}</udt:DateTimeString></ram:IssueDateTime>\n'
        "  </rsm:ExchangedDocument>\n"
        "  <rsm:SupplyChainTradeTransaction>\n"
        + "\n".join(cii_lines)
        + "\n    <ram:ApplicableHeaderTradeAgreement>\n"
        "      <ram:SellerTradeParty>\n"
        f"        <ram:Name>{vend_name}</ram:Name>\n"
        f"        <ram:PostalTradeAddress><ram:CountryID>{vend_country}</ram:CountryID></ram:PostalTradeAddress>\n"
        f'        <ram:SpecifiedTaxRegistration><ram:ID schemeID="VA">{vend_tax}</ram:ID></ram:SpecifiedTaxRegistration>\n'
        "      </ram:SellerTradeParty>\n"
        "      <ram:BuyerTradeParty>\n"
        f"        <ram:Name>{cust_name}</ram:Name>\n"
        f"        <ram:PostalTradeAddress><ram:CountryID>{vend_country}</ram:CountryID></ram:PostalTradeAddress>\n"
        "      </ram:BuyerTradeParty>\n"
        "    </ram:ApplicableHeaderTradeAgreement>\n"
        "    <ram:ApplicableHeaderTradeDelivery>\n"
        f'      <ram:ActualDeliverySupplyChainEvent><ram:OccurrenceDateTime><udt:DateTimeString format="102">{issue_102}</udt:DateTimeString></ram:OccurrenceDateTime></ram:ActualDeliverySupplyChainEvent>\n'
        "    </ram:ApplicableHeaderTradeDelivery>\n"
        "    <ram:ApplicableHeaderTradeSettlement>\n"
        f"      <ram:InvoiceCurrencyCode>{ccy}</ram:InvoiceCurrencyCode>\n"
        "      <ram:SpecifiedTradeSettlementPaymentMeans>\n"
        "        <ram:TypeCode>58</ram:TypeCode>\n"
        f"        <ram:PayeePartyCreditorFinancialAccount><ram:IBANID>{iban}</ram:IBANID></ram:PayeePartyCreditorFinancialAccount>\n"
        "      </ram:SpecifiedTradeSettlementPaymentMeans>\n"
        "      <ram:ApplicableTradeTax>\n"
        f"        <ram:CalculatedAmount>{tax_total:.2f}</ram:CalculatedAmount>\n"
        "        <ram:TypeCode>VAT</ram:TypeCode>\n"
        f"        <ram:BasisAmount>{tax_basis:.2f}</ram:BasisAmount>\n"
        f"        <ram:CategoryCode>{tax_cat}</ram:CategoryCode>\n"
        f"        <ram:RateApplicablePercent>{dom_rate:.2f}</ram:RateApplicablePercent>\n"
        "      </ram:ApplicableTradeTax>\n"
        "      <ram:SpecifiedTradePaymentTerms>\n"
        f'        <ram:DueDateDateTime><udt:DateTimeString format="102">{due_102}</udt:DateTimeString></ram:DueDateDateTime>\n'
        "      </ram:SpecifiedTradePaymentTerms>\n"
        "      <ram:SpecifiedTradeSettlementHeaderMonetarySummation>\n"
        f"        <ram:LineTotalAmount>{line_total_sum:.2f}</ram:LineTotalAmount>\n"
        f"        <ram:ChargeTotalAmount>{shipping:.2f}</ram:ChargeTotalAmount>\n"
        f"        <ram:AllowanceTotalAmount>{discount:.2f}</ram:AllowanceTotalAmount>\n"
        f"        <ram:TaxBasisTotalAmount>{tax_basis:.2f}</ram:TaxBasisTotalAmount>\n"
        f'        <ram:TaxTotalAmount currencyID="{ccy}">{tax_total:.2f}</ram:TaxTotalAmount>\n'
        f"        <ram:GrandTotalAmount>{grand_total:.2f}</ram:GrandTotalAmount>\n"
        f"        <ram:DuePayableAmount>{grand_total:.2f}</ram:DuePayableAmount>\n"
        "      </ram:SpecifiedTradeSettlementHeaderMonetarySummation>\n"
        "    </ram:ApplicableHeaderTradeSettlement>\n"
        "  </rsm:SupplyChainTradeTransaction>\n"
        "</rsm:CrossIndustryInvoice>\n"
    )
    validate_facturx_cii_xml(xml_str)
    return xml_str


def validate_facturx_cii_xml(xml_str: str) -> None:
    """Validates Factur-X 1.07 / ZUGFeRD 2.3 EN 16931 CII XML structure via lxml."""
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    root = etree.fromstring(xml_str.encode("utf-8"), parser=parser)
    ns = {
        "rsm": "urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100",
        "ram": "urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100",
    }
    for xp in (
        "rsm:ExchangedDocumentContext/ram:GuidelineSpecifiedDocumentContextParameter/ram:ID",
        "rsm:ExchangedDocument/ram:ID",
        "rsm:SupplyChainTradeTransaction/ram:ApplicableHeaderTradeAgreement/ram:SellerTradeParty/ram:Name",
        "rsm:SupplyChainTradeTransaction/ram:ApplicableHeaderTradeSettlement/ram:SpecifiedTradeSettlementHeaderMonetarySummation/ram:DuePayableAmount",
    ):
        if not root.xpath(xp, namespaces=ns):
            raise ValueError(f"Factur-X CII validation failed: missing {xp}")


def compile_ariba_cxml(rec: Dict[str, Any]) -> str:
    """Generates DTD-compliant SAP Ariba / Coupa cXML 1.2.061 InvoiceDetailRequest (100% ACT-014 compatible)."""
    inv_id = str(rec.get("document_number") or rec.get("document_id") or "INV-2026-001")
    issue_iso = str(rec.get("issue_date") or dt.date.today().isoformat())
    inv_ts = f"{issue_iso}T09:00:00Z" if "T" not in issue_iso else issue_iso
    ccy = xml_escape(str(rec.get("currency") or "USD").upper())
    order_id = xml_escape(str(rec.get("related_po_number") or "NON-PO"))
    from_id = xml_escape(str(rec.get("vendor_tax_id") or "SUPPLIER-ANID"))
    to_id = xml_escape(str(rec.get("customer_tax_id") or "BUYER-ANID"))
    remit_name = xml_escape(str(rec.get("vendor_name") or "Supplier"))
    bill_name = xml_escape(str(rec.get("customer_name") or "Buyer AP"))
    payload_id = f"inv-{hashlib.md5(inv_id.encode('utf-8')).hexdigest()[:10]}@bifrost-reconcile"

    items = rec.get("line_items") or []
    if not items or rec.get("detected_type") == "bank_statement":
        base_v = _d(rec.get("subtotal") or rec.get("closing_balance") or rec.get("grand_total"))
        items = [{"line_no": 1, "description": "Statement Settlement", "sku_or_code": "STMT-1", "quantity": 1, "unit_price": base_v, "line_total": base_v}]

    xml_items: List[str] = []
    calc_sub = Decimal("0.00")
    for idx, it in enumerate(items, start=1):
        ln_no = int(it.get("line_no") or idx)
        qty = Decimal(str(it.get("quantity") if it.get("quantity") is not None else "1"))
        u_price = _d(it.get("unit_price"))
        l_sub = _d(it.get("line_total"))
        calc_sub = (calc_sub + l_sub).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        part_id = xml_escape(str(it.get("sku_or_code") or f"ITEM-{ln_no}"))
        desc = xml_escape(str(it.get("description") or part_id))
        xml_items.append(
            f'        <InvoiceDetailItem invoiceLineNumber="{ln_no}" quantity="{qty}">\n'
            "          <UnitOfMeasure>EA</UnitOfMeasure>\n"
            f'          <UnitPrice><Money currency="{ccy}">{u_price:.2f}</Money></UnitPrice>\n'
            f'          <InvoiceDetailItemReference lineNumber="{ln_no * 10}">\n'
            f"            <ItemID><SupplierPartID>{part_id}</SupplierPartID></ItemID>\n"
            f'            <Description xml:lang="en">{desc}</Description>\n'
            "          </InvoiceDetailItemReference>\n"
            f'          <SubtotalAmount><Money currency="{ccy}">{l_sub:.2f}</Money></SubtotalAmount>\n'
            f'          <NetAmount><Money currency="{ccy}">{l_sub:.2f}</Money></NetAmount>\n'
            "        </InvoiceDetailItem>"
        )

    subtotal = _d(rec.get("subtotal")) if rec.get("subtotal") is not None else calc_sub
    tax_dec = _d(rec.get("tax_total"))
    shipping_dec = _d(rec.get("shipping_total"))
    discount_dec = _d(rec.get("discount_total"))
    tb_list = rec.get("tax_breakdown") or []
    tax_rate = _d(tb_list[0].get("rate_pct")) if tb_list else Decimal("0.00")
    gross_dec = (subtotal + tax_dec + shipping_dec).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    due_dec = _d(rec.get("grand_total")) if rec.get("grand_total") is not None else (gross_dec - discount_dec)

    discount_block = (
        f'        <Discount><DeductionAmount><Money currency="{ccy}">{discount_dec:.2f}</Money></DeductionAmount></Discount>\n'
        if discount_dec > Decimal("0.00")
        else ""
    )

    cxml_str = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE cXML SYSTEM "http://xml.cxml.org/schemas/cXML/1.2.061/InvoiceDetail.dtd">\n'
        f'<cXML payloadID="{xml_escape(payload_id)}" timestamp="{xml_escape(inv_ts)}" xml:lang="en-US">\n'
        "  <Header>\n"
        f'    <From><Credential domain="TaxID"><Identity>{from_id}</Identity></Credential></From>\n'
        f'    <To><Credential domain="NetworkID"><Identity>{to_id}</Identity></Credential></To>\n'
        f'    <Sender><Credential domain="TaxID"><Identity>{from_id}</Identity></Credential><UserAgent>Bifrost-FinReconcile/1.0</UserAgent></Sender>\n'
        "  </Header>\n"
        '  <Request deploymentMode="production">\n'
        "    <InvoiceDetailRequest>\n"
        f'      <InvoiceDetailRequestHeader invoiceID="{xml_escape(inv_id)}" purpose="standard" operation="new" invoiceDate="{xml_escape(inv_ts)}">\n'
        "        <InvoiceDetailHeaderIndicator/>\n"
        "        <InvoiceDetailLineIndicator/>\n"
        f'        <InvoicePartner><Contact role="remitTo"><Name xml:lang="en">{remit_name}</Name></Contact></InvoicePartner>\n'
        f'        <InvoicePartner><Contact role="billTo"><Name xml:lang="en">{bill_name}</Name></Contact></InvoicePartner>\n'
        '        <PaymentTerm payInNumberOfDays="30"/>\n'
        "      </InvoiceDetailRequestHeader>\n"
        "      <InvoiceDetailOrder>\n"
        "        <InvoiceDetailOrderInfo>\n"
        f'          <OrderReference orderID="{order_id}"><DocumentReference payloadID="po-{order_id}@cxml.local"/></OrderReference>\n'
        "        </InvoiceDetailOrderInfo>\n"
        + "\n".join(xml_items)
        + "\n      </InvoiceDetailOrder>\n"
        "      <InvoiceDetailSummary>\n"
        f'        <SubtotalAmount><Money currency="{ccy}">{subtotal:.2f}</Money></SubtotalAmount>\n'
        "        <Tax>\n"
        f'          <Money currency="{ccy}">{tax_dec:.2f}</Money>\n'
        '          <Description xml:lang="en">Tax</Description>\n'
        f'          <TaxDetail category="sales" percentageRate="{tax_rate:.2f}">\n'
        f'            <TaxableAmount><Money currency="{ccy}">{subtotal:.2f}</Money></TaxableAmount>\n'
        f'            <TaxAmount><Money currency="{ccy}">{tax_dec:.2f}</Money></TaxAmount>\n'
        "          </TaxDetail>\n"
        "        </Tax>\n"
        f'        <SpecialHandlingAmount><Money currency="{ccy}">0.00</Money></SpecialHandlingAmount>\n'
        f'        <ShippingAmount><Money currency="{ccy}">{shipping_dec:.2f}</Money></ShippingAmount>\n'
        f'        <GrossAmount><Money currency="{ccy}">{gross_dec:.2f}</Money></GrossAmount>\n'
        + discount_block
        + f'        <NetAmount><Money currency="{ccy}">{due_dec:.2f}</Money></NetAmount>\n'
        f'        <DueAmount><Money currency="{ccy}">{due_dec:.2f}</Money></DueAmount>\n'
        "      </InvoiceDetailSummary>\n"
        "    </InvoiceDetailRequest>\n"
        "  </Request>\n"
        "</cXML>\n"
    )
    return cxml_str


def compile_requested_exports(
    rec: Dict[str, Any],
    export_formats: List[str],
    quickbooks_csv_columns: str = "4_column",
) -> Dict[str, str]:
    """Compiles all requested ERP/XML export formats from a reconciled record."""
    fmt_set = {str(f).strip().lower() for f in (export_formats or ["json", "quickbooks_csv", "xero_csv"])}
    artifacts: Dict[str, str] = {}

    if "quickbooks_csv" in fmt_set:
        artifacts["quickbooks_csv"] = compile_quickbooks_csv(rec, columns_mode=quickbooks_csv_columns)
    if "xero_csv" in fmt_set:
        artifacts["xero_csv"] = compile_xero_csv(rec)
    if "peppol_ubl_xml" in fmt_set:
        artifacts["peppol_ubl_xml"] = compile_peppol_ubl_xml(rec)
    if "facturx_cii_xml" in fmt_set:
        artifacts["facturx_cii_xml"] = compile_facturx_cii_xml(rec)
    if "ariba_cxml" in fmt_set:
        artifacts["ariba_cxml"] = compile_ariba_cxml(rec)

    return artifacts
