"""Exact conversions for nonnegative wallet amounts.

Public APIs may still expose floats for compatibility; converting the returned
Decimal to float at those boundaries can lose precision for large balances.
"""

from decimal import (
    Decimal, InvalidOperation, MAX_EMAX, MIN_EMIN, ROUND_HALF_EVEN,
    localcontext,
)


LAMPORTS_PER_SOL = 1_000_000_000


def sol_to_lamports(amount: float | Decimal | str | int) -> int:
    """Round SOL to the nearest lamport, with ties rounded to even.

    Integer SOL amounts are accepted for compatibility; booleans are not.
    Invalid, negative and non-finite amounts raise ValueError.
    Unsupported types raise TypeError.
    """
    if isinstance(amount, bool) or not isinstance(
        amount, (float, Decimal, str, int)
    ):
        raise TypeError(
            "SOL amount must be a float, Decimal, string or integer"
        )
    try:
        value = Decimal(str(amount))
    except InvalidOperation as exc:
        raise ValueError("Invalid SOL amount") from exc
    if not value.is_finite() or value < 0:
        raise ValueError("SOL amount must be finite and nonnegative")
    # Multiplication preserves every input digit, regardless of the caller's
    # decimal precision. No arbitrary wallet balance maximum is imposed.
    with localcontext() as context:
        context.prec = max(28, len(value.as_tuple().digits) + 9)
        context.Emax = MAX_EMAX
        context.Emin = MIN_EMIN
        scaled = value * LAMPORTS_PER_SOL
        return int(scaled.to_integral_value(rounding=ROUND_HALF_EVEN))


def lamports_to_sol(lamports: int) -> Decimal:
    """Return exact SOL for a nonnegative integer count; reject booleans."""
    if isinstance(lamports, bool) or not isinstance(lamports, int):
        raise TypeError("Lamports must be an integer")
    if lamports < 0:
        raise ValueError("Lamports must be nonnegative")
    # Construct the coefficient/exponent directly, without context rounding.
    value = Decimal(lamports)
    return Decimal((0, value.as_tuple().digits, -9))
