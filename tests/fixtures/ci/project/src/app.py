"""A governed billing agent: the tools `watchlight test --ci` scans for."""
from watchlight import Watchlight

gov = Watchlight(agent="billing")
gov.load("policies/policy.json")


@gov.tool("refund", context=lambda amount: {"amount": amount})
def refund(amount):
    return {"refunded": amount}


@gov.tool("read_invoice")
def read_invoice(invoice_id):
    return {"invoice": invoice_id}


@gov.tool("wire", context=lambda amount: {"amount": amount})
def wire(amount):
    return {"wired": amount}
