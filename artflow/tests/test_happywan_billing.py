import unittest
from decimal import Decimal

from core.happywan_billing import (
    HappyWanBillingError,
    calculate_reserve,
    settle_reserve,
)


class HappyWanBillingTest(unittest.TestCase):
    def test_reserve_priced_from_server_measured_video_only(self):
        quote = calculate_reserve(
            rate="1.25", output_seconds=5, input_video_seconds=["2.004", "1.011"],
        )
        self.assertEqual(quote.billed_seconds, Decimal("8.02"))
        self.assertEqual(quote.credits, Decimal("10.025000"))

    def test_edit_reserves_explicit_provider_bound(self):
        quote = calculate_reserve(
            rate="1.25", output_seconds=None, input_video_seconds=["2.000"],
        )
        self.assertEqual(quote.billed_seconds, Decimal("47.00"))
        self.assertEqual(quote.credits, Decimal("58.750000"))

    def test_settlement_can_refund_but_never_top_up(self):
        quote = calculate_reserve(
            rate="1.25", output_seconds=5, input_video_seconds=["2.004"],
        )
        settlement = settle_reserve(quote, provider_billed_seconds="6.23")
        self.assertEqual(settlement.final_credits, Decimal("7.787500"))
        self.assertEqual(settlement.refund_credits, Decimal("0.975000"))
        for invalid in [None, "NaN", "7.02", 0, True]:
            with self.subTest(invalid=invalid), self.assertRaises(HappyWanBillingError):
                settle_reserve(quote, provider_billed_seconds=invalid)

    def test_invalid_tariffs_and_unsupported_media_fail_closed(self):
        for rate in [None, 0, False, "-1", "Infinity", "0.0000001"]:
            with self.subTest(rate=rate), self.assertRaises(HappyWanBillingError):
                calculate_reserve(rate=rate, output_seconds=5)
        for lengths in [[46], [23, 23], [0], [1] * 11]:
            with self.subTest(lengths=lengths), self.assertRaises(HappyWanBillingError):
                calculate_reserve(rate=1, output_seconds=5, input_video_seconds=lengths)
        with self.assertRaises(HappyWanBillingError):
            calculate_reserve(rate=1, output_seconds=None)
