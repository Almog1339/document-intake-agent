"""Policy limits that code checks. The policies in data/policies remain the source.

A test confirms that each value still appears in the section it mirrors.
"""

from decimal import Decimal

APPROVAL_LIMIT = Decimal("50000.00")  # AP-02 §2.1
CFO_LIMIT = Decimal("250000.00")  # AP-02 §2.2
SMALL_PURCHASE_LIMIT = Decimal("1500.00")  # AP-04 §4.1, §4.2
PO_EXCESS_PERCENT = Decimal("2")  # AP-04 §4.4
VAT_PERCENT = Decimal("18")  # AP-05 §5.1
AMOUNT_TOLERANCE = Decimal("1.00")  # AP-05 §5.1, §5.2
MAX_AGE_DAYS = 180  # AP-06 §6.1
FOREIGN_CURRENCIES = ("USD", "EUR", "GBP")  # AP-07 §7.1
DUPLICATE_WINDOW_DAYS = 7  # AP-08 §8.2
