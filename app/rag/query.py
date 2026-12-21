from app.decision.facts import Facts
from app.models.invoice import Invoice


def policy_queries(invoice: Invoice, facts: Facts) -> list[str]:
    """One query per question about the invoice, in words a policy would use.

    Separate queries matter: one combined text drifts to an average of its topics, and the rule for
    any single one of them can then fall out of the results.
    """
    queries = [problem.text for problem in facts.problems]
    if not queries:
        queries.append(" ".join(facts.observations))
        lines = invoice.line_items.value
        if facts.order and lines:
            items = "; ".join(line.description for line in lines)
            queries.append(
                "Do the billed items match what the purchase order covers? "
                f"Billed items: {items}. Purchase order: {facts.order.description}."
            )
    name = invoice.supplier_name.value
    if facts.supplier and name and name != facts.supplier.name:
        queries.append(
            f'The supplier name on the invoice is "{name}", but the supplier ID is registered to '
            f'"{facts.supplier.name}".'
        )
    return queries
