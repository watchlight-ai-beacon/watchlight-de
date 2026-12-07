from watchlight import Watchlight, govern

gov = Watchlight(agent="billing")
reader = gov.as_("reader")


@gov.tool("refund", context=lambda amount: {"amount": amount})
def refund(amount):
    return amount


@reader.tool("read_invoice")
def read_invoice(invoice_id):
    return invoice_id


@govern.tool("send_email")
async def send_email(to):
    return to


def archive(record):
    return record


archive_tool = gov.tool("archive")(archive)
